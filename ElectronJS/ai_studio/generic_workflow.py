"""Compile a structured, general-purpose workflow into an EasySpider graph.

The original prototype compiles one narrow shape: navigation actions followed
by extraction and optional pagination.  This module is deliberately independent
of that compiler.  It accepts a small declarative workflow IR and preserves the
order and nesting of operations, including script variables, XPath loops,
conditions, scrolling, filling, and extraction.

The compiler never executes model supplied code.  Scripts are stored as native
EasySpider custom-operation nodes and are executed only when the generated task
is later run by the user's chosen executor.
"""

from __future__ import annotations

import base64
import copy
import json
from datetime import datetime, timezone
from urllib.parse import urlsplit

from lxml import etree


SUPPORTED_OUTPUT = {"csv", "txt", "xlsx", "json"}
SCRIPT_MODES = {"js": 0, "element_js": 2}
SELECT_BY_MODE = {"index": 1, "value": 2, "text": 3}
MIN_INPUT_LOOP_ITERATIONS = 1000
# Only declarative native settings may cross the import boundary.
NATIVE_OPTIONS = frozenset({
    'history','tabIndex','useLoop','iframe','waitType','waitElement','waitElementTime',
    'waitElementIframeIndex','scrollType','scrollCount','scrollWaitTime','alertHandleType',
    'historyWait','waitTime',
})
FIELD_CONTENT = frozenset({0,1,2,3,4,5,6,7,8,9,10,11,14,15})
LOOP_KIND_SPECIFIC_KEYS = {
    "single": {"xpath", "exit_element"},
    "xpath": {"xpath"},
    "fixed_elements": {"paths"},
    "text": {"values", "text_list"},
    "url": {"values", "text_list"},
    "js": {"code", "max_iterations"},
    "count": {"count"},
}
ALL_LOOP_KIND_KEYS = set().union(*LOOP_KIND_SPECIFIC_KEYS.values())


def cleanup_mutually_exclusive_step_fields(node, updated_fields, *, prev_kind=None):
    """Remove stale mutually exclusive keys after an in-place step update."""
    if not isinstance(node, dict) or not isinstance(updated_fields, dict):
        return
    op = node.get("op")
    if op == "wait":
        has_new_xpath = isinstance(updated_fields.get("xpath"), str) and bool(updated_fields["xpath"].strip())
        has_new_code = isinstance(updated_fields.get("code"), str) and bool(updated_fields["code"].strip())
        if has_new_xpath and not has_new_code:
            node.pop("code", None)
        elif has_new_code and not has_new_xpath:
            node.pop("xpath", None)
    elif op == "input":
        has_new_value = "value" in updated_fields and updated_fields.get("value") is not None
        has_new_vjs = isinstance(updated_fields.get("value_js"), str) and bool(updated_fields["value_js"].strip())
        if has_new_value and not has_new_vjs:
            node.pop("value_js", None)
        elif has_new_vjs and not has_new_value:
            node.pop("value", None)
    elif op == "select":
        has_new_by = isinstance(updated_fields.get("by"), str) and bool(updated_fields["by"].strip())
        has_new_mode = "option_mode" in updated_fields and updated_fields.get("option_mode") is not None
        if has_new_by and not has_new_mode:
            node.pop("option_mode", None)
        elif has_new_mode and not has_new_by:
            node.pop("by", None)
    elif op == "loop":
        new_kind = node.get("kind", "xpath")
        if ("kind" in updated_fields or (prev_kind is not None and new_kind != prev_kind)) and new_kind in LOOP_KIND_SPECIFIC_KEYS:
            allowed = LOOP_KIND_SPECIFIC_KEYS[new_kind]
            for key in ALL_LOOP_KIND_KEYS - allowed:
                if key not in updated_fields or updated_fields.get(key) is None:
                    node.pop(key, None)


def _resolve_select_option_mode(step):
    """Map select step 'by' ('index'|'value'|'text') or explicit 'option_mode' (0..3) to native optionMode."""
    raw_mode = step.get("option_mode")
    raw_by = step.get("by")
    resolved_by = None
    if raw_by is not None and str(raw_by).strip() != "":
        by_key = str(raw_by).strip().lower()
        if by_key not in SELECT_BY_MODE:
            raise ValueError("select 的 by 仅支持 text、value 或 index")
        resolved_by = SELECT_BY_MODE[by_key]
    if raw_mode is not None:
        if isinstance(raw_mode, bool) or isinstance(raw_mode, float):
            raise ValueError("select 的 option_mode 必须为 0 到 3 的整数")
        try:
            mode = int(raw_mode)
        except (TypeError, ValueError) as exc:
            raise ValueError("select 的 option_mode 必须为 0 到 3 的整数") from exc
        if mode not in {0, 1, 2, 3}:
            raise ValueError("select 的 option_mode 必须为 0 到 3 的整数")
        if resolved_by is not None and resolved_by != mode:
            raise ValueError(f"select 的 by={raw_by!r} 与 option_mode={mode} 冲突")
        return mode
    return resolved_by if resolved_by is not None else 3


