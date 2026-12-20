"""Create truthful source provenance and license references for a frozen runtime."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from importlib import metadata


BUILD_REQUIREMENT = "backend/requirements-desktop-build.txt"
PACKAGING_SUFFIXES = {".py", ".ps1", ".spec", ".txt", ".toml", ".json"}
RUNTIME_ROOTS: dict[str, tuple[str, ...]] = {
    "fastapi": (),
    "uvicorn": ("standard",),
    "pydantic": (),
    "pydantic-settings": (),
    "httpx": (),
    "hello-agents": (),
    "huggingface-hub": (),
    "python-dotenv": (),
    "python-multipart": (),
    "Pillow": (),
    "requests": (),
    "tzdata": (),
}
LICENSE_NAMES = {
    "license",
    "license.txt",
    "license.md",
    "license.rst",
    "copying",
    "copying.txt",
    "notice",
    "notice.txt",
}


def _source_files(repo_root: Path) -> list[Path]:
    backend = repo_root / "backend"
    files = [
        *backend.joinpath("app").rglob("*.py"),
        backend / "desktop_entry.py",
        backend / "requirements-desktop-build.txt",
    ]
    files.extend(
        path
        for path in (backend / "packaging").rglob("*")
        if path.is_file() and path.suffix.casefold() in PACKAGING_SUFFIXES
    )
    unique = {path.resolve() for path in files}
    return sorted(unique, key=lambda path: path.relative_to(repo_root).as_posix())


def _source_snapshot(repo_root: Path) -> dict[str, object]:
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout.strip()
    if not re.fullmatch(r"[0-9a-fA-F]{40}", head):
        raise RuntimeError("Git did not return a full commit ID")
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    source_sha256 = {
        path.relative_to(repo_root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in _source_files(repo_root)
    }
    return {
        "git_head": head.lower(),
        "git_dirty": bool(status.strip()),
        "source_sha256": source_sha256,
    }


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _runtime_distributions() -> list[metadata.Distribution]:
    from packaging.markers import default_environment
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    pending: dict[str, set[str]] = {
        canonicalize_name(name): set(extras) for name, extras in RUNTIME_ROOTS.items()
    }
    visited: dict[str, set[str]] = {}
    found: dict[str, metadata.Distribution] = {}
    base_environment = default_environment()

    while pending:
        name, extras = pending.popitem()
        previous_extras = visited.setdefault(name, set())
        new_extras = extras - previous_extras
        if name in found and not new_extras:
            continue
        previous_extras.update(extras)
        try:
            distribution = metadata.distribution(name)
        except metadata.PackageNotFoundError as exc:
            raise RuntimeError(f"Required runtime distribution is absent: {name}") from exc
        found[name] = distribution

        active_extras = {"", *previous_extras}
        for raw_requirement in distribution.requires or ():
            requirement = Requirement(raw_requirement)
            if requirement.marker is not None and not any(
                requirement.marker.evaluate({**base_environment, "extra": extra})
                for extra in active_extras
            ):
                continue
            child_name = canonicalize_name(requirement.name)
            pending.setdefault(child_name, set()).update(requirement.extras)

    return sorted(found.values(), key=lambda distribution: distribution.metadata["Name"].casefold())


def _license_file_paths(distribution: metadata.Distribution) -> list[Path]:
    candidates = []
    for relative in distribution.files or ():
        relative_text = str(relative).replace("\\", "/")
        leaf = Path(relative_text).name.casefold()
        if leaf in LICENSE_NAMES or leaf.startswith("license.") or leaf.startswith("copying."):
            path = Path(distribution.locate_file(relative))
            if path.is_file():
                candidates.append(path)
    return sorted(set(candidates), key=lambda path: path.as_posix().casefold())


def _license_reference(distribution: metadata.Distribution, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise RuntimeError(f"Refusing to overwrite staged license reference: {destination.name}")
    sources = _license_file_paths(distribution)
    if sources:
        chunks = []
        for source in sources:
            chunks.append(f"===== {source.name} =====\n")
            chunks.append(source.read_bytes().decode("utf-8", errors="replace"))
            chunks.append("\n")
        body = "".join(chunks)
    else:
        info = distribution.metadata
        license_text = info.get("License-Expression") or info.get("License")
        classifiers = [
            value.removeprefix("License :: ")
            for value in info.get_all("Classifier", [])
            if value.startswith("License :: ")
        ]
        project_urls = info.get_all("Project-URL", [])
        body = (
            f"Distribution: {info['Name']} {distribution.version}\n"
            f"License metadata: {license_text or '; '.join(classifiers) or 'not declared'}\n"
            "This file is a license reference generated from installed distribution metadata.\n"
            + "\n".join(project_urls)
            + "\n"
        )
    destination.write_text(body, encoding="utf-8")


def _manifest(repo_root: Path, runtime_root: Path, snapshot_path: Path) -> dict[str, object]:
    from packaging.utils import canonicalize_name

    expected = json.loads(snapshot_path.read_text(encoding="utf-8"))
    current = _source_snapshot(repo_root)
    if current != expected:
        raise RuntimeError("Backend source changed during frozen build; refusing to label the artifact")
    if not (runtime_root / "trip-backend.exe").is_file():
        raise RuntimeError("PyInstaller output is missing trip-backend.exe")
    if sys.platform != "win32" or not sys.maxsize > 2**32:
        raise RuntimeError("Runtime manifest generation requires 64-bit Windows")

    pyinstaller_version = metadata.version("pyinstaller")
    hooks_version = metadata.version("pyinstaller-hooks-contrib")
    if pyinstaller_version != "6.22.3" or hooks_version != "2026.9":
        raise RuntimeError("Build tool versions do not match the frozen contract")

    distributions = _runtime_distributions()
    rows = []
    for distribution in distributions:
        name = distribution.metadata["Name"]
        slug = re.sub(r"[^a-z0-9.-]+", "-", canonicalize_name(name)).strip("-.")
        relative_license = f"licenses/{slug}.txt"
        _license_reference(distribution, runtime_root / relative_license)
        rows.append({
            "name": name,
            "version": distribution.version,
            "license_ref": relative_license,
        })

    return {
        "manifest_schema": 1,
        "protocol": 1,
        "entry": "trip-backend.exe",
        "build": {
            **current,
            "target": "windows-x64",
            "mode": "onedir-console",
            "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            "pyinstaller": pyinstaller_version,
            "pyinstaller_hooks_contrib": hooks_version,
        },
        "runtime_distributions": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    snapshot_parser = subparsers.add_parser("snapshot")
    snapshot_parser.add_argument("--repo-root", type=Path, required=True)
    snapshot_parser.add_argument("--output", type=Path, required=True)
    manifest_parser = subparsers.add_parser("manifest")
    manifest_parser.add_argument("--repo-root", type=Path, required=True)
    manifest_parser.add_argument("--runtime-root", type=Path, required=True)
    manifest_parser.add_argument("--snapshot", type=Path, required=True)
    args = parser.parse_args()

    repo_root = args.repo_root.resolve(strict=True)
    if args.command == "snapshot":
        _write_json(args.output, _source_snapshot(repo_root))
        return 0

    runtime_root = args.runtime_root.resolve(strict=True)
    payload = _manifest(repo_root, runtime_root, args.snapshot.resolve(strict=True))
    _write_json(runtime_root / "runtime-manifest.json", payload)
    print(f"Wrote manifest for {len(payload['runtime_distributions'])} runtime distributions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
