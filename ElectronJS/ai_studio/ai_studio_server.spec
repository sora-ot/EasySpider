# PyInstaller specification for the standalone AI Studio service.
# The service remains a console program because Electron reads STUDIO_READY from stdout.
from pathlib import Path

from PyInstaller.building.build_main import Analysis, PYZ, EXE, COLLECT
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs


SPEC_DIR = Path(SPECPATH).resolve()
static_files = [
    "index.html",
    "app.js",
    "studio.css",
    "editor.js",
    "flowchart.js",
    "flowchart.css",
    "native_actions.py",
    "pagination_prompt.py",
]
datas = [(str(SPEC_DIR / name), "ai_studio") for name in static_files]
datas += collect_data_files("playwright")
binaries = collect_dynamic_libs("lxml")

hiddenimports = [
    "playwright.async_api",
    "playwright._impl._driver",
    "playwright._impl._connection",
    "preflight.explorer",
    "preflight.offline",
    "preflight.online",
    "preflight.semantic",
    "maintenance.editing",
    "maintenance.fault_explorer",
    "maintenance.hybrid",
    "maintenance.intervals",
]

analysis = Analysis(
    [str(SPEC_DIR / "server.py")],
    pathex=[str(SPEC_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz,
    analysis.scripts,
    [],
    exclude_binaries=True,
    name="ai_studio_server",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
)
coll = COLLECT(
    exe,
    analysis.binaries,
    analysis.datas,
    analysis.zipfiles,
    strip=False,
    upx=False,
    name="ai_studio_server",
)
