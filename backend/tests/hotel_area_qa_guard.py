"""Small opt-in pytest guard for isolated hotel-area owner runs."""

from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import socket
import sys
from urllib.parse import unquote, urlsplit

import pytest


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPOSITORY_ROOT / "backend"


def pytest_addoption(parser):
    parser.addoption("--hotel-area-audit-report", action="store", default=None)


def _path(value: object) -> str | None:
    if not isinstance(value, (str, bytes, os.PathLike)):
        return None
    try:
        raw = os.fsdecode(os.fspath(value))
    except (TypeError, ValueError):
        return None
    if raw.startswith("file:"):
        parsed = urlsplit(raw)
        raw = unquote(parsed.path)
        if os.name == "nt" and len(raw) > 2 and raw[0] == "/" and raw[2] == ":":
            raw = raw[1:]
    if raw in {"", ":memory:"}:
        return None
    return os.path.normcase(os.path.normpath(os.path.realpath(os.path.abspath(raw))))


def _loopback(address: object) -> bool:
    if isinstance(address, str):
        return True
    if not isinstance(address, tuple) or not address:
        return False
    host = os.fsdecode(address[0]) if isinstance(address[0], bytes) else address[0]
    if not isinstance(host, str):
        return False
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def pytest_configure(config):
    counts = {"formal_file_attempts": 0, "external_connect_attempts": 0, "loopback_connects": 0}
    protected = {_path(BACKEND_ROOT / ".env"), _path(BACKEND_ROOT / "data")}

    def audit(event, args):
        if event in {"open", "sqlite3.connect"} and args:
            value = args[0]
            candidates = {_path(value)}
            if isinstance(value, (str, bytes, os.PathLike)) and not os.path.isabs(os.fsdecode(value)):
                candidates.add(_path(REPOSITORY_ROOT / os.fsdecode(value)))
                candidates.add(_path(BACKEND_ROOT / os.fsdecode(value)))
            for candidate in candidates:
                if candidate and any(
                    candidate == root or candidate.startswith(root + os.sep)
                    for root in protected if root
                ):
                    counts["formal_file_attempts"] += 1
                    raise PermissionError("isolated hotel-area QA blocked formal data access")
        if event == "socket.connect" and len(args) > 1:
            if _loopback(args[1]):
                counts["loopback_connects"] += 1
            else:
                counts["external_connect_attempts"] += 1
                raise PermissionError("isolated hotel-area QA blocked non-loopback connect")

    config._hotel_area_audit_counts = counts
    config._hotel_area_audit_report = config.getoption("--hotel-area-audit-report")
    sys.addaudithook(audit)


def pytest_sessionfinish(session, exitstatus):
    counts = session.config._hotel_area_audit_counts
    report = session.config._hotel_area_audit_report
    if report:
        Path(report).write_text(json.dumps(counts, sort_keys=True), encoding="utf-8")
    if counts["formal_file_attempts"] or counts["external_connect_attempts"]:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
