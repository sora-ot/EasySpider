"""Local, user-controlled authentication handoff for browser exploration."""
import hashlib
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse


from project_paths import ELECTRON_ROOT, LEGACY, ROOT

PROFILE_ROOT = ROOT / "profiles"
_PROFILE_LOCK = threading.Lock()
_ACTIVE_PROFILES = set()
_MANUAL_BROWSERS: dict[Path, dict] = {}
LOGIN_WAIT_SECONDS = 900


AUTH_OVERLAY_JS = r"""
const shown = e => {
  const s = getComputedStyle(e), r = e.getBoundingClientRect();
  return s.display !== 'none' && s.visibility !== 'hidden' &&
    Number(s.opacity || 1) > 0 && r.width > 0 && r.height > 0 &&
    (!e.checkVisibility || e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true}));
};
const meta = e => {
  const cls = typeof e.className === 'string' ? e.className : '';
  return ((e.id || '') + ' ' + cls + ' ' + (e.getAttribute('role') || '') + ' ' +
    (e.getAttribute('aria-label') || '')).toLowerCase();
};
const viewport = Math.max(1, innerWidth * innerHeight);
const authName = /login|signin|sign-in|auth|passport|account|captcha|verify|security|middleware[ _-]?frame[ _-]?widget/;
return [...document.querySelectorAll('div,section,aside,form,iframe,[role="dialog"]')]
  .some(e => {
    if (!shown(e)) return false;
    const r = e.getBoundingClientRect(), s = getComputedStyle(e), m = meta(e);
    const area = r.width * r.height;
    const fixed = s.position === 'fixed' || s.position === 'absolute';
    const full = area >= viewport * 0.35 && r.width >= innerWidth * 0.55 &&
      r.height >= innerHeight * 0.35;
    const middleware = /j_middleware_frame_widget/.test(m);
    return middleware || (authName.test(m) && fixed && full);
  });
"""


def normalize_profile_url(raw_url: str) -> str:
    text = str(raw_url or "").strip()
    if not text:
        raise ValueError("请输入需要打开的网页网址")
    if "://" not in text:
        if "." in text and not text.startswith("/"):
            text = "https://" + text
        else:
            raise ValueError("网址必须以 http:// 或 https:// 开头")
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("请输入有效的 HTTP(S) 网址，例如 https://example.com/")
    return text


def profile_path(url):
    site = urlparse(url).netloc.lower()
    if not site:
        raise ValueError("登录资料目录需要有效的网址")
    label = re.sub(r"[^a-z0-9]+", "_", site).strip("_")[:35] or "site"
    digest = hashlib.sha256(site.encode("utf-8")).hexdigest()[:12]
    name = f"{label}_{digest}"
    # A legacy per-site folder is only suitable for the matching host.
    import json
    try:
        config = json.loads((ELECTRON_ROOT / 'config.json').read_text(encoding='utf-8-sig'))
        chosen = (ELECTRON_ROOT / (config.get('user_data_folder') or './user_data')).resolve()
    except (OSError, ValueError, TypeError, AttributeError):
        chosen = ELECTRON_ROOT / 'user_data'
    legacy = LEGACY / 'profiles' / name
    if chosen.parent in (LEGACY / 'profiles', PROFILE_ROOT):
        if chosen.name == name and chosen.is_dir():
            return chosen
        if legacy.is_dir():
            return legacy
        return PROFILE_ROOT / name
    if chosen.is_relative_to(ELECTRON_ROOT) and chosen != ELECTRON_ROOT:
        return chosen
    return ELECTRON_ROOT / 'user_data'


def _prune_exited_manual_browsers_locked() -> None:
    for pdir in list(_MANUAL_BROWSERS):
        proc = _MANUAL_BROWSERS[pdir].get("process")
        if proc is None or proc.poll() is not None:
            _MANUAL_BROWSERS.pop(pdir, None)


def is_profile_busy_by_manual_browser(pdir: Path) -> bool:
    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        return Path(pdir) in _MANUAL_BROWSERS


