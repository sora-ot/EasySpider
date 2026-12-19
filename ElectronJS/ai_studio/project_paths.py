"""Static resources follow Electron. Writable data follows task_server.getDir()."""
import os
from pathlib import Path

MODULE_DIR = Path(__file__).resolve().parent
APP_DIR = MODULE_DIR.parent
EASYSPIDER_ROOT = APP_DIR.parent
ELECTRON_ROOT = Path(os.environ.get("EASYSPIDER_DATA_DIR") or APP_DIR).resolve()
ROOT = Path(os.environ.get("EASYSPIDER_STUDIO_DATA") or ELECTRON_ROOT / "Data" / "ai_studio").resolve()
LEGACY = EASYSPIDER_ROOT / "ai-rpa-prototype-v2"
# Forge copies the execution modules next to resources/app, not into the writable data tree.
EXECUTE_DIR = EASYSPIDER_ROOT / "ExecuteStage"
if APP_DIR.name == "app" and (EASYSPIDER_ROOT / "playwright_driver.py").is_file():
    EXECUTE_DIR = EASYSPIDER_ROOT
CHROME_DIR = Path(os.environ.get("AI_RPA_CHROME_BINARY") or APP_DIR / "chrome_win64" / "chrome.exe").parent