def ensure_step_ids(spec):
    """Return a deep-copied workflow spec where every step has a unique stable step_id."""
    copied = copy.deepcopy(spec)
    used: set[str] = set()

    def collect_existing(steps):
        if not isinstance(steps, list):
            return
        for step in steps:
            if not isinstance(step, dict):
                continue
            sid = step.get("step_id")
            if isinstance(sid, str) and sid.strip() and sid.strip() not in used:
                used.add(sid.strip())
            collect_existing(step.get("steps", []))
            for br in step.get("branches", []) or []:
                if isinstance(br, dict):
                    collect_existing(br.get("steps", []))

    def assign(steps, prefix=""):
        if not isinstance(steps, list):
            return
        for idx, step in enumerate(steps, 1):
            if not isinstance(step, dict):
                continue
            raw_sid = step.get("step_id")
            if isinstance(raw_sid, str) and raw_sid.strip():
                sid = raw_sid.strip()
            else:
                base = f"{prefix}.{idx}" if prefix else f"s{idx}"
                sid = base
                bump = 2
                while sid in used:
                    sid = f"{base}_{bump}"
                    bump += 1
                used.add(sid)
                step["step_id"] = sid
            if isinstance(step.get("steps"), list):
                assign(step["steps"], sid)
            for bidx, br in enumerate(step.get("branches", []) or []):
                if isinstance(br, dict) and isinstance(br.get("steps"), list):
                    assign(br["steps"], f"{sid}.b{bidx}")

    collect_existing(copied.get("steps", []))
    assign(copied.get("steps", []))
    return copied


def _tag_title(step_id, title):
    prefix = f"[{step_id}] "
    if not step_id or title.startswith(prefix):
        return title
    return prefix + title


def _bridge_code(action):
    """A fixed, compiler-owned host bridge, never model-generated Python."""
    payload = base64.b64encode(json.dumps(action, ensure_ascii=False).encode()).decode()
    bridge = str(__import__('pathlib').Path(__file__).resolve().with_name('native_actions.py'))
    return ("output=__import__('runpy').run_path(" + repr(bridge) + ")[" + repr('execute') + "]"
            "(self," + repr(payload) + ")")


def _add_bridge(graph, action, parent, title, *, step_id=None):
    payload_action = dict(action)
    if step_id and "step_id" not in payload_action:
        payload_action["step_id"] = step_id
    p = _custom_params(_bridge_code(payload_action), title=title, code_mode=5)
    p['v2Action'] = payload_action
    return _node(graph, 5, title, p, parent, step_id=step_id)


def _base(xpath="", wait=0):
    return {
        "history": 1, "tabIndex": 0, "useLoop": False, "xpath": xpath,
        "iframe": False, "wait": wait, "waitType": 0,
        "beforeJS": "", "beforeJSWaitTime": 0,
        "afterJS": "", "afterJSWaitTime": 0,
        "waitElement": "", "waitElementTime": 10,
        "waitElementIframeIndex": 0,
    }


def _node(graph, option, title, parameters, parent=0, *, node_type=None, step_id=None):
    index = len(graph)
    ancestor = parent
    in_loop = False
    while ancestor:
        if graph[ancestor]["option"] == 8:
            in_loop = True
            break
        ancestor = graph[ancestor]["parentId"]
    node = {
        "id": index, "index": index, "parentId": parent,
        "type": ({8: 1, 9: 2, 10: 3}.get(option, 0)
                  if node_type is None else node_type),
        "option": option, "title": title, "sequence": [],
        "isInLoop": in_loop,
        "position": len(graph[parent]["sequence"]),
        "parameters": parameters,
    }
    if step_id:
        node["v2StepId"] = step_id
    graph.append(node)
    graph[parent]["sequence"].append(index)
    return index


def _text(value, field="value", limit=10000):
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    if len(value) > limit:
        raise ValueError(f"{field} 过长")
    return value


def _validate_url(value):
    value = _text(value, "url", 2000).strip()
    if value == "about:blank":
        return value
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("起始网址必须是 HTTP(S) URL 或 about:blank")
    return value


def _xpath(value, field="xpath"):
    value = _text(value, field, 12000).strip()
    if not value:
        raise ValueError(f"{field} 不能为空")
    try:
        etree.XPath(value)
    except etree.XPathError as exc:
        raise ValueError(f"{field} 不是有效 XPath：{exc}") from exc
    return value


