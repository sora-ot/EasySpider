"""XPath guidance and evidence checks shared by generation, editing and repair."""
from __future__ import annotations

EXAMPLES = """
主 xpath 放首选定位器，fallback_xpaths 按可靠性降序排列，不重复主路径。优先用不同的定位依据。
优先稳定业务属性、标签、角色、容器内文本。避免动态 ID、整串样式类、深层绝对路径和无必要的位置索引。
例一，搜索按钮 <form role="search"><button id="search-btn" aria-label="搜索">搜索</button></form>
{"xpath":"//button[@id='search-btn']","fallback_xpaths":["//button[@aria-label='搜索']","//form[@role='search']//button[normalize-space(.)='搜索']"]}
例二，动态 ID 输入框 <label for="el-id-3872">用户名</label><input id="el-id-3872" name="username" placeholder="请输入用户名">
{"xpath":"//input[@name='username']","fallback_xpaths":["//input[@placeholder='请输入用户名']","//input[@id=//label[normalize-space(.)='用户名']/@for]"]}
例三，新闻列表和循环内标题字段（均须按实际 DOM 核对）
{"xpath":"//ul[@id='news-list']/li","fallback_xpaths":["//section[@aria-label='新闻列表']//li","//li[@data-type='news']"]}
{"name":"新闻标题","xpath":".//h2/a","fallback_xpaths":[".//a[@data-role='title']",".//a[contains(@class,'news-title')]"]}
只在同一页面、相同作用域内指向完全相同的元素，数量与顺序一致时才保留。没有可靠备选时少给或省略。
反例：//button[@id='search-btn'] 与 //*[@id='search-btn'] 依赖同一 ID，避免仅改写语法凑数。"""


def guidance(count=2, semantic=True, *, inspect=False):
    if not count:
        return ("优先稳定业务属性、标签、角色、容器内文本。避免动态 ID、绝对路径、位置索引。" if semantic else "") + "不要生成备用 XPath。"
    text = EXAMPLES if semantic else "主 xpath 和有序 fallback_xpaths 必须在同一作用域内匹配完全相同的有序元素。"
    text += f"每处尽量给出 {count} 条备用路径，最多 {count} 条，以此限制为准。"
    text += ("循环内部的相对定位器和备用路径均以 . 开头。固定列表 paths 使用逐行对应的 path_fallback_xpaths 二维数组，"
             "单元素循环 exit_element 的备用列表使用 exit_fallback_xpaths。")
    if inspect:
        text += ("先调用 inspect_xpath，在同一次请求中传 xpath 和 fallback_xpaths。循环字段加 scope_xpath。"
                 "根据 fallback_results 修正无效路径，只有 equivalent=true 才可保留。"
                 "在草稿和最终 workflow 的对应步骤、字段或条件上原样保存已验证的 fallback_xpaths。")
    return text


def equivalents(result, unique=False):
    if (result.get('partial') or not result.get('count') or
            ('scope_count' in result and not result.get('all_at_least_one_in_scope'))):
        return []
    if unique and not result.get('all_unique_in_scope', result['count'] == 1):
        return []
    return [r['xpath'] for r in result.get('fallback_results', []) if r.get('equivalent')]


def filter_step(step, approved, limit=3, previous=None, *, pass_target=False):
    """Check each locator independently. An existing choice belongs to one field/row only."""
    previous = previous or {}

    def keep(primary, paths, unique=False, prior=(), target=None):
        if not isinstance(paths, list) or not paths or not isinstance(primary, str) or not primary:
            return []
        candidates = list(dict.fromkeys(
            p for p in paths if isinstance(p, str) and p.strip() and p != primary and len(p) <= 12000))
        new = [p for p in candidates if p not in prior and p.startswith('.') == primary.startswith('.')][:limit]
        valid = []
        if new:
            valid = approved(primary, unique, new, target or step) if pass_target else approved(primary, unique, new)
        return [p for p in candidates if p in prior or p in valid][:3]

    def check(item, old, key='xpath', backup='fallback_xpaths', unique=False):
        if backup in item:
            primary = item.get(key)
            prior = old.get(backup, []) if old.get(key) == primary else []
            if old.get('frame_path') != item.get('frame_path') or previous.get('frame_path') != step.get('frame_path'):
                prior = []
            paths = keep(primary, item.pop(backup), unique, prior, item)
            if paths:
                item[backup] = paths

    check(step, previous, unique=step.get('op') in {'click', 'input', 'select', 'hover', 'keypress'})
    fields = {field.get('name'): field for field in previous.get('fields', [])}
    for field in step.get('fields', []):
        check(field, fields.get(field.get('name'), {}))
    branches = previous.get('branches', [])
    for i, branch in enumerate(step.get('branches', [])):
        check(branch, branches[i] if i < len(branches) else {})
    check(step, previous, 'exit_element', 'exit_fallback_xpaths')
    check(step.get('native_options', {}), previous.get('native_options', {}),
          'waitElement', 'waitElementFallbackXPaths')
    groups = step.pop('path_fallback_xpaths', None)
    if isinstance(groups, list):
        old = dict(zip(previous.get('paths', []), previous.get('path_fallback_xpaths', [])))
        paths = [keep(xp, groups[i] if i < len(groups) else [], prior=old.get(xp, []))
                 for i, xp in enumerate(step.get('paths', []))]
        if any(paths):
            step['path_fallback_xpaths'] = paths


