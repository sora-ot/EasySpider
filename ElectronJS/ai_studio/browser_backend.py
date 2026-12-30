"""Use the checked-out EasySpider Playwright backend for exploration and replay.

The parent EasySpider checkout must provide its Playwright backend. Objects and profiles
are owned by the caller; the shared adapter enforces Playwright thread affinity.
"""
import sys
from project_paths import EXECUTE_DIR as _backend
if not (_backend / "playwright_driver.py").is_file():
    raise ImportError("EasySpider's Playwright backend is missing; the parent checkout must provide ExecuteStage/playwright_driver.py")
sys.path.insert(0, str(_backend))
from playwright_driver import (
    webdriver, PlaywrightChrome, ChromeOptions, Options, Service, By, Keys, Select,
    ActionChains, WebDriverWait, EC, WebDriverException, TimeoutException,
    NoSuchElementException, StaleElementReferenceException, InvalidSelectorException,
    ElementClickInterceptedException, JavascriptException, NoSuchWindowException,
    NoAlertPresentException, InvalidSessionIdException,
)
from frame_context import FrameError, in_document, normalize_path