def _field_param(field, relative=False):
    if not isinstance(field, dict):
        raise ValueError("字段必须是对象")
    name = _text(field.get("name"), "字段名", 120).strip()
    if not name:
        raise ValueError("字段名不能为空")
    attribute = field.get("attribute", "text")
    if attribute not in ("text", "href", "src", "value", "title", "number"):
        raise ValueError("字段属性只支持 text、href、src、value、title、number")
    path = _xpath(field.get("xpath", ""), "字段 XPath")
    relative = bool(field.get('relative', path.startswith('.'))) and relative
    if relative and path.startswith('.'):
        path = path[1:] or '.'
    node_type = {"text": 0, "href": 2, "src": 4,
                 "value": 3, "title": 0, "number": 0}[attribute]
    script = ""
    content_type = 0
    if attribute == "href":
        content_type = 1
    elif attribute == "src":
        content_type = 1
    elif attribute == "value":
        content_type = 1
    elif attribute == "title":
        content_type = 9
        script = 'return arguments[0].getAttribute("title") || "";'
    elif attribute == "number":
        content_type = 9
        script = 'return (arguments[0].textContent || "").replace(/[^0-9.]/g, "");'
    if "native_content" in field and field.get('native_attribute') == attribute:
        content_type = int(field["native_content"])
        if content_type not in FIELD_CONTENT:
            raise ValueError('不支持此字段提取方式')
        script = _text(field.get("native_js") or "", "提取脚本", 50000)
    return {
        "nodeType": node_type, "contentType": content_type,
        "relative": bool(relative), "name": name, "desc": "",
        "extractType": 0, "relativeXPath": path,
        "allXPaths": [], "exampleValues": [{"num": 0, "value": ""}],
        "default": _text(field.get("default", ""), "字段默认值", 500),
        # The source executor otherwise re-enables its static HTML optimizer,
        # which appends text() to unions without preserving XPath precedence.
        "beforeJS": "return true;", "beforeJSWaitTime": 0, "JS": script,
        "JSWaitTime": 0, "afterJS": "", "afterJSWaitTime": 0,
        "downloadPic": int(bool(field.get("download_pic"))), "iframe": bool(field.get("iframe", False)),
        "paraType": "text", "recordASField": int(bool(field.get("record", True))),
        "splitLine": int(bool(field.get("split_line", False))),
        "optimizable": False,
    }


def _custom_params(code, *, title, code_mode=0, wait=0, record=False,
                   new_line=False, iframe=False):
    return _base(wait=wait) | {
        "codeMode": int(code_mode), "code": _text(code, "JavaScript", 50000),
        "waitTime": float(wait), "clear": 0,
        "recordASField": int(bool(record)), "paraType": "text",
        "newLine": int(bool(new_line)), "iframe": bool(iframe),
    }


def _resolved_xpath(graph, path, parent, scope_id):
    """Resolve a scoped target, then let the native action retain its semantics.

    Native select.useLoop means use the loop *value*, while click.useLoop means
    use a relative *locator*. Do not overload those incompatible conventions.
    The concrete path is computed from the live target for every iteration.
    """
    name = '__target_' + str(len(graph))
    code = ('const scope=window.__rpa_scopes[' + json.dumps(str(scope_id)) + '];'
        'const matches=document.evaluate(' + json.dumps(path) +
        ',scope,null,XPathResult.ORDERED_NODE_SNAPSHOT_TYPE,null);'
        'if(matches.snapshotLength!==1)throw new Error("Scoped XPath must match exactly one element");'
        'let e=matches.snapshotItem(0),parts=[];'
        'while(e&&e.nodeType===1){let i=1,p=e.previousElementSibling;'
        'while(p){if(p.tagName===e.tagName)i++;p=p.previousElementSibling;}'
        'parts.unshift(e.localName+"["+i+"]");e=e.parentElement;}'
        'return "/"+parts.join("/");')
    _node(graph, 5, name, _custom_params(code,title=name), parent)
    return 'Field[' + json.dumps(name) + ']'


