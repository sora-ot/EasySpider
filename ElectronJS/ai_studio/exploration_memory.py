"""Exploration working memory, compact action log, and dual-signed workflow draft.

Separates four layers of state during browser exploration:
1. Full reversible backing logs (full_history, evidence_registry, snapshots_by_turn)
2. Unbounded compact action_log with single-field truncation and safety budget cap
3. Agent-managed short-term working memory (`history`, clamped to [1, keep_recent_max]
   with automatic error-recovery bounce) + overwritten `working_summary`
4. Revisable tree-structured `workflow_draft` of final `op` nodes with strict
   program-enforced dual sign-off (exact expression matching, scoped relative
   XPath verification, page URL & post-navigation context binding, and auto-
   invalidation on mutation).
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from lxml import etree, html as lxml_html

from generic_workflow import cleanup_mutually_exclusive_step_fields
from xpath_policy import equivalents, filter_step

DEFAULT_KEEP_RECENT = 2
MIN_KEEP_RECENT = 1
ERROR_MIN_KEEP_RECENT = 3
DEFAULT_KEEP_RECENT_MAX = 6

MAX_EVALUATE_RESULT_CHARS = 4000
MAX_SHORT_TERM_CHARS = 12000
MAX_ACTION_LOG_FIELD_CHARS = 240
MAX_ACTION_LOG_TOTAL_CHARS = 16000
MAX_WORKING_SUMMARY_CHARS = 500
MAX_SCOPES_CHECK = 500
PER_SCOPE_PREVIEW_LIMIT = 20

TRACKING_QUERY_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "yclid", "igshid",
    "mc_cid", "mc_eid", "spm", "scm", "_ga", "_gl", "_hsenc", "_hsmi",
    "_t", "_ts", "timestamp", "_", "cb", "cachebuster", "cache_bust",
    "nonce", "rnd", "rand",
}

VALID_WORKFLOW_OPS = {
    "open", "click", "input", "select", "hover", "script", "scroll",
    "extract", "extract_rows", "loop", "condition", "keypress", "wait",
    "assert", "break", "continue", "clear", "emit", "refresh",
}
CONTROL_OPS = {"open", "clear", "emit", "break", "continue", "refresh"}
SINGLE_ELEMENT_OPS = {"click", "input", "select", "hover", "keypress"}
EXPR_FIELDS = {"xpath", "fallback_xpaths", "code", "value_js", "paths", "fields", "branches"}
DRAFT_META_KEYS = {
    "step_id", "verified", "verification_status", "evidence_ids",
    "verified_context", "page_url", "preconditions", "reads", "writes", "note",
}
INSPECT_ATTR_KEYS = (
    "id", "name", "type", "role", "aria-label", "data-field",
    "data-row-key", "data-saved", "placeholder", "href", "class",
)


def _truncate_text(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 16)] + f"...[truncated:{len(text)}]"


def _norm_ws(value: str) -> str:
    return " ".join(str(value or "").split()).strip()


def _norm_js(code: str) -> str:
    return _norm_ws(code).rstrip(";").strip()


def _normalize_query(query: str) -> str:
    if not query:
        return ""
    pairs: list[tuple[str, str]] = []
    for k, v in parse_qsl(query, keep_blank_values=True):
        kl = k.strip().lower()
        if not kl or kl.startswith("utm_") or kl in TRACKING_QUERY_PARAMS:
            continue
        pairs.append((k, v))
    pairs.sort()
    return urlencode(pairs, doseq=True)


def _normalize_fragment(fragment: str) -> str:
    frag = (fragment or "").strip()
    if not frag:
        return ""
    # Preserve SPA route hashes (e.g. #/orders/1, #!/detail?id=2, #tab=score);
    # strip plain in-page scroll anchors (e.g. #top, #section-2).
    if not (frag.startswith(("/", "!/")) or any(ch in frag for ch in ("/", "?", "="))):
        return ""
    if "?" in frag:
        f_path, f_query = frag.split("?", 1)
        if f_path not in ("/", "!/"):
            f_path = f_path.rstrip("/")
        norm_fq = _normalize_query(f_query)
        return f"{f_path}?{norm_fq}" if norm_fq else f_path
    if frag not in ("/", "!/"):
        frag = frag.rstrip("/")
    return frag


def normalize_page_key(url: str) -> str:
    """Normalize a URL preserving semantic query params and SPA hash routes while stripping tracking noise and plain anchors."""
    if not isinstance(url, str) or not url.strip():
        return ""
    parts = urlsplit(url.strip())
    if parts.scheme and parts.netloc:
        path = parts.path or "/"
        if path != "/":
            path = path.rstrip("/")
        base = f"{parts.scheme.lower()}://{parts.netloc.lower()}{path}"
        norm_q = _normalize_query(parts.query)
        if norm_q:
            base = f"{base}?{norm_q}"
        norm_f = _normalize_fragment(parts.fragment)
        if norm_f:
            base = f"{base}#{norm_f}"
        return base
    return url.strip()


def normalize_scope_xpaths(raw: Any) -> list[str]:
    """Normalize optional scope_xpath (string or list of strings) into a list."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        val = _norm_ws(raw)
        return [val] if val else []
    if isinstance(raw, list):
        return [_norm_ws(x) for x in raw if isinstance(x, str) and _norm_ws(x)]
    return []


def _validate_xpath_syntax(xpath: str) -> str | None:
    if not isinstance(xpath, str) or not xpath.strip():
        return "XPath 不能为空"
    try:
        etree.XPath(xpath.strip())
    except etree.XPathError as exc:
        return f"XPath 语法无效：{exc}"
    return None


