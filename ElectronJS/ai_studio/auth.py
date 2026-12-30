"""Local, user-controlled authentication handoff for browser exploration."""
import hashlib
import json
import uuid
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urlparse


from project_paths import ELECTRON_ROOT, LEGACY, ROOT

PROFILE_ROOT = ROOT / "profiles"
_PROFILE_LOCK = threading.RLock()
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
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None or any(c.isspace() for c in text)):
        raise ValueError("请输入有效的 HTTP(S) 网址，例如 https://example.com/")
    return text


def _desktop_path():
    try:
        config = json.loads((ELECTRON_ROOT / "config.json").read_text(encoding="utf-8-sig"))
        chosen = (ELECTRON_ROOT / (config.get("user_data_folder") or "./user_data")).resolve()
        if ((chosen.is_relative_to(ELECTRON_ROOT) and chosen != ELECTRON_ROOT)
                or chosen.parent == LEGACY / "profiles"):
            return chosen
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    return ELECTRON_ROOT / "user_data"


def profile_path(url):
    site = urlparse(url).netloc.lower()
    if not site:
        raise ValueError("登录资料目录需要有效的网址")
    label = re.sub(r"[^a-z0-9]+", "_", site).strip("_")[:35] or "site"
    digest = hashlib.sha256(site.encode("utf-8")).hexdigest()[:12]
    name = f"{label}_{digest}"
    # A legacy per-site folder is only suitable for the matching host.
    chosen = _desktop_path()
    legacy = LEGACY / 'profiles' / name
    if chosen.parent in (LEGACY / 'profiles', PROFILE_ROOT):
        if chosen.name == name and chosen.is_dir():
            return chosen
        if legacy.is_dir():
            return legacy
        return PROFILE_ROOT / name
    return chosen


def _prune_exited_manual_browsers_locked() -> None:
    for pdir in list(_MANUAL_BROWSERS):
        proc = _MANUAL_BROWSERS[pdir].get("process")
        if proc is None or proc.poll() is not None:
            _MANUAL_BROWSERS.pop(pdir, None)