def _ensure_input_param_nodes(graph, state):
    """Create EasySpider native parameter-holder nodes (option=8, loopType=3) for spec.inputs once."""
    if not state.get("inputs") or state.get("input_param_nodes"):
        return
    for alias, filename in state["inputs"].items():
        holder_params = _base() | {
            "pathList": "",
            "textList": str(filename),
            "code": "",
            "waitTime": 0,
            "exitCount": 1,
            "historyWait": 0,
            "breakMode": 0,
            "breakCode": "",
            "breakCodeWaitTime": 0,
            "scrollType": 0,
            "scrollCount": 1,
            "scrollWaitTime": 1,
            "skipCount": 0,
            "allXPaths": "",
            "quickExtractable": False,
            "loopType": 3,
            "v2InputParam": True,
            "v2InputAlias": alias,
        }
        holder_id = _node(
            graph,
            8,
            f"输入表格参数 ({alias})",
            holder_params,
            parent=0,
            node_type=1,
        )
        state["input_param_nodes"][alias] = holder_id
        state["input_parameters"].append({
            "id": len(state["input_parameters"]),
            "name": f"excelFile_{alias}",
            "nodeId": holder_id,
            "nodeName": f"输入表格 ({alias})",
            "value": str(filename),
            "desc": (
                f"Excel/CSV 表格路径（支持直接填写完整绝对路径，或 Data/ai_studio/inputs 下的文件名；"
                f"运行时注入为 window.rpa.inputs.{alias}）"
            ),
            "type": "string",
            "exampleValue": str(filename),
        })


def _emit_load_inputs_bridge(graph, parent, state, *, trigger_node_id, step_id=None):
    if not state.get("inputs"):
        return None
    _ensure_input_param_nodes(graph, state)
    return _add_bridge(
        graph,
        {
            "op": "load_inputs",
            "inputs": dict(state["inputs"]),
            "param_nodes": dict(state["input_param_nodes"]),
        },
        parent,
        f"加载表格数据_{trigger_node_id}",
        step_id=step_id,
    )


