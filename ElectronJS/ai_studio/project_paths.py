"""Static resources follow Electron. Writable data follows task_server.getDir()."""
import os
import sys
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
APP_DIR = MODULE_DIR.parent
EASYSPIDER_ROOT = APP_DIR.parent
ELECTRON_ROOT = Path(os.environ.get("EASYSPIDER_DATA_DIR") or APP_DIR).resolve()
ROOT = Path(os.environ.get("EASYSPIDER_STUDIO_DATA") or ELECTRON_ROOT / "Data" / "ai_studio").resolve()
LEGACY = EASYSPIDER_ROOT / "ai-rpa-prototype-v2"
# The Electron launcher supplies stable resource paths in packaged builds.
# These fallbacks preserve source checkout and older portable packages.
RESOURCE_ROOT = Path(os.environ.get("EASYSPIDER_APP_RESOURCES") or EASYSPIDER_ROOT).resolve()
_configured_execute_dir = os.environ.get("EASYSPIDER_EXECUTE_DIR", "").strip()
_execute_candidates = [
    Path(_configured_execute_dir) if _configured_execute_dir else None,
    RESOURCE_ROOT / "ExecuteStage",
    RESOURCE_ROOT,
    EASYSPIDER_ROOT / "ExecuteStage",
]
EXECUTE_DIR = next(
    (candidate.resolve() for candidate in _execute_candidates
     if candidate is not None and (candidate / "playwright_driver.py").is_file()),
    (Path(_configured_execute_dir).resolve() if _configured_execute_dir else EASYSPIDER_ROOT / "ExecuteStage"),
)
CHROME_DIR = Path(os.environ.get("AI_RPA_CHROME_BINARY") or APP_DIR / "chrome_win64" / "chrome.exe").parent


def _native_executor_candidates() -> list[Path]:
    configured = os.environ.get("EASYSPIDER_EXECUTOR", "").strip()
    if configured:
        return [Path(configured).resolve()]
    if sys.platform == "win32":
        names = ["easyspider_executestage.exe"]
        folders = [RESOURCE_ROOT / "chrome_win64", APP_DIR / "chrome_win64"]
    elif sys.platform == "darwin":
        names = ["easyspider_executestage"]
        folders = [APP_DIR, RESOURCE_ROOT]
    else:
        names = ["easyspider_executestage"]
        folders = [RESOURCE_ROOT / "chrome_linux64", APP_DIR / "chrome_linux64", RESOURCE_ROOT]
    return [folder / name for folder in folders for name in names]


def native_executor() -> Path | None:
    for candidate in _native_executor_candidates():
        if candidate.is_file():
            return candidate
    return None