def has_top_level_return(code: str) -> bool:
    """Return True if JS function-body code has a `return` outside nested functions."""
    if not isinstance(code, str) or not code.strip():
        return False
    tokens: list[str] = []
    i = 0
    n = len(code)
    while i < n:
        ch = code[i]
        nxt = code[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and code[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (code[i] == "*" and code[i + 1] == "/"):
                i += 1
            i += 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if code[i] == "\\":
                    i += 2
                    continue
                if code[i] == quote:
                    i += 1
                    break
                i += 1
            tokens.append("STR")
            continue
        if ch == "=" and nxt == ">":
            tokens.append("=>")
            i += 2
            continue
        if ch in "{}()[].,;:":
            tokens.append(ch)
            i += 1
            continue
        if ch.isalpha() or ch in ("_", "$"):
            start = i
            i += 1
            while i < n and (code[i].isalnum() or code[i] in ("_", "$")):
                i += 1
            tokens.append(code[start:i])
            continue
        i += 1

    brace_stack: list[str] = []
    paren_stack: list[bool] = []
    prev_closed_func_params = False
    for idx, tok in enumerate(tokens):
        prev = tokens[idx - 1] if idx > 0 else ""
        if tok == "(":
            is_func_params = prev == "function" or (
                idx >= 2 and tokens[idx - 2] == "function" and re.fullmatch(r"[A-Za-z_$][\w$]*", prev) is not None
            )
            paren_stack.append(is_func_params)
            prev_closed_func_params = False
        elif tok == ")":
            prev_closed_func_params = paren_stack.pop() if paren_stack else False
        elif tok == "{":
            is_func_brace = prev == "=>" or prev_closed_func_params
            brace_stack.append("func" if is_func_brace else "block")
            prev_closed_func_params = False
        elif tok == "}":
            if brace_stack:
                brace_stack.pop()
            prev_closed_func_params = False
        else:
            if tok == "return" and "func" not in brace_stack:
                return True
            prev_closed_func_params = False
    return False


def _serialize_lxml_node(node: Any, scope_index: int | None = None) -> dict[str, Any]:
    if isinstance(node, etree._Element):
        tag = str(node.tag).lower() if isinstance(node.tag, str) else str(node.tag)
        text = " ".join(node.itertext()).strip()[:500]
        attrs = {k: str(node.attrib[k])[:160] for k in INSPECT_ATTR_KEYS if k in node.attrib}
        val = ""
        if tag == "input":
            if (node.attrib.get("type") or "").lower() not in ("password", "hidden"):
                val = str(node.attrib.get("value", ""))[:200]
        elif tag == "textarea":
            val = (node.text or "")[:200]
        elif tag == "select":
            selected = node.xpath(".//option[@selected]")
            if selected:
                val = str(selected[0].attrib.get("value", "".join(selected[0].itertext()).strip()))[:200]
        outer = lxml_html.tostring(node, encoding="unicode")[:2500]
        entry: dict[str, Any] = {"tag": tag, "text": text, "attrs": attrs, "outerHTML": outer}
        if scope_index is not None:
            entry["scope_index"] = scope_index
        if tag in ("input", "textarea", "select"):
            entry["value"] = val
        return entry
    fallback: dict[str, Any] = {"tag": "#value", "text": str(node)[:500], "outerHTML": ""}
    if scope_index is not None:
        fallback["scope_index"] = scope_index
    return fallback


def inspect_xpath_in_snapshot(
    snapshot: dict[str, Any],
    xpath: str,
    snapshot_turn: int,
    scope_xpaths: list[str] | None = None,
    *,
    max_scopes: int = MAX_SCOPES_CHECK,
    fallback_xpaths: list[str] | None = None,
) -> dict[str, Any]:
    """Evaluate a global or scoped XPath offline against a previously captured DOM snapshot."""
    scopes = normalize_scope_xpaths(scope_xpaths)
    for sx in scopes:
        serr = _validate_xpath_syntax(sx)
        if serr:
            raise ValueError(f"scope_xpath {serr}")
    raw_html = snapshot.get("html") or ""
    if not raw_html.strip():
        raise ValueError(f"第 {snapshot_turn} 轮历史快照缺少 HTML 内容")
    tree = lxml_html.fromstring(raw_html)


    scope_cap = max(1, int(max_scopes))
    roots: list[Any] = [tree]
    scope_truncated = False
    total_scope_count = 0
    for sx in scopes:
        next_roots: list[Any] = []
        level_total = 0
        for root in roots:
            found = root.xpath(sx)
            if isinstance(found, list):
                elem_nodes = [n for n in found if isinstance(n, etree._Element)]
                level_total += len(elem_nodes)
                for node in elem_nodes:
                    if len(next_roots) < scope_cap:
                        next_roots.append(node)
                    else:
                        scope_truncated = True
        roots = next_roots
        total_scope_count = level_total

    def query(path):
        groups = []
        try:
            for root in roots:
                found = root.xpath(path)
                if not isinstance(found, list):
                    if not scopes and not fallback_xpaths:
                        return {"count": int(found not in (None, False, "")), "source": "snapshot",
                                "snapshot_turn": snapshot_turn, "snapshot_url": snapshot.get("url", ""),
                                "scalar": _truncate_text(found, 500), "elements": []}, []
                    raise ValueError("XPath 必须定位元素")
                groups.append(found)
        except (etree.XPathError, ValueError, TypeError) as exc:
            if not fallback_xpaths:
                raise ValueError(str(exc)) from exc
            return {"count": 0, "elements": [], "error": str(exc)[:300], "source": "snapshot"}, []
        if not scopes:
            return {"count": len(groups[0]), "source": "snapshot", "snapshot_turn": snapshot_turn,
                    "snapshot_url": snapshot.get("url", ""),
                    "elements": [_serialize_lxml_node(n) for n in groups[0][:8]]}, groups
        checked_count = len(roots)
        partial = bool(scope_truncated or checked_count < total_scope_count)
        per_scope_counts: list[int] = []
        non_unique_samples: list[dict[str, int]] = []
        elements: list[dict[str, Any]] = []
        total_matches = 0
        all_ge_one = checked_count > 0
        all_eq_one = checked_count > 0
        for si in range(checked_count):
            matched = groups[si]
            count_i = len(matched) if isinstance(matched, list) else (1 if matched not in (None, False, "") else 0)
            if si < PER_SCOPE_PREVIEW_LIMIT:
                per_scope_counts.append(count_i)
            if count_i < 1:
                all_ge_one = False
            if count_i != 1:
                all_eq_one = False
                if len(non_unique_samples) < 5:
                    non_unique_samples.append({"scope_index": si, "count": count_i})
            total_matches += count_i
            if isinstance(matched, list):
                for node in matched:
                    if len(elements) >= 8:
                        break
                    elements.append(_serialize_lxml_node(node, scope_index=si))
        out: dict[str, Any] = {
            "count": total_matches,
            "scope_count": total_scope_count,
            "checked_scope_count": checked_count,
            "partial": partial,
            "per_scope_counts": per_scope_counts,
            "all_at_least_one_in_scope": (not partial) and all_ge_one,
            "all_unique_in_scope": (not partial) and all_eq_one,
            "scope_xpaths": scopes,
            "source": "snapshot",
            "snapshot_turn": snapshot_turn,
            "snapshot_url": snapshot.get("url", ""),
            "elements": elements,
        }
        if non_unique_samples:
            out["non_unique_samples"] = non_unique_samples
        return out, groups

    result, groups = query(xpath)
    if fallback_xpaths:
        result["xpath"] = xpath
        result["fallback_results"] = []
        for path in fallback_xpaths:
            other, rows = query(path)
            counts = ("error" not in result and "error" not in other
                      and [len(g) for g in groups] == [len(g) for g in rows])
            same = result["count"] > 0 and counts and all(set(g) == set(row) and all(isinstance(n, etree._Element) for n in g)
                                  for g, row in zip(groups, rows))
            ordered = same and groups == rows
            other.update(xpath=path, same_count=counts, same_elements=same, same_order=ordered,
                         equivalent=ordered and path != xpath and result["count"] > 0
                         and not result.get("partial") and result.get("all_at_least_one_in_scope", True))
            result["fallback_results"].append(other)
    return result


def _evaluate_program_passed(action: dict[str, Any] | None, result: Any, ok: bool) -> bool:
    if not ok or not isinstance(action, dict):
        return False
    kind = action.get("action")
    if kind == "inspect_xpath":
        if not isinstance(result, dict):
            return False
        scopes = normalize_scope_xpaths(action.get("scope_xpaths") or action.get("scope_xpath"))
        if scopes:
            if result.get("partial"):
                return False
            scope_count = int(result.get("scope_count", 0))
            per_counts = result.get("per_scope_counts") or []
            checked = int(result.get("checked_scope_count", len(per_counts)))
            if scope_count < 1 or checked < scope_count or int(result.get("count", 0)) < 1:
                return False
            if "all_at_least_one_in_scope" in result:
                return bool(result["all_at_least_one_in_scope"])
            return bool(per_counts) and all(int(c) >= 1 for c in per_counts)
        return int(result.get("count", 0)) >= 1
    if kind == "evaluate":
        return result is not None
    if kind == "wait":
        return isinstance(result, dict) and bool(result.get("ready"))
    if kind in {"click", "input", "select", "hover", "keypress", "scroll"}:
        return True
    return False


def _summarize_result(action: dict[str, Any] | None, result: Any, ok: bool, error: str) -> str:
    if not ok:
        return _truncate_text(f"error: {error}", MAX_ACTION_LOG_FIELD_CHARS)
    kind = action.get("action") if isinstance(action, dict) else ""
    if kind == "inspect_xpath" and isinstance(result, dict):
        count = result.get("count", 0)
        els = result.get("elements") or []
        tags = list(dict.fromkeys(str(e.get("tag", "")) for e in els if isinstance(e, dict)))[:4]
        sample = ""
        if els and isinstance(els[0], dict):
            sample = els[0].get("text") or els[0].get("value") or ""
            if not sample and isinstance(els[0].get("attrs"), dict):
                sample = els[0]["attrs"].get("data-field") or els[0]["attrs"].get("aria-label") or els[0]["attrs"].get("id") or ""
        prefix = f"snapshot@{result['snapshot_turn']} " if result.get("source") == "snapshot" else ""
        scope_part = ""
        if result.get("scope_count") is not None:
            partial_tag = (
                f"partial({result.get('checked_scope_count', 0)}/{result['scope_count']}) "
                if result.get("partial")
                else ""
            )
            scope_part = f"scopes={result['scope_count']} {partial_tag}per={result.get('per_scope_counts', [])[:5]} "
        text = f"{prefix}{scope_part}count={count}"
        if tags:
            text += f" tags={tags}"
        if sample:
            text += f" sample={sample[:80]!r}"
        return _truncate_text(text, MAX_ACTION_LOG_FIELD_CHARS)
    if kind == "evaluate":
        if result is None:
            return "returned null/undefined"
        return _truncate_text(
            f"type={type(result).__name__} val={json.dumps(result, ensure_ascii=False, default=str)}",
            MAX_ACTION_LOG_FIELD_CHARS,
        )
    if kind == "wait" and isinstance(result, dict):
        return _truncate_text(f"ready={result.get('ready')} val={result.get('result')}", MAX_ACTION_LOG_FIELD_CHARS)
    return _truncate_text(result, MAX_ACTION_LOG_FIELD_CHARS)


def _bound_result_for_short_term(action: dict[str, Any] | None, result: Any) -> Any:
    if not isinstance(action, dict):
        return result
    if action.get("action") == "evaluate":
        serialized = json.dumps(result, ensure_ascii=False, default=str)
        if len(serialized) > MAX_EVALUATE_RESULT_CHARS:
            return {
                "truncated": True,
                "original_chars": len(serialized),
                "preview": serialized[: MAX_EVALUATE_RESULT_CHARS - 64] + "...[truncated]",
            }
    return copy.deepcopy(result)


def _downgrade_history_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Strip bulky outerHTML/payload from an older short-term history entry."""
    compact = copy.deepcopy(entry)
    result = compact.get("result")
    if isinstance(result, dict) and "elements" in result and isinstance(result["elements"], list):
        compact["result"] = {
            **{k: v for k, v in result.items() if k != "elements"},
            "elements": [
                {k: v for k, v in el.items() if k != "outerHTML"}
                for el in result["elements"][:4]
                if isinstance(el, dict)
            ],
            "outerHTML_omitted": True,
        }
    elif "result" in compact:
        compact["result"] = _truncate_text(compact["result"], 400)
    return compact


def _xpath_matches_evidence(
    step_xpath: str,
    ev: dict[str, Any],
    *,
    require_unique: bool = False,
    expected_scopes: list[str] | None = None,
    is_relative: bool = False,
) -> tuple[bool, str | None]:
    """Strict exact normalized equality + exact scope chain binding (no suffix/substring loopholes)."""
    if not ev.get("program_passed"):
        return False, None
    sx = _norm_ws(step_xpath)
    if not sx:
        return False, None
    ev_xpath = _norm_ws(ev.get("xpath", ""))
    if not ev_xpath or ev_xpath != sx:
        return False, None

    ev_scopes = normalize_scope_xpaths(ev.get("scope_xpaths"))
    exp_scopes = normalize_scope_xpaths(expected_scopes)
    if is_relative:
        if not exp_scopes:
            return False, f"相对 XPath {sx!r} 必须位于 loop(kind=xpath) 内部才能完成作用域双签"
        if ev_scopes != exp_scopes:
            return False, (
                f"证据 {ev['ev_id']} 的作用域为 {ev_scopes}，与当前循环作用域 {exp_scopes} 不一致"
            )
        checked_sc = ev.get("checked_scope_count")
        total_sc = ev.get("scope_count")
        if ev.get("partial") or (
            checked_sc is not None and total_sc is not None and int(checked_sc) < int(total_sc)
        ):
            return False, (
                f"证据 {ev['ev_id']} 作用域采样不完整(partial: {checked_sc}/{total_sc})，禁止据此双签"
            )
        if require_unique and ev.get("all_unique_in_scope") is not True:
            extra = (
                f"non_unique={ev.get('non_unique_samples')}"
                if ev.get("non_unique_samples")
                else f"per_scope={ev.get('per_scope_counts')}"
            )
            return False, (
                f"证据 {ev['ev_id']} 在循环作用域内并非每行唯一匹配（{extra}）"
            )
        return True, None

    if ev_scopes:
        return False, f"证据 {ev['ev_id']} 是带作用域的相对证据 {ev_scopes}，不能验证全局 XPath"
    if require_unique and ev.get("action") == "inspect_xpath":
        count = ev.get("count")
        if count is not None and int(count) != 1:
            return False, f"证据 {ev['ev_id']} 匹配了 {count} 个元素，非相对单元素操作要求唯一匹配(count=1)"
    return True, None


def _js_matches_evidence(step_code: str, ev: dict[str, Any]) -> bool:
    """Strict exact normalized equality for JS evidence (no substring matching)."""
    if not ev.get("program_passed"):
        return False
    if ev.get("action") not in {"evaluate", "scroll", "wait"}:
        return False
    sc = _norm_js(step_code)
    ec = _norm_js(ev.get("code", ""))
    if not sc or not ec:
        return False
    return sc == ec


def _detect_fetch_detail_shortcut(code: Any) -> bool:
    """Detect JS scripts that fetch and parse linked HTML pages instead of navigating/clicking."""
    if not isinstance(code, str) or not code.strip():
        return False
    if not re.search(r"\b(?:fetch\s*\(|new\s+XMLHttpRequest\b)", code):
        return False
    return bool(re.search(r"\b(?:DOMParser|parseFromString)\b|\.\s*text\s*\(\s*\)", code))


def _step_static_warnings(step: dict[str, Any]) -> list[str]:
    """Run lightweight static syntax and top-level return checks on a draft step."""
    warnings: list[str] = []
    op = step.get("op")
    sid = step.get("step_id", "?")
    if op in {"click", "input", "select", "hover"}:
        err = _validate_xpath_syntax(step.get("xpath", ""))
        if err:
            warnings.append(f"步骤 {sid}({op}) {err}")
        if op == "input":
            if step.get("value_js") and not has_top_level_return(step["value_js"]):
                warnings.append(f"步骤 {sid}(input.value_js) 缺少最外层 return")
            if step.get("blur") is not None and not isinstance(step["blur"], bool):
                warnings.append(f"步骤 {sid}(input.blur) 必须是布尔值")
    elif op == "keypress" and step.get("xpath"):
        err = _validate_xpath_syntax(step.get("xpath", ""))
        if err:
            warnings.append(f"步骤 {sid}(keypress) {err}")
    elif op == "wait":
        has_xpath = isinstance(step.get("xpath"), str) and bool(step["xpath"].strip())
        has_code = isinstance(step.get("code"), str) and bool(step["code"].strip())
        if has_xpath and has_code:
            warnings.append(f"步骤 {sid}(wait) 不能同时包含 code 和 xpath，请只保留其一")
        elif has_xpath:
            err = _validate_xpath_syntax(step.get("xpath", ""))
            if err:
                warnings.append(f"步骤 {sid}(wait) {err}")
        elif has_code:
            if not has_top_level_return(step["code"]):
                warnings.append(
                    f"步骤 {sid}(wait) 的 JS 缺少最外层 return（内部 IIFE 的 return 不会作为外层返回值，请写成 return ... 或 return (function(){{...}})();）"
                )
        else:
            warnings.append(f"步骤 {sid}(wait) 必须提供 code 或 xpath")
    elif op == "assert":
        code = step.get("code", "")
        if not isinstance(code, str) or not code.strip():
            warnings.append(f"步骤 {sid}(assert) 缺少 code")
        elif not has_top_level_return(code):
            warnings.append(
                f"步骤 {sid}(assert) 的 JS 缺少最外层 return（请在外层显式 return 布尔条件）"
            )
    elif op == "loop":
        kind = step.get("kind", "xpath")
        if kind == "xpath":
            xp = str(step.get("xpath", "")).strip()
            err = _validate_xpath_syntax(xp)
            if err:
                warnings.append(f"步骤 {sid}(loop:xpath) {err}")
        elif kind == "fixed_elements":
            paths = step.get("paths") or []
            if not isinstance(paths, list) or not paths:
                warnings.append(f"步骤 {sid}(loop:fixed_elements) 需要非空 paths 数组")
            else:
                for p in paths:
                    err = _validate_xpath_syntax(p)
                    if err:
                        warnings.append(f"步骤 {sid}(loop:fixed_elements) {err}")
        elif kind == "js":
            code = step.get("code", "")
            if not isinstance(code, str) or not code.strip():
                warnings.append(f"步骤 {sid}(loop:js) 缺少循环条件 code")
            elif not has_top_level_return(code):
                warnings.append(
                    f"步骤 {sid}(loop:js) 的条件 JS 缺少最外层 return（请在外层显式 return 布尔条件）"
                )
    elif op == "extract":
        fields = step.get("fields") or []
        if not isinstance(fields, list) or not fields:
            warnings.append(f"步骤 {sid}(extract) 至少需要一个字段")
        else:
            for field in fields:
                if not isinstance(field, dict):
                    warnings.append(f"步骤 {sid}(extract) 字段必须是对象")
                    continue
                err = _validate_xpath_syntax(field.get("xpath", ""))
                if err:
                    warnings.append(f"步骤 {sid}(extract:{field.get('name', '?')}) {err}")
                elif re.search(r"/@[A-Za-z_][\w.-]*$", str(field.get("xpath", "")).strip()):
                    warnings.append(
                        f"步骤 {sid}(extract:{field.get('name', '?')}) 的 XPath 以 /@属性名 结尾，原生 extract 仅定位元素节点，请改用元素 XPath 或 extract_rows"
                    )
    elif op == "extract_rows":
        code = step.get("code", "")
        if not isinstance(code, str) or not code.strip():
            warnings.append(f"步骤 {sid}(extract_rows) 缺少 code")
        elif not has_top_level_return(code):
            warnings.append(f"步骤 {sid}(extract_rows) 的 JS 缺少最外层 return")
        if _detect_fetch_detail_shortcut(code):
            warnings.append(
                f"步骤 {sid}(extract_rows) 疑似使用 fetch/XMLHttpRequest 直接拉取页面 HTML 绕过真实点击跳转；列表进详情请改用原生 loop(kind='xpath') + click(new_tab=true) + wait + extract"
            )
    elif op == "script":
        if _detect_fetch_detail_shortcut(step.get("code", "")):
            warnings.append(
                f"步骤 {sid}(script) 疑似使用 fetch/XMLHttpRequest 直接拉取页面 HTML 绕过真实点击跳转；列表进详情请改用原生 loop(kind='xpath') + click(new_tab=true) + wait + extract"
            )
    elif op == "condition":
        for idx, br in enumerate(step.get("branches") or []):
            if not isinstance(br, dict):
                continue
            btype = br.get("type", "default")
            if btype == "element":
                err = _validate_xpath_syntax(br.get("xpath", ""))
                if err:
                    warnings.append(f"步骤 {sid}(condition[{idx}]) {err}")
            elif btype == "js" and not has_top_level_return(br.get("code", "")):
                warnings.append(f"步骤 {sid}(condition[{idx}]) 的条件 JS 缺少最外层 return")
    return warnings


def _required_checks_for_step(step: dict[str, Any]) -> tuple[list[tuple[str, str, bool, bool]], list[str]]:
    """Return (xpath_checks, js_checks) needed for dual sign-off.

    Each xpath check is (xpath, kind, require_unique, is_relative).
    """
    op = step.get("op")
    xpaths: list[tuple[str, str, bool, bool]] = []
    js_codes: list[str] = []
    if op in CONTROL_OPS:
        return xpaths, js_codes
    if op in SINGLE_ELEMENT_OPS:
        xpath = step.get("xpath", "")
        if xpath:
            is_rel = bool(step.get("relative")) or str(xpath).strip().startswith(".")
            xpaths.append((xpath, op, True, is_rel))
        if op == "input" and step.get("value_js"):
            js_codes.append(step["value_js"])
    elif op in {"script", "scroll", "extract_rows", "assert"}:
        if step.get("code"):
            js_codes.append(step["code"])
    elif op == "wait":
        if step.get("code"):
            js_codes.append(step["code"])
        elif step.get("xpath"):
            xp = step["xpath"]
            xpaths.append((xp, "wait", False, str(xp).strip().startswith(".")))
    elif op == "extract":
        for field in step.get("fields") or []:
            if isinstance(field, dict) and field.get("xpath"):
                xp = field["xpath"]
                is_rel = bool(field.get("relative")) or str(xp).strip().startswith(".")
                xpaths.append((xp, "extract", False, is_rel))
    elif op == "loop":
        kind = step.get("kind", "xpath")
        if kind == "xpath" and step.get("xpath"):
            xp = step["xpath"]
            xpaths.append((xp, "loop", False, str(xp).strip().startswith(".")))
        elif kind == "fixed_elements":
            for path in step.get("paths") or []:
                xpaths.append((path, "loop", False, str(path).strip().startswith(".")))
        elif kind == "js" and step.get("code"):
            js_codes.append(step["code"])
    elif op == "condition":
        for br in step.get("branches") or []:
            if not isinstance(br, dict):
                continue
            if br.get("type") == "element" and br.get("xpath"):
                xp = br["xpath"]
                xpaths.append((xp, "condition", False, str(xp).strip().startswith(".")))
            elif br.get("type") == "js" and br.get("code"):
                js_codes.append(br["code"])
    return xpaths, js_codes


def _snapshot_document(snapshot, fid):
    if not fid or fid == "MAIN":
        return snapshot
    return next((f for f in snapshot.get("frames", []) if f["frame_id"] == fid), None)


def _check_target(step, index, script=False):
    if step["op"] == "extract":
        return [f for f in step["fields"] if f.get("xpath")][index]
    if step["op"] == "condition":
        return [b for b in step["branches"] if b.get("type") == ("js" if script else "element")
                and b.get("code" if script else "xpath")][index]
    return step


class ExplorationMemory:
    """Manages exploration logs, adaptive short-term memory, and dual-signed workflow draft."""

    def __init__(
        self,
        *,
        keep_recent_max: int = DEFAULT_KEEP_RECENT_MAX,
        strict_verified: bool = False,
        start_url: str = "",
    ):
        self.keep_recent_max = max(MIN_KEEP_RECENT, int(keep_recent_max))
        self.strict_verified = bool(strict_verified)
        self.start_url = start_url or ""
        self.effective_k = min(DEFAULT_KEEP_RECENT, self.keep_recent_max)
        self.last_keep_recent_requested: int | None = None
        self.working_summary = ""
        self.full_history: list[dict[str, Any]] = []
        self.action_log: list[dict[str, Any]] = []
        self.evidence_registry: dict[str, dict[str, Any]] = {}
        self.snapshots_by_turn: dict[int, dict[str, Any]] = {}
        self.draft_steps: list[dict[str, Any]] = []
        self.last_draft_warnings: list[str] = []
        self._step_counter = 0

    def _next_step_id(self) -> str:
        self._step_counter += 1
        return f"s{self._step_counter}"

    def register_snapshot(self, turn: int, snapshot: dict[str, Any]) -> None:
        self.snapshots_by_turn[int(turn)] = snapshot

    def inspect_snapshot_xpath(
        self,
        snapshot_turn: int,
        xpath: str,
        scope_xpaths: list[str] | None = None,
        fallback_xpaths: list[str] | None = None, frame_id=None,
    ) -> dict[str, Any]:
        turn_id = int(snapshot_turn)
        if turn_id not in self.snapshots_by_turn:
            available = sorted(self.snapshots_by_turn)
            raise ValueError(f"历史快照第 {turn_id} 轮不存在；可用轮次：{available}")
        doc = _snapshot_document(self.snapshots_by_turn[turn_id], frame_id)
        if not doc or not doc.get("html"):
            raise ValueError("历史快照未记录该框架 DOM")
        return inspect_xpath_in_snapshot(doc, xpath, turn_id, scope_xpaths=scope_xpaths,
                                         fallback_xpaths=fallback_xpaths)

    def record_turn(
        self,
        *,
        turn: int,
        raw_decision: Any,
        normalized_action: dict[str, Any] | None,
        ok: bool,
        result: Any = None,
        error: str = "",
        url: str = "",
        dom_sha256: str = "",
        post_url: str = "",
        snapshot_turn: int | None = None,
        responses: Any = None,
    ) -> str:
        ev_id = f"ev_{turn}"
        kind = normalized_action.get("action") if isinstance(normalized_action, dict) else "invalid"
        passed = _evaluate_program_passed(normalized_action, result, ok)
        source = "snapshot" if snapshot_turn is not None else "live"
        summary = _summarize_result(normalized_action, result, ok, error)

        ev_url = url
        ev_dom_sha = dom_sha256
        if snapshot_turn is not None and int(snapshot_turn) in self.snapshots_by_turn:
            snap = self.snapshots_by_turn[int(snapshot_turn)]
            ev_url = snap.get("url", url)
            ev_dom_sha = snap.get("sha256", dom_sha256)
        elif not ev_dom_sha and int(turn) in self.snapshots_by_turn:
            ev_dom_sha = self.snapshots_by_turn[int(turn)].get("sha256", "")

        page_key = normalize_page_key(ev_url)
        post_page_key = normalize_page_key(post_url) if post_url else page_key
        navigated = bool(ok and source == "live" and page_key and post_page_key and post_page_key != page_key)

        # 1. Full reversible backing record
        full_entry: dict[str, Any] = {
            "turn": turn,
            "ev_id": ev_id,
            "decision": normalized_action if ok and normalized_action is not None else raw_decision,
        }
        if ok:
            full_entry["result"] = result
        else:
            full_entry["error"] = error
            if responses is not None:
                full_entry["response_errors"] = [a.get("error", "") for a in responses]
        self.full_history.append(full_entry)

        # 2. Evidence registry (objective ground truth + page provenance owned by program)
        ev_record: dict[str, Any] = {
            "ev_id": ev_id,
            "turn": turn,
            "action": kind,
            "source": source,
            "snapshot_turn": snapshot_turn,
            "url": ev_url,
            "page_key": page_key,
            "dom_sha256": ev_dom_sha,
            "post_url": post_url or ev_url,
            "post_page_key": post_page_key,
            "navigated": navigated,
            "program_passed": passed,
            "summary": summary,
            "error": error,
        }
        if isinstance(normalized_action, dict):
            fid = normalized_action.get("frame_id") or "MAIN"
            doc = _snapshot_document(self.snapshots_by_turn.get(snapshot_turn or turn, {}), fid) or {}
            ev_record.update(frame_id=fid, frame_path=doc.get("frame_path", []),
                             document_version=doc.get("document_version"), document_url=doc.get("url", ev_url),
                             dom_sha256=doc.get("sha256", ev_dom_sha))
            if normalized_action.get("xpath"):
                ev_record["xpath"] = normalized_action["xpath"]
            scopes = normalize_scope_xpaths(
                normalized_action.get("scope_xpaths") or normalized_action.get("scope_xpath")
            )
            if scopes:
                ev_record["scope_xpaths"] = scopes
            if normalized_action.get("code"):
                ev_record["code"] = normalized_action["code"]
        if kind == "inspect_xpath" and isinstance(result, dict):
            ev_record["count"] = int(result.get("count", 0))
            if result.get("fallback_results"):
                ev_record["verified_fallbacks"] = equivalents(result)
            if result.get("scope_count") is not None:
                sc = int(result.get("scope_count", 0))
                per_counts = list(result.get("per_scope_counts") or [])
                checked_sc = int(result.get("checked_scope_count", len(per_counts)))
                partial = bool(result.get("partial")) or (checked_sc < sc)
                ev_record["scope_count"] = sc
                ev_record["checked_scope_count"] = checked_sc
                ev_record["partial"] = partial
                ev_record["per_scope_counts"] = per_counts
                ev_record["all_unique_in_scope"] = (not partial) and bool(result.get("all_unique_in_scope"))
                if result.get("non_unique_samples"):
                    ev_record["non_unique_samples"] = list(result["non_unique_samples"])
        elif kind in SINGLE_ELEMENT_OPS and ok:
            ev_record["count"] = 1
        self.evidence_registry[ev_id] = ev_record

        # 3. Unbounded compact action_log (no outerHTML, single-field truncation)
        log_entry: dict[str, Any] = {
            "turn": turn,
            "ev_id": ev_id,
            "action": kind,
            "program_passed": passed,
            "summary": summary,
        }
        if ev_record.get("frame_id", "MAIN") != "MAIN":
            log_entry["frame_id"] = ev_record["frame_id"]
        if source == "snapshot":
            log_entry["snapshot_turn"] = snapshot_turn
        if ev_url:
            log_entry["url"] = _truncate_text(ev_url, 120)
        if navigated:
            log_entry["navigated_to"] = _truncate_text(post_url, 120)
        if isinstance(normalized_action, dict):
            if ev_record.get("scope_xpaths"):
                log_entry["scope_xpaths"] = [
                    _truncate_text(s, MAX_ACTION_LOG_FIELD_CHARS) for s in ev_record["scope_xpaths"]
                ]
            if normalized_action.get("xpath"):
                log_entry["xpath"] = _truncate_text(normalized_action["xpath"], MAX_ACTION_LOG_FIELD_CHARS)
            if normalized_action.get("code"):
                log_entry["code"] = _truncate_text(_norm_ws(normalized_action["code"]), MAX_ACTION_LOG_FIELD_CHARS)
        if not ok and error:
            log_entry["error"] = _truncate_text(error, MAX_ACTION_LOG_FIELD_CHARS)
        self.action_log.append(log_entry)
        return ev_id

    # ---- Verification & Draft Tree Helpers ----

    @staticmethod
    def _make_page_state(initial_url: str) -> dict[str, Any]:
        pk = normalize_page_key(initial_url)
        return {
            "page_key": pk,
            "min_live_turn": 0,
            "max_live_turn": 0,
            "ambiguous": False,
            "possible_pages": set(),
            "visited_pages": set(),
            "has_steps": False,
        }

    @staticmethod
    def _clone_page_state(state: dict[str, Any]) -> dict[str, Any]:
        return {
            "page_key": state["page_key"],
            "min_live_turn": state["min_live_turn"],
            "max_live_turn": state["max_live_turn"],
            "ambiguous": state["ambiguous"],
            "possible_pages": set(state["possible_pages"]),
            "visited_pages": set(state["visited_pages"]),
            "has_steps": state["has_steps"],
        }

    @staticmethod
    def _merge_page_states(states: list[dict[str, Any]]) -> dict[str, Any]:
        if not states:
            return ExplorationMemory._make_page_state("")
        min_turn = max(s["min_live_turn"] for s in states)
        max_turn = max(s["max_live_turn"] for s in states)
        visited: set[str] = set()
        for s in states:
            visited.update(s["visited_pages"])
        has_steps = any(s["has_steps"] for s in states)
        any_ambiguous = any(s["ambiguous"] for s in states)
        possible: set[str] = set()
        for s in states:
            if s["ambiguous"]:
                possible.update(s["possible_pages"])
            elif s["page_key"]:
                possible.add(s["page_key"])
        if any_ambiguous or len(possible) > 1:
            return {
                "page_key": "",
                "min_live_turn": min_turn,
                "max_live_turn": max_turn,
                "ambiguous": True,
                "possible_pages": possible,
                "visited_pages": visited,
                "has_steps": True,
            }
        common_pk = next(iter(possible), "")
        return {
            "page_key": common_pk,
            "min_live_turn": min_turn,
            "max_live_turn": max_turn,
            "ambiguous": False,
            "possible_pages": set(),
            "visited_pages": visited,
            "has_steps": has_steps,
        }

    def _reentry_live_turn_barrier(self, target_pk: str, other_pages: set[str]) -> int:
        """Minimum live turn required when explicitly re-opening a previously visited page with zero prior verified turns."""
        live_evs = [ev for ev in self.evidence_registry.values() if ev.get("source") == "live"]
        if not live_evs:
            return 0
        other_turns = [
            int(ev.get("turn", 0))
            for ev in live_evs
            if (ev.get("page_key") in other_pages) or (ev.get("post_page_key") in other_pages)
        ]
        leave_turns = [
            int(ev.get("turn", 0))
            for ev in live_evs
            if ev.get("page_key") == target_pk and ev.get("navigated")
        ]
        first_transitions = [*other_turns, *leave_turns]
        if first_transitions:
            return min(first_transitions)
        # Exploration never actually visited the intervening page(s) or left target_pk,
        # so no earlier live evidence was observed after such a round-trip.
        return max(int(ev.get("turn", 0)) for ev in live_evs)

    def _advance_page_state_on_open(self, page_state: dict[str, Any], url: str) -> None:
        new_pk = normalize_page_key(url)
        cur_pk = page_state["page_key"]
        is_initial_open = (
            not page_state["has_steps"]
            and page_state["min_live_turn"] == 0
            and page_state["max_live_turn"] == 0
            and not page_state["ambiguous"]
        )
        if not is_initial_open:
            barrier = max(page_state["min_live_turn"], page_state["max_live_turn"])
            if barrier == 0 and new_pk and (
                page_state["ambiguous"]
                or (new_pk in page_state["visited_pages"] and cur_pk and cur_pk != new_pk)
            ):
                other_pages = (
                    (page_state["possible_pages"] - {new_pk})
                    if page_state["ambiguous"]
                    else ({cur_pk} if cur_pk and cur_pk != new_pk else set())
                )
                barrier = max(barrier, self._reentry_live_turn_barrier(new_pk, other_pages))
            page_state["min_live_turn"] = barrier
        page_state["page_key"] = new_pk
        page_state["ambiguous"] = False
        page_state["possible_pages"] = set()
        if new_pk:
            page_state["visited_pages"].add(new_pk)
        page_state["has_steps"] = True

    def _same_document(self, ev, path):
        if (ev.get("frame_path") or []) != (path or []):
            return False
        if ev.get("source") == "snapshot" or ev.get("document_version") is None:
            return True
        latest = next(reversed(self.snapshots_by_turn.values()), {})
        if normalize_page_key(latest.get("url", "")) != ev.get("page_key"):
            return True  # navigation barrier handled by page state
        doc = _snapshot_document(latest, ev.get("frame_id"))
        return doc is not None and doc.get("document_version") == ev["document_version"]

    def _reject_known_miss(self, step, item, xp, path, page, scopes, min_turn):
        if step.get("op") not in SINGLE_ELEMENT_OPS | {"extract", "loop"} or (step.get("op") == "extract" and item.get("default")):
            return
        for ev in reversed(self.evidence_registry.values()):
            if ev.get("source") != "live" or ev["turn"] <= min_turn or ev.get("page_key") != page:
                continue
            if not self._same_document(ev, path):
                continue
            if ev["action"] in {"click", "input", "select", "keypress", "scroll", "evaluate"} and ev["program_passed"]:
                return
            if (_norm_ws(ev.get("xpath", "")) != _norm_ws(xp)
                    or ev.get("scope_xpaths", []) != (scopes if xp.startswith(".") else [])):
                continue
            if ev["action"] == "wait" and ev["program_passed"]:
                return
            if ev["action"] != "inspect_xpath":
                continue
            if ev.get("error") or ev.get("partial") or ev.get("count") != 0:
                return
            latest = next(reversed(self.snapshots_by_turn.values()), {})
            doc = _snapshot_document(latest, ev.get("frame_id"))
            if doc is None or (ev.get("dom_sha256") and doc.get("sha256") != ev["dom_sha256"]):
                return
            if any(p in ev.get("verified_fallbacks", []) for p in item.get("fallback_xpaths", [])):
                return
            raise ValueError(f"verified_failed: {ev['ev_id']} 在 {ev.get('frame_id')} 验证 {xp} 命中 0 个元素，"
                             "请切换到正确 frame_id 或等待目标出现后重新验证")

    def _compute_step_verification(
        self,
        step: dict[str, Any],
        *,
        scope_stack: list[str] | None = None,
        inherited_frame=None,
        expected_page_key: str = "",
        min_live_turn: int = 0,
        page_ambiguous: bool = False,
        possible_pages: set[str] | None = None,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """Compute verified & verification_status strictly from program evidence and page context."""
        warnings = _step_static_warnings(step)
        xpaths, js_codes = _required_checks_for_step(step)
        raw_ev_ids = step.get("evidence_ids") or []
        if isinstance(raw_ev_ids, str):
            raw_ev_ids = [raw_ev_ids]
        ev_ids = [str(e).strip() for e in raw_ev_ids if isinstance(e, str) and str(e).strip()]
        step["evidence_ids"] = list(dict.fromkeys(ev_ids))

        if not xpaths and not js_codes:
            step["verified"] = False
            step["verification_status"] = "not_required"
            step.pop("verified_context", None)
            return warnings, []

        if page_ambiguous:
            pages_desc = sorted(possible_pages) if possible_pages else []
            warnings.append(
                f"步骤 {step['step_id']} 位于出口页面状态不一致的条件分支/循环之后（可能页面：{pages_desc}），需留待回放验证或先显式 open 重新确立页面"
            )
            step["verified"] = False
            step["verification_status"] = "pending_replay"
            step.pop("verified_context", None)
            return warnings, []

        step_page_key = normalize_page_key(step["page_url"]) if step.get("page_url") else expected_page_key
        evidences: list[dict[str, Any]] = []
        for eid in step["evidence_ids"]:
            ev = self.evidence_registry.get(eid)
            if not ev:
                warnings.append(f"步骤 {step['step_id']} 引用了不存在的证据 {eid}")
                continue
            if ev.get("partial"):
                warnings.append(
                    f"步骤 {step['step_id']} 引用的证据 {eid} 作用域采样不完整(partial: {ev.get('checked_scope_count')}/{ev.get('scope_count')})，禁止据此双签"
                )
                continue
            if not ev.get("program_passed"):
                warnings.append(f"步骤 {step['step_id']} 引用的证据 {eid} 未通过程序性检测，不能标为 verified")
                continue
            ev_pk = ev.get("page_key", "")
            if step_page_key and ev_pk and ev_pk != step_page_key:
                warnings.append(
                    f"步骤 {step['step_id']} 归属页面为 {step_page_key}，但证据 {eid} 来自页面 {ev_pk}，不能跨页复用"
                )
                continue
            if min_live_turn > 0 and ev.get("source") == "live" and int(ev.get("turn", 0)) <= min_live_turn:
                warnings.append(
                    f"步骤 {step['step_id']} 位于跨页导航/重新打开页面之后，不能复用此前(第 {ev.get('turn')} 轮)的活体证据 {eid}"
                )
                continue
            evidences.append(ev)

        if warnings and any(
            token in w for w in warnings for token in ("缺少最外层 return", "语法无效", "以 /@属性名 结尾")
        ):
            step["verified"] = False
            step["verification_status"] = "pending_replay"
            step.pop("verified_context", None)
            return warnings, []

        used_evidences: list[dict[str, Any]] = []
        all_covered = True
        frame = step.get("frame_path", inherited_frame)
        for idx, (xp, _kind, require_unique, is_rel) in enumerate(xpaths):
            target_path = _check_target(step, idx).get("frame_path", frame)
            matched_ev = None
            mismatch_reason = None
            for ev in evidences:
                if not self._same_document(ev, target_path):
                    continue
                ok_match, reason = _xpath_matches_evidence(
                    xp, ev, require_unique=require_unique, expected_scopes=scope_stack, is_relative=is_rel
                )
                if ok_match:
                    matched_ev = ev
                    break
                if reason:
                    mismatch_reason = reason
            if matched_ev:
                used_evidences.append(matched_ev)
            else:
                all_covered = False
                if mismatch_reason:
                    warnings.append(f"步骤 {step['step_id']}: {mismatch_reason}")

        for idx, code in enumerate(js_codes):
            target_path = _check_target(step, idx, True).get("frame_path", frame)
            matched_ev = next((ev for ev in evidences if self._same_document(ev, target_path)
                               and _js_matches_evidence(code, ev)), None)
            if matched_ev:
                used_evidences.append(matched_ev)
            else:
                all_covered = False

        if all_covered and used_evidences:
            if step.get("op") == "click" and xpaths:
                click_xp, _, click_uniq, click_rel = xpaths[0]
                for ev in evidences:
                    if self._same_document(ev, frame) and ev.get("navigated") and ev not in used_evidences:
                        if _xpath_matches_evidence(
                            click_xp, ev, require_unique=click_uniq, expected_scopes=scope_stack, is_relative=click_rel
                        )[0]:
                            used_evidences.append(ev)
            elif step.get("op") == "script" and js_codes:
                for ev in evidences:
                    if self._same_document(ev, frame) and ev.get("navigated") and ev not in used_evidences and _js_matches_evidence(js_codes[0], ev):
                        used_evidences.append(ev)
            sources = {ev.get("source", "live") for ev in used_evidences}
            primary = used_evidences[0]
            step["verified"] = True
            step["verification_status"] = "snapshot_verified" if "snapshot" in sources else "verified"
            step["verified_context"] = {
                "url": primary.get("url", ""),
                "page_key": primary.get("page_key", ""),
                "dom_sha256": primary.get("dom_sha256", ""),
                "turn": primary.get("turn"),
                "source": primary.get("source", "live"),
            }
            return warnings, used_evidences

        step["verified"] = False
        step["verification_status"] = "pending_replay"
        step.pop("verified_context", None)
        return warnings, []

    def _reverify_tree(self, *, report_ids: set[str] | None = None) -> list[str]:
        """Recompute verification across the whole draft tree with accurate scopes and page context."""
        collected: list[str] = []

        def walk(items: list[dict[str, Any]], scopes: list[str], page_state: dict[str, Any], inherited=None) -> None:
            for step in items:
                sid = step.get("step_id", "?")
                was_verified = bool(step.get("verified"))
                step_warnings, matched_evs = self._compute_step_verification(
                    step,
                    scope_stack=scopes, inherited_frame=inherited,
                    expected_page_key=page_state["page_key"],
                    min_live_turn=page_state["min_live_turn"],
                    page_ambiguous=page_state["ambiguous"],
                    possible_pages=page_state["possible_pages"],
                )
                regressed = was_verified and not bool(step.get("verified"))
                if report_ids is None or sid in report_ids or regressed:
                    collected.extend(step_warnings)

                for ev in matched_evs:
                    if ev.get("source") == "live":
                        page_state["max_live_turn"] = max(page_state["max_live_turn"], int(ev.get("turn", 0)))

                op = step.get("op")
                if op == "open" and step.get("url"):
                    self._advance_page_state_on_open(page_state, step["url"])
                elif op == "refresh":
                    page_state["min_live_turn"] = max(page_state["min_live_turn"], page_state["max_live_turn"])
                    page_state["has_steps"] = True
                elif op in {"click", "script"}:
                    nav_ev = next((ev for ev in matched_evs if ev.get("navigated") and ev.get("post_page_key")), None)
                    if nav_ev:
                        page_state["page_key"] = nav_ev["post_page_key"]
                        page_state["min_live_turn"] = max(page_state["min_live_turn"], int(nav_ev.get("turn", 0)))
                        page_state["ambiguous"] = False
                        page_state["possible_pages"] = set()
                        page_state["visited_pages"].add(nav_ev["post_page_key"])
                    page_state["has_steps"] = True
                elif op == "loop" and isinstance(step.get("steps"), list):
                    child_scopes = list(scopes)
                    loop_kind = step.get("kind", "xpath")
                    if loop_kind == "xpath" and step.get("xpath"):
                        lxp = _norm_ws(step["xpath"])
                        child_scopes = [*scopes, lxp] if lxp.startswith(".") else [lxp]
                    entry_copy = self._clone_page_state(page_state)
                    body_state = self._clone_page_state(page_state)
                    walk(step["steps"], child_scopes, body_state, step.get("frame_path", inherited))
                    if loop_kind == "xpath":
                        # Native EasySpider xpath detail-loops restore the list page after each iteration.
                        page_state["max_live_turn"] = max(page_state["max_live_turn"], body_state["max_live_turn"])
                        page_state["visited_pages"].update(body_state["visited_pages"])
                        page_state["has_steps"] = True
                    else:
                        merged = self._merge_page_states([entry_copy, body_state])
                        page_state.clear()
                        page_state.update(merged)
                elif op == "condition" and isinstance(step.get("branches"), list):
                    branches = [br for br in step["branches"] if isinstance(br, dict)]
                    has_default = any(br.get("type", "default") == "default" for br in branches)
                    exit_states: list[dict[str, Any]] = []
                    if not has_default:
                        exit_states.append(self._clone_page_state(page_state))
                    for br in branches:
                        br_state = self._clone_page_state(page_state)
                        if isinstance(br.get("steps"), list):
                            walk(br["steps"], list(scopes), br_state, step.get("frame_path", inherited))
                        exit_states.append(br_state)
                    merged = self._merge_page_states(exit_states)
                    page_state.clear()
                    page_state.update(merged)
                else:
                    if page_state["page_key"]:
                        page_state["visited_pages"].add(page_state["page_key"])
                    page_state["has_steps"] = True

        initial_state = self._make_page_state(self.start_url)
        walk(self.draft_steps, [], initial_state)
        return collected

    def _prepare_step_node(
        self,
        raw_step: dict[str, Any],
        extra_meta: dict[str, Any] | None = None,
        *,
        preserve_id: bool = False,
        existing_ids: set[str] | None = None,
        touched_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(raw_step, dict):
            raise ValueError("草稿步骤必须是对象")
        op = raw_step.get("op")
        if op not in VALID_WORKFLOW_OPS:
            raise ValueError(f"草稿步骤 op 无效：{op!r}")
        node = copy.deepcopy(raw_step)
        # Never trust model-supplied verified flags or forged context.
        node.pop("verified", None)
        node.pop("verification_status", None)
        node.pop("verified_context", None)

        extra_meta = extra_meta or {}
        for key in ("evidence_ids", "page_url", "preconditions", "reads", "writes", "note"):
            if key in extra_meta and extra_meta[key] is not None:
                node[key] = copy.deepcopy(extra_meta[key])

        candidate_id = node.get("step_id")
        if preserve_id and isinstance(candidate_id, str) and candidate_id.strip():
            sid = candidate_id.strip()
            if existing_ids is not None and sid in existing_ids:
                sid = self._next_step_id()
            else:
                match = re.fullmatch(r"s(\d+)", sid)
                if match:
                    self._step_counter = max(self._step_counter, int(match.group(1)))
            node["step_id"] = sid
        else:
            node["step_id"] = self._next_step_id()
        if existing_ids is not None:
            existing_ids.add(node["step_id"])
        if touched_ids is not None:
            touched_ids.add(node["step_id"])

        if op == "loop":
            children = node.get("steps", [])
            if not isinstance(children, list):
                raise ValueError("loop.steps 必须是数组")
            node["steps"] = [
                self._prepare_step_node(
                    child, preserve_id=preserve_id, existing_ids=existing_ids, touched_ids=touched_ids
                )
                for child in children
            ]
        elif op == "condition":
            branches = node.get("branches")
            if not isinstance(branches, list) or not branches:
                raise ValueError("condition 需要非空 branches 数组")
            new_branches = []
            for br in branches:
                if not isinstance(br, dict):
                    raise ValueError("condition 分支必须是对象")
                bcopy = copy.deepcopy(br)
                bcopy["steps"] = [
                    self._prepare_step_node(
                        child, preserve_id=preserve_id, existing_ids=existing_ids, touched_ids=touched_ids
                    )
                    for child in bcopy.get("steps", [])
                ]
                new_branches.append(bcopy)
            node["branches"] = new_branches

        return node

    def _find_node(self, step_id: str, steps: list[dict[str, Any]] | None = None) -> tuple[list[dict[str, Any]], int, dict[str, Any]] | None:
        target_list = self.draft_steps if steps is None else steps
        for idx, node in enumerate(target_list):
            if node.get("step_id") == step_id:
                return target_list, idx, node
            if node.get("op") == "loop" and isinstance(node.get("steps"), list):
                found = self._find_node(step_id, node["steps"])
                if found:
                    return found
            elif node.get("op") == "condition" and isinstance(node.get("branches"), list):
                for br in node["branches"]:
                    if isinstance(br, dict) and isinstance(br.get("steps"), list):
                        found = self._find_node(step_id, br["steps"])
                        if found:
                            return found
        return None

    def _resolve_container(self, parent_id: str | None, branch_index: int | None = None) -> list[dict[str, Any]]:
        if not parent_id:
            return self.draft_steps
        found = self._find_node(parent_id)
        if not found:
            raise ValueError(f"找不到 parent_id={parent_id!r}")
        _, _, parent = found
        if parent.get("op") == "loop":
            return parent.setdefault("steps", [])
        if parent.get("op") == "condition":
            branches = parent.get("branches") or []
            idx = 0 if branch_index is None else int(branch_index)
            if not 0 <= idx < len(branches):
                raise ValueError(f"condition {parent_id} 的 branch_index={idx} 越界")
            return branches[idx].setdefault("steps", [])
        raise ValueError(f"节点 {parent_id} ({parent.get('op')}) 不支持嵌套子步骤")

    def apply_draft_patch(self, raw_patch: Any) -> tuple[int, list[str]]:
        """Apply optional structured draft revisions; bad ops warn without blocking browser action."""
        if raw_patch is None:
            return 0, []
        ops = [raw_patch] if isinstance(raw_patch, dict) else (raw_patch if isinstance(raw_patch, list) else None)
        if ops is None:
            return 0, ["draft_patch 必须是对象或对象数组，已忽略"]

        applied = 0
        warnings: list[str] = []
        touched_ids: set[str] = set()
        report_all = False
        aliases = {"add": "insert", "append": "insert", "edit": "update", "delete": "remove"}

        for index, item in enumerate(ops):
            if not isinstance(item, dict):
                warnings.append(f"draft_patch[{index}] 必须是对象，已跳过")
                continue
            pop = aliases.get(item.get("op"), item.get("op"))
            try:
                if pop == "insert":
                    step_data = item.get("step")
                    if not isinstance(step_data, dict):
                        raise ValueError("insert 缺少 step 对象")
                    before_id = item.get("before")
                    after_id = item.get("after")
                    if before_id and after_id:
                        raise ValueError("insert 不能同时指定 before 和 after")
                    if before_id:
                        loc = self._find_node(str(before_id))
                        if not loc:
                            raise ValueError(f"insert 找不到 before={before_id!r}")
                        container, pos, _ = loc
                    elif after_id:
                        loc = self._find_node(str(after_id))
                        if not loc:
                            raise ValueError(f"insert 找不到 after={after_id!r}")
                        container, pos, _ = loc
                        pos += 1
                    else:
                        container = self._resolve_container(item.get("parent_id"), item.get("branch_index"))
                        pos = len(container)
                    node = self._prepare_step_node(step_data, item, touched_ids=touched_ids)
                    container.insert(pos, node)
                    applied += 1

                elif pop == "update":
                    sid = item.get("step_id")
                    if not isinstance(sid, str) or not sid.strip():
                        raise ValueError("update 缺少 step_id")
                    loc = self._find_node(sid.strip())
                    if not loc:
                        raise ValueError(f"update 找不到 step_id={sid!r}")
                    _, _, node = loc
                    patch_fields = item.get("patch") if isinstance(item.get("patch"), dict) else {
                        k: v for k, v in item.items()
                        if k not in {"op", "step_id", "patch", "verified", "verification_status", "verified_context"}
                    }
                    if not patch_fields and "evidence_ids" not in item:
                        raise ValueError(f"update {sid} 没有提供可更新字段")

                    explicit_new_ev = (
                        item.get("evidence_ids") is not None
                        or patch_fields.get("evidence_ids") is not None
                    )
                    expr_changed = False
                    prev_kind = node.get("kind")
                    for key, val in patch_fields.items():
                        if key in {"step_id", "verified", "verification_status", "verified_context"}:
                            continue
                        if key == "op" and val not in VALID_WORKFLOW_OPS:
                            raise ValueError(f"无效的 op: {val!r}")
                        if key in EXPR_FIELDS and node.get(key) != val:
                            expr_changed = True
                        if key == "kind" and node.get("kind") != val:
                            expr_changed = True
                        if val is None:
                            node.pop(key, None)
                        elif key == "steps" and isinstance(val, list):
                            node["steps"] = [
                                self._prepare_step_node(child, preserve_id=True, touched_ids=touched_ids)
                                for child in val
                            ]
                        elif key == "branches" and isinstance(val, list):
                            new_branches = []
                            for br in val:
                                if not isinstance(br, dict):
                                    raise ValueError("condition 分支必须是对象")
                                bcopy = copy.deepcopy(br)
                                bcopy["steps"] = [
                                    self._prepare_step_node(child, preserve_id=True, touched_ids=touched_ids)
                                    for child in bcopy.get("steps", [])
                                ]
                                new_branches.append(bcopy)
                            node["branches"] = new_branches
                        else:
                            node[key] = copy.deepcopy(val)
                    cleanup_mutually_exclusive_step_fields(node, patch_fields, prev_kind=prev_kind)
                    # Clear stale evidence automatically whenever an expression changes without new evidence_ids.
                    if expr_changed and not explicit_new_ev:
                        node["evidence_ids"] = []
                        node.pop("verified_context", None)
                    for meta_key in ("evidence_ids", "page_url", "preconditions", "reads", "writes", "note"):
                        if meta_key in item and item[meta_key] is not None:
                            node[meta_key] = copy.deepcopy(item[meta_key])
                    touched_ids.add(node["step_id"])
                    applied += 1

                elif pop == "wrap":
                    targets = item.get("target_ids")
                    wrapper_spec = item.get("wrapper")
                    if not isinstance(targets, list) or not targets:
                        raise ValueError("wrap 需要非空 target_ids 数组")
                    if not isinstance(wrapper_spec, dict) or wrapper_spec.get("op") not in {"loop", "condition"}:
                        raise ValueError("wrap.wrapper 必须是 op=loop 或 op=condition 的对象")
                    locs = []
                    for tid in targets:
                        loc = self._find_node(str(tid))
                        if not loc:
                            raise ValueError(f"wrap 找不到目标节点 {tid!r}")
                        locs.append(loc)
                    first_container = locs[0][0]
                    if any(loc[0] is not first_container for loc in locs):
                        raise ValueError("wrap 的 target_ids 必须位于同一父列表中")
                    indices = [loc[1] for loc in locs]
                    if indices != list(range(min(indices), min(indices) + len(indices))):
                        raise ValueError("wrap 的 target_ids 必须是同一父列表中的连续兄弟节点")
                    start = min(indices)
                    wrapped_nodes = first_container[start : start + len(indices)]
                    wcopy = copy.deepcopy(wrapper_spec)
                    if wcopy["op"] == "loop":
                        wcopy["steps"] = []
                        wrapper_node = self._prepare_step_node(wcopy, item, touched_ids=touched_ids)
                        wrapper_node["steps"] = wrapped_nodes
                    else:
                        bidx = int(item.get("branch_index", 0))
                        branches = wcopy.get("branches")
                        if not isinstance(branches, list) or not 0 <= bidx < len(branches):
                            raise ValueError("wrap(condition) 的 branches 或 branch_index 无效")
                        wrapper_node = self._prepare_step_node(wcopy, item, touched_ids=touched_ids)
                        wrapper_node["branches"][bidx]["steps"] = wrapped_nodes
                    first_container[start : start + len(indices)] = [wrapper_node]
                    for wn in wrapped_nodes:
                        if wn.get("step_id"):
                            touched_ids.add(wn["step_id"])
                    applied += 1

                elif pop == "remove":
                    sid = item.get("step_id")
                    if not isinstance(sid, str) or not sid.strip():
                        raise ValueError("remove 缺少 step_id")
                    loc = self._find_node(sid.strip())
                    if not loc:
                        raise ValueError(f"remove 找不到 step_id={sid!r}")
                    container, pos, _ = loc
                    container.pop(pos)
                    applied += 1

                elif pop == "replace_all":
                    new_steps = item.get("steps")
                    if not isinstance(new_steps, list):
                        raise ValueError("replace_all 需要 steps 数组")
                    seen: set[str] = set()
                    self.draft_steps = [
                        self._prepare_step_node(raw_step, preserve_id=True, existing_ids=seen, touched_ids=touched_ids)
                        for raw_step in new_steps
                    ]
                    report_all = True
                    applied += 1
                else:
                    warnings.append(
                        f"draft_patch[{index}] 未知操作 {pop!r}；支持 insert、update、wrap、remove、replace_all"
                    )
            except Exception as exc:
                warnings.append(f"draft_patch[{index}] 已跳过：{exc}")

        if applied > 0:
            reverify_warnings = self._reverify_tree(report_ids=None if report_all else touched_ids)
            warnings.extend(reverify_warnings)
        return applied, warnings

    def apply_pre_action_updates(self, raw_decision: Any) -> dict[str, Any]:
        """Apply optional working_summary and draft_patch against already-observed evidence."""
        warnings: list[str] = []
        applied = 0
        if isinstance(raw_decision, dict):
            if "working_summary" in raw_decision and raw_decision["working_summary"] is not None:
                ws = raw_decision["working_summary"]
                if isinstance(ws, str):
                    self.working_summary = ws.strip()[:MAX_WORKING_SUMMARY_CHARS]
                else:
                    warnings.append("working_summary 应为字符串，已忽略")

            if "draft_patch" in raw_decision and raw_decision["draft_patch"] is not None:
                applied, pwarn = self.apply_draft_patch(raw_decision["draft_patch"])
                warnings.extend(pwarn)

        self.last_draft_warnings = warnings
        return {"draft_applied": applied, "draft_warnings": warnings}

    def finalize_keep_recent(
        self,
        raw_decision: Any,
        *,
        had_error: bool = False,
        extra_warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        """Clamp optional keep_recent to [1, keep_recent_max] and bounce on errors."""
        warnings = list(self.last_draft_warnings)
        if extra_warnings:
            warnings.extend(extra_warnings)
        requested_k: int | None = None

        if isinstance(raw_decision, dict) and "keep_recent" in raw_decision and raw_decision["keep_recent"] is not None:
            val = raw_decision["keep_recent"]
            if isinstance(val, int) and not isinstance(val, bool):
                requested_k = val
            elif isinstance(val, str) and val.strip().lstrip("-").isdigit():
                requested_k = int(val.strip())
            else:
                warnings.append(f"keep_recent={val!r} 不是整数，已沿用默认值")

        self.last_keep_recent_requested = requested_k
        if requested_k is not None:
            eff = max(MIN_KEEP_RECENT, min(self.keep_recent_max, requested_k))
        else:
            eff = min(DEFAULT_KEEP_RECENT, self.keep_recent_max)

        # Error self-protection bounce: retain enough recent turns to debug cleanly.
        if had_error or warnings:
            eff = max(eff, min(ERROR_MIN_KEEP_RECENT, self.keep_recent_max))

        self.effective_k = eff
        self.last_draft_warnings = warnings
        return {
            "draft_warnings": warnings,
            "keep_recent_requested": requested_k,
            "effective_k": eff,
        }

    def apply_memory_controls(self, raw_decision: Any, *, had_error: bool = False) -> dict[str, Any]:
        """Convenience combined call for tests: pre-action draft/summary + keep_recent update."""
        pre = self.apply_pre_action_updates(raw_decision)
        post = self.finalize_keep_recent(raw_decision, had_error=had_error)
        return {**pre, **post}

    # ---- Context Assembly ----

    def _bounded_action_log(self) -> list[dict[str, Any]]:
        """Return unbounded-count compact log, falling back to tighter summaries only above safety cap."""
        log = copy.deepcopy(self.action_log)
        if len(json.dumps(log, ensure_ascii=False)) <= MAX_ACTION_LOG_TOTAL_CHARS:
            return log
        for i in range(len(log) - 1):
            entry = log[i]
            log[i] = {
                "turn": entry["turn"],
                "ev_id": entry["ev_id"],
                "action": entry["action"],
                "program_passed": entry["program_passed"],
                "summary": _truncate_text(entry.get("summary", ""), 80),
            }
            if len(json.dumps(log, ensure_ascii=False)) <= MAX_ACTION_LOG_TOTAL_CHARS:
                break
        return log

    def build_short_term_history(self) -> list[dict[str, Any]]:
        """Return last `effective_k` full turns with single-entry and total-char guards."""
        window = self.full_history[-self.effective_k :] if self.effective_k > 0 else []
        bounded = []
        for item in window:
            copied = copy.deepcopy(item)
            if "result" in copied:
                copied["result"] = _bound_result_for_short_term(copied.get("decision"), copied["result"])
            bounded.append(copied)

        if len(json.dumps(bounded, ensure_ascii=False, default=str)) <= MAX_SHORT_TERM_CHARS:
            return bounded

        for idx in range(len(bounded) - 1):
            bounded[idx] = _downgrade_history_entry(bounded[idx])
            if len(json.dumps(bounded, ensure_ascii=False, default=str)) <= MAX_SHORT_TERM_CHARS:
                break
        return bounded

    def build_context_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "working_summary": self.working_summary,
            "workflow_draft": copy.deepcopy(self.draft_steps),
            "action_log": self._bounded_action_log(),
            "history": self.build_short_term_history(),
            "memory_policy": {
                "effective_k": self.effective_k,
                "keep_recent_range": [MIN_KEEP_RECENT, self.keep_recent_max],
            },
        }
        if self.last_draft_warnings:
            fields["draft_warnings"] = list(self.last_draft_warnings)
        return fields

    # ---- Compilation & Metrics ----

    def _strip_meta(self, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
        clean = []
        for step in steps:
            node = {k: copy.deepcopy(v) for k, v in step.items() if k not in DRAFT_META_KEYS}
            if node.get("op") == "loop" and isinstance(node.get("steps"), list):
                node["steps"] = self._strip_meta(node["steps"])
            elif node.get("op") == "condition" and isinstance(node.get("branches"), list):
                for br in node["branches"]:
                    if isinstance(br, dict) and isinstance(br.get("steps"), list):
                        br["steps"] = self._strip_meta(br["steps"])
            clean.append(node)
        return clean

    def _collect_metrics(self, steps: list[dict[str, Any]]) -> dict[str, Any]:
        metrics: dict[str, Any] = {
            "total_steps": 0,
            "not_required_steps": 0,
            "verifiable_steps": 0,
            "verified_steps": 0,
            "snapshot_verified_steps": 0,
            "pending_replay_steps": 0,
            "unverified_step_ids": [],
        }

        def walk(items: list[dict[str, Any]]) -> None:
            for step in items:
                metrics["total_steps"] += 1
                status = step.get("verification_status", "pending_replay")
                if status == "not_required":
                    metrics["not_required_steps"] += 1
                else:
                    metrics["verifiable_steps"] += 1
                    if status == "verified":
                        metrics["verified_steps"] += 1
                    elif status == "snapshot_verified":
                        metrics["snapshot_verified_steps"] += 1
                    else:
                        metrics["pending_replay_steps"] += 1
                        metrics["unverified_step_ids"].append(step.get("step_id", "?"))
                if step.get("op") == "loop" and isinstance(step.get("steps"), list):
                    walk(step["steps"])
                elif step.get("op") == "condition" and isinstance(step.get("branches"), list):
                    for br in step["branches"]:
                        if isinstance(br, dict) and isinstance(br.get("steps"), list):
                            walk(br["steps"])

        walk(steps)
        metrics["all_verified"] = metrics["pending_replay_steps"] == 0
        return metrics

    def draft_verification_metrics(self) -> dict[str, Any]:
        return self._collect_metrics(self.draft_steps)

    def build_workflow_from_draft(self, plan: dict[str, Any], *, fallback_limit=2) -> tuple[dict[str, Any], dict[str, Any]]:
        if not self.draft_steps:
            raise ValueError("workflow_draft 为空，无法使用 use_draft=true 完成编译")
        self._reverify_tree(report_ids=set())
        metrics = self.draft_verification_metrics()
        if self.strict_verified and not metrics["all_verified"]:
            raise ValueError(
                f"严格验证模式要求所有定位/JS步骤已双签通过，未验证步骤：{metrics['unverified_step_ids']}"
            )
        spec = {
            "task_name": plan.get("task_name", "通用 AI 流程"),
            "start_url": plan.get("start_url", ""),
            "inputs": copy.deepcopy(plan.get("inputs", {})),
            "output_format": plan.get("output_format", "csv"),
            "steps": self._strip_meta(self.draft_steps),
        }
        self.evaluate_external_workflow(spec, fallback_limit=fallback_limit)
        return spec, metrics

    @staticmethod
    def _approved_paths(evidence, primary, unique, scopes):
        for ev in reversed(evidence):
            if (ev.get("action") != "inspect_xpath" or ev.get("xpath") != primary
                    or "verified_fallbacks" not in ev):
                continue
            if _xpath_matches_evidence(primary, ev, require_unique=unique,
                                       expected_scopes=scopes, is_relative=primary.startswith("."))[0]:
                return ev["verified_fallbacks"]
        return []

    def filter_action_paths(self, action, url):
        """An exploration action may use only alternatives verified for this target on this page."""
        page = normalize_page_key(url)
        evidence = [ev for ev in self.evidence_registry.values()
                    if ev.get("page_key") == page and ev.get("source") == "live"
                    and ev.get("frame_id", "MAIN") == (action.get("frame_id") or "MAIN")
                    and self._same_document(ev, ev.get("frame_path"))]
        if not isinstance(action["fallback_xpaths"], list) or not action.get("xpath"):
            raise ValueError("备用 XPath 必须提供主路径和有序列表")
        allowed = self._approved_paths(evidence, action["xpath"], action["action"] != "wait", [])
        paths = [p for p in action["fallback_xpaths"] if p in allowed]
        if paths:
            action["fallback_xpaths"] = paths
        else:
            action.pop("fallback_xpaths")

    def evaluate_external_workflow(self, spec: dict[str, Any], *, fallback_limit=None) -> dict[str, Any]:
        """Compute grounding metrics for a direct finish.workflow using the same strict rules."""
        passed_evidences = [ev for ev in self.evidence_registry.values() if ev.get("program_passed")]
        metrics: dict[str, Any] = {
            "total_steps": 0,
            "not_required_steps": 0,
            "verifiable_steps": 0,
            "verified_steps": 0,
            "snapshot_verified_steps": 0,
            "pending_replay_steps": 0,
            "unverified_step_ids": [],
            "source": "finish_workflow",
        }
        counter = [0]

        def eligible_evidences(page_key: str, min_live_turn: int) -> list[dict[str, Any]]:
            out = []
            for ev in passed_evidences:
                if page_key and ev.get("page_key") and ev["page_key"] != page_key:
                    continue
                if min_live_turn > 0 and ev.get("source") == "live" and int(ev.get("turn", 0)) <= min_live_turn:
                    continue
                out.append(ev)
            return out

        def walk(items: list[dict[str, Any]], scopes: list[str], page_state: dict[str, Any], inherited=None) -> None:
            for step in items or []:
                if not isinstance(step, dict):
                    continue
                counter[0] += 1
                sid = step.get("step_id") or f"w{counter[0]}"
                metrics["total_steps"] += 1
                xpaths, js_codes = _required_checks_for_step(step)
                step_pk = normalize_page_key(step["page_url"]) if step.get("page_url") else page_state["page_key"]
                cand = [] if page_state["ambiguous"] else eligible_evidences(step_pk, page_state["min_live_turn"])
                frame = step.get("frame_path", inherited)
                if fallback_limit is not None:
                    def approved(primary, unique, paths, target):
                        path = target.get("frame_path", frame)
                        return self._approved_paths([ev for ev in cand if self._same_document(ev, path)],
                                                    primary, unique, scopes)
                    filter_step(step, approved, fallback_limit, pass_target=True)
                matched_evs: list[dict[str, Any]] = []

                if not xpaths and not js_codes:
                    metrics["not_required_steps"] += 1
                elif page_state["ambiguous"]:
                    metrics["verifiable_steps"] += 1
                    metrics["pending_replay_steps"] += 1
                    metrics["unverified_step_ids"].append(sid)
                else:
                    metrics["verifiable_steps"] += 1
                    covered = True
                    for idx, (xp, _kind, require_unique, is_rel) in enumerate(xpaths):
                        target = _check_target(step, idx)
                        path = target.get("frame_path", frame)
                        self._reject_known_miss(step, target, xp, path, step_pk, scopes, page_state["min_live_turn"])
                        hit = next(
                            (
                                ev for ev in cand
                                if self._same_document(ev, path) and _xpath_matches_evidence(
                                    xp, ev, require_unique=require_unique, expected_scopes=scopes, is_relative=is_rel
                                )[0]
                            ),
                            None,
                        )
                        if hit:
                            matched_evs.append(hit)
                        else:
                            covered = False
                    for idx, code in enumerate(js_codes):
                        path = _check_target(step, idx, True).get("frame_path", frame)
                        hit = next((ev for ev in cand if self._same_document(ev, path)
                                    and _js_matches_evidence(code, ev)), None)
                        if hit:
                            matched_evs.append(hit)
                        else:
                            covered = False
                    if covered and matched_evs:
                        sources = {ev.get("source", "live") for ev in matched_evs}
                        if "snapshot" in sources:
                            metrics["snapshot_verified_steps"] += 1
                        else:
                            metrics["verified_steps"] += 1
                    else:
                        metrics["pending_replay_steps"] += 1
                        metrics["unverified_step_ids"].append(sid)

                for ev in matched_evs:
                    if ev.get("source") == "live":
                        page_state["max_live_turn"] = max(page_state["max_live_turn"], int(ev.get("turn", 0)))

                op = step.get("op")
                if op == "open" and step.get("url"):
                    self._advance_page_state_on_open(page_state, step["url"])
                elif op == "refresh":
                    page_state["min_live_turn"] = max(page_state["min_live_turn"], page_state["max_live_turn"])
                    page_state["has_steps"] = True
                elif op in {"click", "script"}:
                    nav_ev = next((ev for ev in matched_evs if ev.get("navigated") and ev.get("post_page_key")), None)
                    if nav_ev is None and op == "click" and xpaths:
                        click_xp, _, click_uniq, click_rel = xpaths[0]
                        nav_ev = next(
                            (
                                ev for ev in cand
                                if self._same_document(ev, frame) and ev.get("navigated") and ev.get("post_page_key")
                                and _xpath_matches_evidence(
                                    click_xp, ev, require_unique=click_uniq, expected_scopes=scopes, is_relative=click_rel
                                )[0]
                            ),
                            None,
                        )
                    elif nav_ev is None and op == "script" and js_codes:
                        nav_ev = next(
                            (
                                ev for ev in cand
                                if self._same_document(ev, frame) and ev.get("navigated") and ev.get("post_page_key")
                                and _js_matches_evidence(js_codes[0], ev)
                            ),
                            None,
                        )
                    if nav_ev:
                        page_state["page_key"] = nav_ev["post_page_key"]
                        page_state["min_live_turn"] = max(page_state["min_live_turn"], int(nav_ev.get("turn", 0)))
                        page_state["ambiguous"] = False
                        page_state["possible_pages"] = set()
                        page_state["visited_pages"].add(nav_ev["post_page_key"])
                    page_state["has_steps"] = True
                elif op == "loop" and isinstance(step.get("steps"), list):
                    child_scopes = list(scopes)
                    loop_kind = step.get("kind", "xpath")
                    if loop_kind == "xpath" and step.get("xpath"):
                        lxp = _norm_ws(step["xpath"])
                        child_scopes = [*scopes, lxp] if lxp.startswith(".") else [lxp]
                    entry_copy = self._clone_page_state(page_state)
                    body_state = self._clone_page_state(page_state)
                    walk(step["steps"], child_scopes, body_state, step.get("frame_path", inherited))
                    if loop_kind == "xpath":
                        page_state["max_live_turn"] = max(page_state["max_live_turn"], body_state["max_live_turn"])
                        page_state["visited_pages"].update(body_state["visited_pages"])
                        page_state["has_steps"] = True
                    else:
                        merged = self._merge_page_states([entry_copy, body_state])
                        page_state.clear()
                        page_state.update(merged)
                elif op == "condition" and isinstance(step.get("branches"), list):
                    branches = [br for br in step["branches"] if isinstance(br, dict)]
                    has_default = any(br.get("type", "default") == "default" for br in branches)
                    exit_states: list[dict[str, Any]] = []
                    if not has_default:
                        exit_states.append(self._clone_page_state(page_state))
                    for br in branches:
                        br_state = self._clone_page_state(page_state)
                        if isinstance(br.get("steps"), list):
                            walk(br["steps"], list(scopes), br_state, step.get("frame_path", inherited))
                        exit_states.append(br_state)
                    merged = self._merge_page_states(exit_states)
                    page_state.clear()
                    page_state.update(merged)
                else:
                    if page_state["page_key"]:
                        page_state["visited_pages"].add(page_state["page_key"])
                    page_state["has_steps"] = True

        initial_url = spec.get("start_url") or self.start_url
        walk(spec.get("steps") or [], [], self._make_page_state(initial_url))
        metrics["all_verified"] = metrics["pending_replay_steps"] == 0
        return metrics

    def trace_metrics(self) -> dict[str, Any]:
        vm = self.draft_verification_metrics()
        return {
            "keep_recent_requested": self.last_keep_recent_requested,
            "effective_k": self.effective_k,
            "action_log_count": len(self.action_log),
            "draft_steps": vm["total_steps"],
            "verified_steps": vm["verified_steps"],
            "snapshot_verified_steps": vm["snapshot_verified_steps"],
            "unverified_steps": vm["pending_replay_steps"],
        }