def _compile_step(graph, step, parent, state):
    if not isinstance(step, dict):
        raise ValueError("步骤必须是对象")
    op = step.get("op")
    step_id = str(step.get("step_id") or "").strip() or None
    title = _text(step.get("title", ""), "步骤标题", 120).strip()
    in_xpath_loop = bool(state.get("xpath_loop"))
    start_idx = len(graph)

    def _record_source_map(primary_node_id):
        options = step.get('native_options')
        if options:
            if not isinstance(options, dict) or options.keys() - NATIVE_OPTIONS:
                raise ValueError('不支持此原生节点选项')
            graph[primary_node_id]['parameters'].update(options)
        if not step_id:
            return
        node_ids = list(range(start_idx, len(graph)))
        entry = {
            "step_id": step_id,
            "op": op,
            "primary_node_id": primary_node_id,
            "node_ids": node_ids,
            "titles": [graph[nid]["title"] for nid in node_ids],
            "scope_loop_node": state.get("xpath_loop"),
            "scope_xpaths": list(state.get("scope_xpaths", [])),
        }
        if step.get("xpath"):
            entry["xpath"] = step.get("xpath")
        if op == "loop":
            entry["kind"] = step.get("kind", "xpath")
        state["source_map"][step_id] = entry

    if op == "open":
        url = _validate_url(step.get("url", state["start_url"]))
        is_first_open = not state.get("first_open_emitted")
        state["first_open_emitted"] = True
        p = _base(wait=float(step.get("wait", 0)))
        p.update({"url": url if is_first_open else 'about:blank', "links": url, "maxWaitTime": int(step.get("max_wait", 15)),
                  "cookies": "", "scrollType": 0, "scrollCount": 1,
                  "scrollWaitTime": 1})
        nid = _node(graph, 1, _tag_title(step_id, title or "打开网页"), p, parent, step_id=step_id)
        if state.get("inputs"):
            _emit_load_inputs_bridge(graph, parent, state, trigger_node_id=nid, step_id=step_id)
        _record_source_map(nid)
        return nid
    if op in ("click", "input", "select"):
        path = _xpath(step.get("xpath", ""), "步骤 XPath")
        relative = bool(step.get("relative", False)) or path.startswith(".")
        if op == "input":
            raw_blur = step.get("blur")
            if raw_blur is not None and not isinstance(raw_blur, bool):
                raise ValueError("input 的 blur 必须是布尔值")
            blur = True if raw_blur is None else raw_blur
            if step.get('value_js') or (relative and in_xpath_loop):
                scope = str(state['xpath_loop']) if relative and in_xpath_loop else None
                # The host bridge resolves the current scope by identity, and uses
                # Playwright keyboard input, including React/Vue change events.
                action = {'op': 'input', 'scope_id': scope,
                    'xpath': path, 'value': _text(step.get('value', ''))}
                if step.get('value_js'):
                    action['value_js'] = _text(step['value_js'], 'value_js', 50000)
                if not blur:
                    action['blur'] = False
                nid = _add_bridge(graph, action, parent,
                    _tag_title(step_id, title or "填写当前循环元素"), step_id=step_id)
                _record_source_map(nid)
                return nid
        if op in ('click','select') and relative and in_xpath_loop and not step.get("native_options",{}).get("useLoop"):
            path = _resolved_xpath(graph,path,parent,state['xpath_loop'])
            relative = False
        if op == 'click' and step.get("native_options",{}).get("useLoop"):
            path = path.removeprefix('.')
        p = _base(path, float(step.get("wait", 0)))
        p["useLoop"] = relative and in_xpath_loop
        if op == "click":
            p.update({"newTab": int(bool(step.get("new_tab", False))),
                      "scrollType": 0, "scrollCount": 1, "scrollWaitTime": 1,
                      "clickWay": int(step.get("click_way", 0)),
                      "maxWaitTime": int(step.get("max_wait", 15)),
                      "params": [], "allXPaths": [], "alertHandleType": 0})
            if step.get('native_options'):
                clicked = _node(graph, 2, _tag_title(step_id, title or "点击元素"), p, parent, step_id=step_id)
                _record_source_map(clicked)
                return clicked
            key='click_'+str(len(graph))
            _add_bridge(graph,{'op':'navigation_before','key':key,'xpath':path,
                'new_tab':bool(step.get('new_tab'))},parent,'__before_'+key, step_id=step_id)
            clicked=_node(graph, 2, _tag_title(step_id, title or "点击元素"), p, parent, step_id=step_id)
            _add_bridge(graph,{'op':'navigation_after','key':key,
                'timeout':p['maxWaitTime']},parent,'__after_'+key, step_id=step_id)
            _record_source_map(clicked)
            return clicked
        if op == "input":
            p.update({"value": _text(step.get("value", "")),
                      "index": int(step.get("index", 0)), "allXPaths": []})
            nid = _node(graph, 4, _tag_title(step_id, title or "输入文字"), p, parent, step_id=step_id)
            _record_source_map(nid)
            return nid
        option_mode = _resolve_select_option_mode(step)
        raw_val = step.get("value", "")
        if option_mode == 1 and isinstance(raw_val, int) and not isinstance(raw_val, bool):
            option_value = str(raw_val)
        else:
            option_value = _text(raw_val)
        p.update({"optionMode": option_mode,
                  "optionValue": option_value,
                  "index": int(step.get("index", 0))})
        nid = _node(graph, 6, _tag_title(step_id, title or "选择下拉选项"), p, parent, step_id=step_id)
        _record_source_map(nid)
        return nid
    if op in ("script", "scroll"):
        code = step.get("code", "")
        if op == "scroll" and not code:
            code = "window.scrollBy(0, Math.max(window.innerHeight, 600));"
        mode = step.get("code_mode", "js")
        if mode not in SCRIPT_MODES:
            raise ValueError("code_mode 只支持 JavaScript：js、element_js")
        # Preserve exact title on script nodes because EasySpider uses title for Field["..."] & output column names.
        if step.get('record'):
            title = title or '执行脚本'
            if title not in state['fields']:
                state['fields'].append(title)
        node_title = title if op == "script" and title else (
            _tag_title(step_id, title or "滚动页面") if op == "scroll" else (title or "执行脚本")
        )
        nid = _node(graph, 5, node_title,
                    _custom_params(code, title=node_title, code_mode=SCRIPT_MODES[mode],
                                   wait=float(step.get("wait", 0)),
                                   record=bool(step.get("record", False)),
                                   new_line=bool(step.get("new_line", False)),
                                   iframe=bool(step.get("iframe", False))), parent, step_id=step_id)
        _record_source_map(nid)
        return nid
    if op == "extract":
        fields = step.get("fields")
        if not isinstance(fields, list) or not fields:
            raise ValueError("extract 步骤至少需要一个字段")
        params = [_field_param(field, in_xpath_loop or "native_options" in step) for field in fields]
        p = _base(wait=float(step.get("wait", 0)))
        p.update({"params": params, "clear": int(bool(step.get("clear", False))),
                  "newLine": int(bool(step.get("new_line", True)))})
        node = _node(graph, 3, _tag_title(step_id, title or "提取数据"), p, parent, step_id=step_id)
        for field in fields:
            name = _text(field.get("name"), "字段名", 120).strip()
            if field.get('record', True) and name not in state["fields"]:
                state["fields"].append(name)
        _record_source_map(node)
        return node
    if op == "loop":
        kind = step.get("kind", "xpath")
        p = _base(wait=float(step.get("wait", 0)))
        p.update({"pathList": "", "textList": "", "code": "", "waitTime": 0,
                  "exitCount": int(step.get("exit_count", 0)), "historyWait": 2,
                  "breakMode": 0, "breakCode": "", "breakCodeWaitTime": 0,
                  "scrollType": 0, "scrollCount": 1, "scrollWaitTime": 1,
                  "skipCount": int(step.get("skip_count", 0)), "allXPaths": "",
                  "quickExtractable": False})
        type_map = {"single":0, "count": 0, "xpath": 1, "fixed_elements": 2, "text": 3, "url": 4, "js": 5}
        if kind not in type_map:
            raise ValueError("loop kind 只支持 xpath、fixed_elements、text、url、js")
        p["loopType"] = type_map[kind]
        if kind == 'single':
            p['xpath'] = _xpath(step.get('xpath'), '单元素循环 XPath')
            p['exitElement'] = _xpath(step.get('exit_element') or '//body', '循环停止判断 XPath')
            if not 0 <= p['exitCount'] <= 100000:
                raise ValueError('循环次数超出范围')
        elif kind == 'count':
            p['xpath']='//body'
            p['exitCount']=int(step.get('count',0))
            if not 1 <= p['exitCount'] <= 100000:
                raise ValueError('count 循环需要 1 到 100000 的 count')
        elif kind in ("xpath", "fixed_elements"):
            if kind == "xpath":
                p["xpath"] = _xpath(step.get("xpath", ""), "循环 XPath")
            else:
                paths = step.get("paths", [])
                if not isinstance(paths, list) or not paths:
                    raise ValueError("fixed_elements 循环需要 paths")
                p["pathList"] = "\n".join(_xpath(x, "固定元素 XPath") for x in paths)
        elif kind in ("text", "url"):
            values = step.get("values", step.get("text_list", []))
            if not isinstance(values, list):
                raise ValueError("文本/网址循环需要 values 数组")
            p["textList"] = "\n".join(_text(x, "循环值") for x in values)
        else:
            condition = _text(step.get("code", ""), "循环代码", 50000)
            counter = '__rpa_loop_' + str(len(graph) + 1)
            limit = int(step.get('max_iterations', 500))
            if not 1 <= limit <= 100000:
                raise ValueError('max_iterations 必须在 1 到 100000 之间')
            if state.get("inputs") and ("rpa.inputs" in condition or parent == 0):
                limit = max(limit, MIN_INPUT_LOOP_ITERATIONS)
                step["max_iterations"] = limit
            p['code'] = ('const keepGoing=(function(){' + condition + '})();'
                'if(!keepGoing)return false;'
                f'window.{counter}=(window.{counter}||0)+1;'
                f'if(window.{counter}>{limit})throw new Error("RPA loop limit exceeded");'
                'return true;')
            p["waitTime"] = float(step.get("wait", 0))
            # A nested loop is invoked anew for every outer iteration. Reset
            # its guard at entry, rather than accumulating across invocations.
            _node(graph, 5, '__reset_' + counter, _custom_params(
                'window.' + counter + '=0;', title=''), parent, step_id=step_id)
        loop = _node(graph, 8, _tag_title(step_id, title or "循环"), p, parent, node_type=1, step_id=step_id)
        if kind == 'xpath':
            _node(graph, 5, '__scope_' + str(loop), _custom_params(
                'window.__rpa_scopes=window.__rpa_scopes||{};window.__rpa_scopes['
                + json.dumps(str(loop)) + ']=arguments[0];', title='', code_mode=2), loop, step_id=step_id)
        _record_source_map(loop)
        old = state.get("xpath_loop")
        old_scopes = list(state.get("scope_xpaths", []))
        state["xpath_loop"] = loop if kind == "xpath" else old
        if kind == "xpath":
            state["scope_xpaths"] = old_scopes + [p["xpath"]]
        for child in step.get("steps", []):
            _compile_step(graph, child, loop, state)
        state["xpath_loop"] = old
        state["scope_xpaths"] = old_scopes
        return loop
    if op == "condition":
        branches = step.get("branches")
        if not isinstance(branches, list) or not branches:
            raise ValueError("condition 至少需要一个分支")
        judge = _node(graph, 9, _tag_title(step_id, title or "条件判断"), _base(), parent, node_type=2, step_id=step_id)
        _record_source_map(judge)
        for branch in branches:
            if not isinstance(branch, dict):
                raise ValueError("条件分支必须是对象")
            branch_type = branch.get("type", "default")
            bp = _base()
            if branch_type == "default":
                bp.update({"class": 0, "value": "", "code": "", "waitTime": 0})
            elif branch_type == "element":
                path = _xpath(branch.get("xpath", ""), "条件 XPath")
                bp.update({"class": 2, "value": path,
                           "code": "", "waitTime": 0})
                if path.startswith('.') and in_xpath_loop:
                    bp.update({'class':5, 'value':'', 'code':
                        'return !!document.evaluate(' + json.dumps(path) +
                        ',window.__rpa_scopes[' + json.dumps(str(state['xpath_loop'])) +
                        '],null,XPathResult.FIRST_ORDERED_NODE_TYPE,null).singleNodeValue;'})
            elif branch_type == "text":
                bp.update({"class": 1, "value": _text(branch.get("value", ""), "条件文本"),
                           "code": "", "waitTime": 0})
            elif branch_type == "js":
                mode = 5
                bp.update({"class": mode, "value": "", "code": _text(branch.get("code", ""), "条件代码"),
                           "waitTime": float(branch.get("wait", 0))})
            else:
                raise ValueError("未知条件分支类型")
            branch_id = _node(graph, 10, branch.get("title", "条件分支"), bp, judge, node_type=3, step_id=step_id)
            for child in branch.get("steps", []):
                _compile_step(graph, child, branch_id, state)
        return judge
    if op == 'hover':
        path = _xpath(step.get('xpath', ''))
        if step.get('native_options',{}).get('useLoop'):
            path = path.removeprefix('.')
        elif in_xpath_loop and (path.startswith('.') or step.get('relative')):
            path = _resolved_xpath(graph,path,parent,state['xpath_loop'])
        p = _base(path, float(step.get('wait', 0)))
        nid = _node(graph, 7, _tag_title(step_id, title or '移动到元素'), p, parent, step_id=step_id)
        _record_source_map(nid)
        return nid
    if op in ('break','continue','clear','emit','refresh'):
        mode={'break':3,'continue':4,'clear':10,'emit':11,'refresh':8}[op]
        nid = _node(graph,5,title or ('__'+op+'_'+str(len(graph))),
                    _custom_params('',title=title,code_mode=mode),parent, step_id=step_id)
        if op == 'refresh' and state.get("inputs"):
            _emit_load_inputs_bridge(graph, parent, state, trigger_node_id=nid, step_id=step_id)
        _record_source_map(nid)
        return nid
    if op in ('keypress', 'extract_rows', 'assert', 'wait'):
        action = dict(step)
        if op == 'keypress':
            if action.get('key') not in ('PAGE_DOWN','PAGE_UP','END','HOME','TAB','ENTER','ESCAPE','DOWN','UP','LEFT','RIGHT'):
                raise ValueError('不支持的按键')
            _xpath(action.get('xpath', '//body'))
        if op == 'wait':
            has_code = isinstance(action.get('code'), str) and bool(action['code'].strip())
            has_xpath = isinstance(action.get('xpath'), str) and bool(action['xpath'].strip())
            if not has_code and not has_xpath:
                raise ValueError('wait 步骤必须提供 code 或 xpath')
            if has_code and has_xpath:
                raise ValueError('wait 步骤不能同时提供 code 和 xpath，请只保留其一')
            if has_xpath:
                action['xpath'] = _xpath(action['xpath'], 'wait XPath')
        if op == 'extract_rows':
            if not isinstance(action.get('columns'), list) or not action['columns']:
                raise ValueError('extract_rows 需要明确的 columns')
            for name in action['columns']:
                if name not in state['fields']:
                    state['fields'].append(name)
        nid = _add_bridge(graph, action, parent, _tag_title(step_id, title or op), step_id=step_id)
        _record_source_map(nid)
        return nid
    raise ValueError(f"不支持的通用步骤：{op}")