def filter_changes(source, updated, *, snapshot=None, driver=None, scope=None, limit=2):
    """Keep existing choices for unchanged targets. Prove newly proposed choices before use."""
    from exploration_memory import inspect_xpath_in_snapshot, normalize_page_key
    from exploration_actions import INSPECT_XPATH_JS

    def walk(steps, scopes, page="", inherited=None):
        for step in steps:
            if step.get("op") == "open":
                page = step.get("url") or ""
            path = step.get("frame_path", inherited)
            yield step, scopes, step.get("page_url") or page, path
            parent = scopes
            if step.get("op") == "loop" and step.get("kind", "xpath") == "xpath":
                xpath = step["xpath"]
                parent = scopes + [xpath] if xpath.startswith(".") else [xpath]
            yield from walk(step.get("steps", []), parent, page, path)
            for branch in step.get("branches", []):
                yield from walk(branch.get("steps", []), scopes, page, path)
            if step.get("op") in ("click", "script"):
                page = ""

    from browser_backend import normalize_path

    def key(fp):
        return tuple((p.get("type"), p.get("css"), p.get("xpath"), p.get("origin"),
                      tuple(p.get("fallback_xpaths", [])), tuple(p.get("fallback_css", [])))
                     for p in normalize_path([] if fp is None else fp))

    def targets(step):
        return (step, *step.get("fields", []), *step.get("branches", []))

    existing = {}
    trusted = set()
    for item, sc, _, fp in walk(source, []):
        existing[item.get("step_id"), tuple(sc), key(fp)] = item
        for target in targets(item):
            path = key(target.get("frame_path"))
            trusted.update(path[:i] for i in range(1, len(path)+1))
    snapshot = snapshot or {}
    parent = key(snapshot.get("snapshot_path", snapshot.get("frame_path")))
    observed = driver.current_url if driver is not None else snapshot.get("main_url") or snapshot.get("url")

    def filter_hosts(target, matches_page):
        # Only a parent document can prove the identity of a frame host.
        # Live edits bind frame_id to locators already verified by FrameObservation.
        if driver is not None or "frame_path" not in target:
            return
        frame = normalize_path(target["frame_path"])
        for i, part in enumerate(frame):
            if key(frame[:i+1]) in trusted:
                continue
            if "css" in part:
                # lxml XPath evidence cannot establish CSS identity in a different shadow root.
                part.pop("fallback_css", None)
                continue
            backups = part.pop("fallback_xpaths", [])
            if backups and matches_page and snapshot.get("html") and key(frame[:i]) == parent:
                result = inspect_xpath_in_snapshot(snapshot, part["xpath"], 1, fallback_xpaths=backups)
                checked = equivalents(result, True)[:limit]
                if checked:
                    part["fallback_xpaths"] = checked
        target["frame_path"] = frame

    active = getattr(driver, "_active_frame_path", None) if driver is not None else None
    for step, scopes, page, frame in walk(updated, [scope] if scope else [], inherited=active):
        matches_page = not observed or not page or normalize_page_key(observed) == normalize_page_key(page)
        for target in targets(step):
            filter_hosts(target, matches_page)
        frame = step.get("frame_path", frame)
        old = existing.get((step.get("step_id"), tuple(scopes), key(frame)))
        if old == step:
            continue

        def approved(primary, unique, paths, target):
            path = target.get("frame_path", frame)
            if driver is None and key(path) != parent:
                return []
            if not matches_page:
                return []
            ctx = scopes if primary.startswith(".") else []
            if primary.startswith(".") and not ctx:
                return []
            if driver is not None:
                from browser_backend import in_document
                with in_document(driver, path):
                    result = driver.execute_script(INSPECT_XPATH_JS, primary, ctx, paths)
            elif snapshot and snapshot.get("html"):
                result = inspect_xpath_in_snapshot(snapshot, primary, 1, ctx, fallback_xpaths=paths)
            else:
                return []
            return equivalents(result, unique)

        filter_step(step, approved, limit, old if old and old.get("op") == step.get("op") else None, pass_target=True)
