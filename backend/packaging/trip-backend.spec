# PyInstaller onedir/console profile for the desktop-owned backend.
# Optional HelloAgents protocol/MCP, evaluation, vector-store, and test stacks
# are deliberately not collected wholesale; static imports and maintained
# PyInstaller hooks determine the included runtime modules.

from pathlib import Path
import os


repo_root = Path(os.environ["TRIP_BUILD_REPO_ROOT"]).resolve()
backend_root = repo_root / "backend"
entry_script = backend_root / "desktop_entry.py"

a = Analysis(
    [str(entry_script)],
    pathex=[str(repo_root), str(backend_root)],
    binaries=[],
    datas=[],
    hiddenimports=[
        "app.api.main",
        # zoneinfo loads the IANA database dynamically on Windows.
        "tzdata",
        # Starlette checks multipart support dynamically for form routes.
        "multipart",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="trip-backend",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="backend-runtime",
)