def compile_generic_workflow(spec):
    """Compile a structured workflow specification into native task JSON."""
    if not isinstance(spec, dict):
        raise ValueError("流程规范必须是对象")
    spec = ensure_step_ids(spec)
    start_url = _validate_url(spec.get("start_url", ""))
    raw_inputs = spec.get("inputs") or {}
    if not isinstance(raw_inputs, dict):
        raise ValueError("inputs 必须是对象")
    inputs_map = {
        _text(k, "输入表格别名", 120).strip(): _text(v, "输入表格路径", 500).strip()
        for k, v in raw_inputs.items()
        if str(k or "").strip() and str(v or "").strip()
    }
    graph = [{"id": 0, "index": 0, "parentId": 0, "type": -1,
              "option": 0, "title": "root", "sequence": [],
              "isInLoop": False, "parameters": _base()}]
    state = {
        "start_url": start_url,
        "fields": [],
        "xpath_loop": None,
        "scope_xpaths": [],
        "source_map": {},
        "inputs": inputs_map,
        "input_param_nodes": {},
        "input_parameters": [],
        "first_open_emitted": False,
    }
    steps = spec.get("steps", [])
    if not isinstance(steps, list):
        raise ValueError("steps 必须是数组")
    if inputs_map and (not steps or not isinstance(steps[0], dict) or steps[0].get("op") != "open"):
        _ensure_input_param_nodes(graph, state)
    for step in steps:
        _compile_step(graph, step, 0, state)
    output = [{"id": i, "name": name, "desc": "", "type": "text",
               "recordASField": 1, "exampleValue": ""}
              for i, name in enumerate(state["fields"])]
    # Native customOperation always assigns outputParameters[node.title], even
    # for non-recorded operations. Every such slot must exist in the initial
    # native schema so outputParametersRecord remains aligned with dict order.
    for custom in (n for n in graph if n['option'] == 5):
        if custom['title'] not in {f['name'] for f in output}:
            output.append({'id':len(output), 'name':custom['title'], 'desc':'',
                'type':'text','exampleValue':'',
                'recordASField':int(bool(custom['parameters'].get('recordASField')))})
    task = {
        "id": -1, "name": _text(spec.get("task_name", "通用 AI 流程"), "任务名", 240) or "通用 AI 流程",
        "url": start_url, "links": start_url,
        "create_time": datetime.now(timezone.utc).isoformat(),
        "version": "0.6.5", "taskMode": "generic",
        "containJudge": any(n["option"] == 9 for n in graph),
        "desc": "AI 生成通用 EasySpider 流程",
        "inputParameters": state["input_parameters"], "outputParameters": output, "graph": graph,
        "outputFormat": spec.get("output_format", "csv"), "saveThreshold": 10,
        "inputExcel": _text(spec.get("input_excel", ""), "input_excel", 500),
        "quitWaitTime": 0, "removeDuplicate": int(bool(spec.get("deduplicate", False))),
        "cloudflare": 0, "environment": 0, "browser": "chrome",
        "v2Workflow": spec,
        "v2SourceMap": state["source_map"],
    }
    validate_generic_task(task)
    return task