def _labels():
    try:
        data = json.loads((ROOT / "profile_labels.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("用户信息名称文件格式错误")
    # Older versions stored a single display string per folder.
    for key, value in data.items():
        if isinstance(value, str):
            data[key] = {"name": value}
        elif not isinstance(value, dict):
            raise ValueError("用户信息记录格式错误")
    return data


def _save_labels(labels):
    tmp = ROOT / "profile_labels.tmp"
    tmp.write_text(json.dumps(labels, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(ROOT / "profile_labels.json")


def _folder_ids(labels):
    return {record["folder"]: key for key, record in labels.items() if record.get("folder")}


def _profile_id(folder, folder_ids=None):
    if folder.parent == PROFILE_ROOT:
        ids = _folder_ids(_labels()) if folder_ids is None else folder_ids
        if folder.name in ids:
            return ids[folder.name]
    return hashlib.sha256(os.path.normcase(str(folder)).encode("utf-8")).hexdigest()[:24]


def _catalog(labels=None):
    # Only enumerate trusted directories. Metadata never supplies the path to open.
    PROFILE_ROOT.mkdir(parents=True, exist_ok=True)
    folder_ids = _folder_ids(_labels() if labels is None else labels)
    folders = {}
    for root in (PROFILE_ROOT, LEGACY / "profiles"):
        if not root.is_dir() or root.resolve() != root:
            continue
        for folder in root.iterdir():
            if folder.is_dir() and not folder.is_symlink() and folder.resolve() == folder:
                key = _profile_id(folder, folder_ids)
                if key in folders:
                    raise ValueError("用户信息编号重复，请检查文件夹名称")
                folders[key] = folder
    desktop = _desktop_path()
    if desktop.parent not in (PROFILE_ROOT, LEGACY / "profiles"):
        folders[_profile_id(desktop)] = desktop
    return folders


def _selected_folder(profile_id):
    if isinstance(profile_id, str) and profile_id:
        folder = _catalog().get(profile_id)
        if folder:
            return folder
    raise ValueError("用户信息文件夹不存在，请重新选择")


def resolve_profile(options, url):
    if not options.get("use_profile", True):
        return None
    with _PROFILE_LOCK:
        if options.get("profile_id"):
            return _selected_folder(options["profile_id"])
        return profile_path(url) if url and url != "about:blank" else None


def _can_remove(folder, desktop=None):
    return (folder.parent == PROFILE_ROOT and folder != (desktop or _desktop_path())
            and folder.resolve() == folder and not folder.is_symlink())


def _named_folder(name):
    # Apply Windows folder rules on every platform so the library stays portable.
    if (name in {".", ".."} or name.endswith(".") or re.search(r'[<>:"/\\|?*]', name)
            or re.fullmatch(r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", name.split(".")[0].rstrip())):
        raise ValueError("请使用有效的文件夹名称，不可包含路径或特殊字符")
    folder = PROFILE_ROOT / name
    if PROFILE_ROOT.resolve() != PROFILE_ROOT or folder.resolve().parent != PROFILE_ROOT or folder.is_symlink():
        raise ValueError("用户信息目录路径无效")
    return folder


def _move_and_save(source, target, labels):
    if target.exists() and target != source:
        raise ValueError("已存在同名文件夹")
    source.rename(target)
    try:
        _save_labels(labels)
    except Exception:
        target.rename(source)
        raise


def change_profile(action, profile_id="", name="", description=None):
    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        labels = _labels()
        folders = _catalog(labels)
        if action == "create":
            profile_id = uuid.uuid4().hex
            folder = None
        elif action in ("rename", "delete") and isinstance(profile_id, str) and profile_id in folders:
            folder = folders[profile_id]
        else:
            raise ValueError("用户信息文件夹不存在，请重新选择")

        if folder and (folder in _MANUAL_BROWSERS or folder in _ACTIVE_PROFILES):
            raise ValueError("文件夹正在使用，请先关闭浏览器或等待任务结束")
        if action == "delete":
            if not _can_remove(folder):
                raise ValueError("EasySpider 默认目录及旧版目录受保护")
            trash = ROOT / "deleted_profiles"
            trash.mkdir(exist_ok=True)
            if trash.resolve() != trash:
                raise ValueError("回收目录路径无效")
            destination = trash / folder.name
            if destination.exists():
                destination = trash / (folder.name + "-" + uuid.uuid4().hex[:10])
            labels.pop(profile_id, None)
            _move_and_save(folder, destination, labels)
            return profile_id

        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60 or any(ord(c) < 32 for c in name):
            raise ValueError("文件夹名称需为 1 到 60 个可见字符")
        name = name.strip()
        if description is None:
            description = labels.get(profile_id, {}).get("description", "")
        if not isinstance(description, str) or len(description) > 500:
            raise ValueError("文件夹说明最多 500 个字符")
        if any(key != profile_id and labels.get(key, {}).get("name", path.name).casefold() == name.casefold()
               for key, path in folders.items()):
            raise ValueError("已有同名用户信息，请换一个名称")

        record = labels.setdefault(profile_id, {})
        old_name = record.get("name", folder.name if folder else "")
        record.update(name=name, description=description.strip())
        if not folder:
            target = _named_folder(name)
            record["folder"] = name
            target.mkdir()
            try:
                _save_labels(labels)
            except Exception:
                target.rmdir()
                raise
        elif _can_remove(folder) and old_name != name:
            target = _named_folder(name)
            record["folder"] = name
            _move_and_save(folder, target, labels)
        else:
            _save_labels(labels)
        return profile_id


def list_profiles(electron_root: Path) -> list[dict]:
    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        labels = _labels()
        desktop = _desktop_path()
        items = []
        for key, folder in _catalog(labels).items():
            managed = _can_remove(folder, desktop)
            source = ("工作台" if managed else
                      "旧版" if folder.parent == LEGACY / "profiles" else "EasySpider")
            record = labels.get(key, {})
            items.append({
                "id": key, "name": record.get("name", folder.name), "source": source,
                "description": record.get("description", ""), "desktop_default": folder == desktop,
                "removable": managed, "easyspider_relative_path": os.path.relpath(folder, electron_root),
                "manual_browser_open": folder in _MANUAL_BROWSERS,
                "in_use_by_explore": folder in _ACTIVE_PROFILES,
            })
        return sorted(items, key=lambda item: (not item["desktop_default"], item["name"].casefold()))


def reserve_profile(options, url):
    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        folder = resolve_profile(options, url)
        if folder is None:
            return None
        if folder in _MANUAL_BROWSERS:
            raise ValueError("请先关闭此用户信息的预登录浏览器")
        if folder in _ACTIVE_PROFILES:
            raise ValueError("此用户信息正在执行其他任务")
        folder.mkdir(parents=True, exist_ok=True)
        _ACTIVE_PROFILES.add(folder)
        return folder


def release_profile(folder):
    with _PROFILE_LOCK:
        _ACTIVE_PROFILES.discard(folder)


def active_manual_browsers(electron_root: Path) -> list[dict]:
    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        entries = list(_MANUAL_BROWSERS.items())
    return [
        {
            "profile_name": pdir.name,
            "profile_dir": str(pdir),
            "profile_id": _profile_id(pdir),
            "easyspider_relative_path": os.path.relpath(pdir, electron_root),
            "url": meta.get("url", ""),
            "pid": meta["process"].pid if meta.get("process") else None,
        }
        for pdir, meta in entries
    ]


def open_manual_browser(raw_url: str, chrome_binary: Path, electron_root: Path, profile_id="") -> dict:
    url = normalize_profile_url(raw_url)
    binary = Path(chrome_binary)
    if not binary.is_file():
        raise FileNotFoundError(f"未找到内置 Chrome 可执行文件：{binary}")

    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        pdir = resolve_profile({"profile_id": profile_id}, url)
        rel_path = os.path.relpath(pdir, electron_root)
        if pdir in _ACTIVE_PROFILES:
            raise RuntimeError("该站点的浏览器正在被 AI 探索使用，请等探索结束后再打开")
        existing = _MANUAL_BROWSERS.get(pdir)
        if existing is not None:
            if existing.get("url") != url:
                raise ValueError("此用户信息已打开其他页面，请先关闭对应浏览器")
            proc = existing["process"]
            return {
                "ok": True,
                "already_open": True,
                "running": True,
                "url": existing.get("url", url),
                "profile_name": pdir.name,
                "profile_id": _profile_id(pdir),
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
        "profile_id": _profile_id(pdir),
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


def close_manual_browser(profile_id=None) -> dict:
    to_close: list[tuple[Path, subprocess.Popen]] = []
    with _PROFILE_LOCK:
        _prune_exited_manual_browsers_locked()
        for pdir, meta in list(_MANUAL_BROWSERS.items()):
            if profile_id is not None and _profile_id(pdir) != profile_id:
                continue
            proc = meta.get("process")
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


def is_verification_title(title):
    text = str(title or "").lower()
    return any(word in text for word in ("验证码", "安全验证", "captcha"))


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
    if state["captcha"] or "captcha" in path or is_verification_title(state["title"]):
        return "页面出现人工验证"
    if re.search(r"/(login|signin|sign-in|auth)(/|$)", path):
        return "页面跳转到登录页"
    if current.hostname != start.hostname and re.search(r"/(login|signin|sign-in|auth|authorize)(/|$)", path):
        return "页面跳转到第三方登录站"
    return ""


class LoginGate:
    def __init__(self, start_url, on_wait, on_resume, wait_seconds=LOGIN_WAIT_SECONDS, *, options=None):
        self.start_url = start_url
        self.options = options or {}
        self.profile_dir = resolve_profile(self.options, start_url)
        self.acquired = False
        self.on_wait = on_wait
        self.on_resume = on_resume
        self.wait_seconds = wait_seconds
        self.event = threading.Event()
        self.waiting = False
        self.cancelled = False
        self.used = False

    def acquire(self):
        self.profile_dir = reserve_profile(self.options, self.start_url)
        self.acquired = True

    def release(self):
        if self.acquired:
            release_profile(self.profile_dir)
            self.acquired = False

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