def list_profiles(electron_root: Path) -> list[dict]:
    PROFILE_ROOT.mkdir(parents=True, exist_ok=True)
    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        active_explore = set(_ACTIVE_PROFILES)
        active_manual = {p: dict(meta) for p, meta in _MANUAL_BROWSERS.items()}

    items = []
    folders = set(PROFILE_ROOT.iterdir())
    desktop = profile_path("https://example.invalid")
    if desktop.parent != PROFILE_ROOT and desktop.parent != LEGACY / 'profiles':
        folders.add(desktop)
    if (LEGACY / 'profiles').is_dir():
        folders.update((LEGACY / 'profiles').iterdir())
    for d in sorted((f for f in folders if f.is_dir()), key=lambda x: x.stat().st_mtime, reverse=True):
        if not d.is_dir():
            continue
        has_cookies = (d / "Default" / "Network" / "Cookies").exists() or (d / "Default" / "Cookies").exists()
        manual_meta = active_manual.get(d)
        items.append({
            "name": d.name,
            "profile_dir": str(d),
            "easyspider_relative_path": os.path.relpath(d, electron_root),
            "has_cookies": has_cookies,
            "is_local_test": d.name.startswith("127_0_0_1_"),
            "manual_browser_open": manual_meta is not None,
            "manual_url": manual_meta.get("url", "") if manual_meta else "",
            "in_use_by_explore": d in active_explore,
        })
    return items


def active_manual_browsers(electron_root: Path) -> list[dict]:
    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        entries = list(_MANUAL_BROWSERS.items())
    return [
        {
            "profile_name": pdir.name,
            "profile_dir": str(pdir),
            "easyspider_relative_path": os.path.relpath(pdir, electron_root),
            "url": meta.get("url", ""),
            "pid": meta["process"].pid if meta.get("process") else None,
        }
        for pdir, meta in entries
    ]


def open_manual_browser(raw_url: str, chrome_binary: Path, electron_root: Path) -> dict:
    url = normalize_profile_url(raw_url)
    pdir = profile_path(url)
    rel_path = os.path.relpath(pdir, electron_root)
    binary = Path(chrome_binary)
    if not binary.is_file():
        raise FileNotFoundError(f"未找到内置 Chrome 可执行文件：{binary}")

    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        if pdir in _ACTIVE_PROFILES:
            raise RuntimeError("该站点的浏览器正在被 AI 探索使用，请等探索结束后再打开")
        existing = _MANUAL_BROWSERS.get(pdir)
        if existing is not None:
            proc = existing["process"]
            return {
                "ok": True,
                "already_open": True,
                "running": True,
                "url": existing.get("url", url),
                "profile_name": pdir.name,
                "profile_dir": str(pdir),
                "easyspider_relative_path": rel_path,
                "pid": proc.pid,
            }
        pdir.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(binary),
            f"--user-data-dir={pdir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            url,
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _MANUAL_BROWSERS[pdir] = {
            "process": proc,
            "url": url,
            "profile_name": pdir.name,
            "started_at": time.time(),
        }
    return {
        "ok": True,
        "already_open": False,
        "running": True,
        "url": url,
        "profile_name": pdir.name,
        "profile_dir": str(pdir),
        "easyspider_relative_path": rel_path,
        "pid": proc.pid,
    }