def validate_generic_task(task):
    if not isinstance(task, dict) or task.get("taskMode") != "generic":
        raise ValueError("不是通用任务")
    graph = task.get("graph")
    if not isinstance(graph, list) or not graph or graph[0].get("option") != 0:
        raise ValueError("缺少 root 节点")
    allowed = {0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10}
    extraction_names = []
    for i, node in enumerate(graph):
        if node.get("index") != i or node.get("id") != i or node.get("option") not in allowed:
            raise ValueError("节点索引或类型不正确")
        if i and (node.get("parentId", -1) >= i or i not in graph[node["parentId"]].get("sequence", [])):
            raise ValueError("父节点关系不正确")
        for child in node.get("sequence", []):
            if child <= i or child >= len(graph) or graph[child].get("parentId") != i:
                raise ValueError("执行顺序引用无效")
        p = node.get("parameters", {})
        if 'codeMode' in p and node['option'] != 5:
            raise ValueError('codeMode 只能用于自定义 JavaScript 操作')
        if node["option"] in (1, 2, 4, 6, 8) and p.get("xpath"):
            _xpath(p["xpath"], "节点 XPath")
        if node["option"] == 5:
            if p.get('codeMode') == 5:
                if not p.get('v2Action') or p['code'] != _bridge_code(p['v2Action']):
                    raise ValueError('仅允许编译器内置桥接代码；模型脚本必须为 JavaScript')
            elif p.get('codeMode') in (3,4,8,10,11):
                pass
            elif p.get("codeMode") not in SCRIPT_MODES.values():
                raise ValueError("自定义 JavaScript 操作的 codeMode 无效")
            if p.get('codeMode') in (0,2,5) and (not isinstance(p.get("code"), str) or not p["code"].strip()):
                raise ValueError("自定义操作缺少代码")
        if node["option"] == 10 and p.get("class") == 2:
            _xpath(p.get("value", ""), "条件 XPath")
        if node["option"] == 3:
            for field in p.get("params", []):
                _xpath(field.get("relativeXPath", "."), "字段 XPath")
                name = field.get("name", "").strip()
                if not name:
                    raise ValueError("字段名不能为空")
                if field.get("recordASField", 1):
                    extraction_names.append(name)
        if node['option'] == 5:
            if p.get('v2Action',{}).get('op') == 'extract_rows':
                extraction_names.extend(p['v2Action']['columns'])
            if p.get('recordASField'):
                extraction_names.append(node['title'])
    outputs = [f.get("name") for f in task.get("outputParameters", [])]
    if len(outputs) != len(set(outputs)):
        raise ValueError("输出字段重名")
    recorded = [f['name'] for f in task.get('outputParameters',[]) if f.get('recordASField',1)]
    if recorded != list(dict.fromkeys(extraction_names)):
        raise ValueError("输出字段与采集节点不一致")
    if task.get("outputFormat", "csv") not in SUPPORTED_OUTPUT:
        raise ValueError("输出格式不支持")
    return True
