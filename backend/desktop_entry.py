"""Source-mode entry point for the desktop host's explicitly owned backend."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import redirect_stdout
import logging
import os
from pathlib import Path
import sys

from app.desktop_runtime import (
    DesktopRuntimeError,
    PACKAGED_INSPECT_ERROR_CODES,
    bind_listener,
    build_inspect_payload,
    emit_protocol_event,
    load_desktop_settings,
    make_event,
    origin_for_host,
    run_owned_server,
    validate_packaged_paths,
    validate_nonce,
)
from app.desktop_configuration import run_control_command


def _absolute_path(value: str) -> str:
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("path must be absolute")
    return str(path.resolve())


def _control_absolute_path(value: str) -> str:
    path = Path(value)
    if not path.is_absolute():
        raise argparse.ArgumentTypeError("path must be absolute")
    # Keep the lexical path so the control layer can detect symlinks and
    # Windows reparse points instead of receiving a silently resolved target.
    return os.path.abspath(path)


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Trip Planner desktop-owned backend")
    commands = parser.add_subparsers(dest="command", required=True)

    inspect = commands.add_parser("inspect", help="read safe configuration metadata")
    inspect.add_argument("--config", type=_absolute_path, required=True)
    inspect.add_argument("--frontend-dist")
    inspect.add_argument("--packaged-root")

    serve = commands.add_parser("serve", help="start the owned backend child")
    serve.add_argument("--config", type=_absolute_path, required=True)
    serve.add_argument("--host", required=True)
    serve.add_argument("--port", type=_port, required=True)
    serve.add_argument("--data-dir", type=_absolute_path, required=True)
    serve.add_argument("--frontend-dist", type=_absolute_path, required=True)
    serve.add_argument("--packaged-root")

    control = commands.add_parser("control", help="read or update local desktop configuration")
    control.add_argument("--config", type=_control_absolute_path, required=True)
    control.add_argument("--user-data-dir", type=_control_absolute_path, required=True)
    control.add_argument("--frontend-dist", type=_control_absolute_path, required=True)
    control.add_argument("--packaged-root", type=_control_absolute_path)
    return parser


def _error(nonce: str, stage: str, code: str) -> None:
    emit_protocol_event(make_event("error", nonce, os.getpid(), stage=stage, code=code))


def _packaged_invocation(args: argparse.Namespace) -> bool:
    return bool(getattr(sys, "frozen", False) or getattr(args, "packaged_root", None))


def _emit_packaged_inspect_error(code: str) -> int:
    safe_code = code if code in PACKAGED_INSPECT_ERROR_CODES else "invalid_config"
    emit_protocol_event({
        "protocol": 1,
        "type": "inspect_error",
        "stage": "config",
        "code": safe_code,
    })
    return 2


def _inspect(args: argparse.Namespace) -> int:
    packaged = _packaged_invocation(args)
    if packaged and not args.packaged_root:
        return _emit_packaged_inspect_error("packaged_root_required")
    try:
        settings, config_path = load_desktop_settings(
            args.config,
            frontend_dist=args.frontend_dist,
        )
        if packaged:
            validate_packaged_paths(
                settings,
                config_path,
                packaged_root=args.packaged_root,
                frontend_dist=args.frontend_dist,
            )
        payload = build_inspect_payload(settings, config_path)
    except DesktopRuntimeError as exc:
        if packaged:
            return _emit_packaged_inspect_error(exc.code)
        logging.getLogger("trip_planner.desktop_entry").error("Desktop inspect failed: %s", exc.code)
        return 2
    except Exception:
        if packaged:
            return _emit_packaged_inspect_error("invalid_config")
        logging.getLogger("trip_planner.desktop_entry").exception("Desktop inspect failed")
        return 2
    emit_protocol_event(payload)
    return 0


def _serve(args: argparse.Namespace) -> int:
    nonce = os.environ.get("TRIP_DESKTOP_NONCE")
    if not validate_nonce(nonce):
        logging.getLogger("trip_planner.desktop_entry").error("Desktop nonce is missing or invalid")
        return 2

    pid = os.getpid()
    emit_protocol_event(make_event("starting", nonce, pid))
    packaged = _packaged_invocation(args)
    try:
        if packaged and not args.packaged_root:
            raise DesktopRuntimeError("config", "packaged_root_required")
        settings, _config_path = load_desktop_settings(
            args.config,
            host=args.host,
            port=args.port,
            data_dir=args.data_dir,
            frontend_dist=args.frontend_dist,
        )
        settings.validate_runtime()
        origin_for_host(settings.host, settings.port)
        if packaged:
            validate_packaged_paths(
                settings,
                _config_path,
                packaged_root=args.packaged_root,
                frontend_dist=args.frontend_dist,
            )
    except DesktopRuntimeError as exc:
        _error(nonce, exc.stage, exc.code)
        return 1
    except ValueError:
        _error(nonce, "config", "invalid_config")
        return 1
    except Exception:
        logging.getLogger("trip_planner.desktop_entry").exception("Desktop config load failed")
        _error(nonce, "config", "invalid_config")
        return 1

    try:
        listener = bind_listener(settings.host, settings.port)
    except DesktopRuntimeError as exc:
        _error(nonce, exc.stage, exc.code)
        return 1

    try:
        # The JSONL protocol retains the original stdout stream; application
        # prints and framework output are redirected to the parent's stderr pipe.
        with redirect_stdout(sys.stderr):
            return asyncio.run(run_owned_server(settings, nonce=nonce, listener=listener))
    except KeyboardInterrupt:
        return 130
    except Exception:
        logging.getLogger("trip_planner.desktop_entry").exception("Owned backend stopped unexpectedly")
        _error(nonce, "startup", "startup_failed")
        return 1
    finally:
        listener.close()


def _control(args: argparse.Namespace) -> int:
    return run_control_command(
        config_path=args.config,
        user_data_dir=args.user_data_dir,
        frontend_dist=args.frontend_dist,
        packaged_root=args.packaged_root,
        stdin=sys.stdin.buffer,
        stdout=sys.stdout.buffer,
    )


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "inspect":
        return _inspect(args)
    if args.command == "serve":
        return _serve(args)
    if args.command == "control":
        return _control(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