def _terminate_browser_process(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        # Send WM_CLOSE first so Chrome flushes cookies/login state cleanly before exiting.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            proc.wait(timeout=4)
        except Exception:
            pass
        if proc.poll() is None:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                proc.wait(timeout=3)
            except Exception:
                pass
        return
    try:
        proc.terminate()
        proc.wait(timeout=4)
    except Exception:
        pass
    if proc.poll() is None:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass


def close_manual_browser(url_or_name: str | None = None) -> dict:
    target_dir = None
    target_name = None
    if url_or_name and str(url_or_name).strip():
        raw = str(url_or_name).strip()
        if "://" in raw or "." in raw:
            try:
                target_dir = profile_path(normalize_profile_url(raw))
            except ValueError:
                target_name = raw
        else:
            target_name = raw

    to_close: list[tuple[Path, subprocess.Popen]] = []
    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        for pdir, meta in list(_MANUAL_BROWSERS.items()):
            if target_dir is not None and pdir != target_dir:
                continue
            if target_name is not None and pdir.name != target_name:
                continue
            proc = meta.get("process")
            _MANUAL_BROWSERS.pop(pdir, None)
            if proc is not None:
                to_close.append((pdir, proc))

    closed = []
    for pdir, proc in to_close:
        _terminate_browser_process(proc)
        closed.append(pdir.name)
    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        remaining = [p.name for p in _MANUAL_BROWSERS]
    return {"ok": True, "closed_profiles": closed, "remaining": remaining}


def detect_challenge(driver, start_url):
    """Return a short reason without reading form values or page content."""
    try:
        if driver.execute_script(AUTH_OVERLAY_JS):
            return "页面出现登录或验证遮罩层"
    except Exception:
        # Older drivers or test doubles may not support this extra probe. The
        # existing password/captcha checks remain the fallback.
        pass
    state = driver.execute_script("""
      const shown = e => { const s=getComputedStyle(e),r=e.getBoundingClientRect();
        return s.display!=='none' && s.visibility!=='hidden' && Number(s.opacity||1)>0 && r.width>0 && r.height>0 &&
          (!e.checkVisibility || e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})); };
      return {url:location.href,title:document.title,
        password:[...document.querySelectorAll('input[type=password]')].some(shown),
        captcha:[...document.querySelectorAll('iframe,[id],[class]')]
          .some(e => shown(e) && /captcha|recaptcha|hcaptcha|turnstile/i.test(
            (e.id||'')+' '+(typeof e.className==='string'?e.className:'')+' '+(e.getAttribute('src')||'')))};
    """)
    current = urlparse(state["url"])
    start = urlparse(start_url)
    path = current.path.lower()
    if state["password"]:
        return "页面出现登录密码框"
    if state["captcha"] or "captcha" in path or any(
            word in state["title"].lower() for word in ("验证码", "安全验证", "captcha")):
        return "页面出现人工验证"
    if re.search(r"/(login|signin|sign-in|auth)(/|$)", path):
        return "页面跳转到登录页"
    if current.hostname != start.hostname and re.search(r"/(login|signin|sign-in|auth|authorize)(/|$)", path):
        return "页面跳转到第三方登录站"
    return ""


class LoginGate:
    def __init__(self, start_url, on_wait, on_resume, wait_seconds=LOGIN_WAIT_SECONDS):
        self.profile_dir = profile_path(start_url)
        self.on_wait = on_wait
        self.on_resume = on_resume
        self.wait_seconds = wait_seconds
        self.event = threading.Event()
        self.waiting = False
        self.cancelled = False
        self.used = False

    def acquire(self):
        with _PROFILE_LOCK:
            _prune_exited_manual_browsers_locked()
            if self.profile_dir in _MANUAL_BROWSERS:
                raise RuntimeError(
                    "该站点的预登录浏览器仍在打开中；请先关闭该 Chrome 窗口（或点击“关闭预登录浏览器”），"
                    "再开始探索（登录状态会自动保留）。"
                )
            if self.profile_dir in _ACTIVE_PROFILES:
                raise RuntimeError("这个站点的登录浏览器已在使用，请等当前探索结束")
            _ACTIVE_PROFILES.add(self.profile_dir)
        try:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            self.release()
            raise

    def release(self):
        with _PROFILE_LOCK:
            _ACTIVE_PROFILES.discard(self.profile_dir)

    def complete(self):
        if not self.waiting:
            raise ValueError("当前没有等待登录的浏览器")
        self.event.set()

    def cancel(self):
        self.cancelled = True
        self.event.set()

    def wait_for_login(self, driver, start_url, reason):
        self.used = True
        for _ in range(3):
            self.waiting = True
            self.event.clear()
            self.on_wait(reason)
            if not self.event.wait(self.wait_seconds):
                self.waiting = False
                raise TimeoutError("等待人工登录超时，请重新探索")
            self.waiting = False
            if self.cancelled:
                raise RuntimeError("用户取消了人工登录")
            driver.get(start_url)
            reason = detect_challenge(driver, start_url)
            if not reason:
                self.on_resume()
                return
        raise RuntimeError("登录后仍无法访问目标页；请检查账号或站点验证")
