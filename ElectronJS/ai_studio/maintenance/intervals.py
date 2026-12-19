"""Pure source-tree operations. Never slice the compiled native graph by node id."""
import copy
import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from generic_workflow import cleanup_mutually_exclusive_step_fields, ensure_step_ids


@dataclass
class Location:
    siblings: list
    index: int
    parents: tuple
    path: tuple

    @property
    def step(self):
        return self.siblings[self.index]


def index_tree(workflow):
    locations = {}

    def visit(steps, parents, path):
        for i, step in enumerate(steps):
            sid = step.get("step_id")
            if not sid or sid in locations:
                raise ValueError(f"缺少或重复 step_id {sid}")
            locations[sid] = Location(steps, i, parents, path + (i,))
            visit(step.get("steps", []), parents + (sid,), path + (i, -1))
            for b, branch in enumerate(step.get("branches", [])):
                visit(branch.get("steps", []), parents + (sid,), path + (i, b))

    visit(workflow["steps"], (), ())
    return locations


def locate(locations, mod):
    start = mod.get("start_step_id") or mod.get("anchor_step_id") or mod.get("step_id")
    end = mod.get("end_step_id") or start
    if start not in locations or end not in locations:
        raise ValueError(f"修改目标不存在 {start} … {end}")
    a, b = locations[start], locations[end]
    if a.siblings is not b.siblings or a.index > b.index:
        raise ValueError("区间必须在同一父节点、同一条件分支内按执行顺序排列")
    return a, b


def normalize(workflow, changes):
    if not isinstance(changes, list) or not all(isinstance(m, dict) for m in changes):
        raise ValueError("modifications 必须是修改对象数组")
    idx = index_tree(workflow)
    edits, occupied, identifiers = [], set(), set()
    parameter_edits = {}
    for i, raw in enumerate(changes):
        change = copy.deepcopy(raw)
        op = change.get("operation", "replace")
        if op not in {"insert_after", "insert_before", "replace", "update", "delete"}:
            raise ValueError(f"未知的修改操作 {op}")
        a, b = locate(idx, change)
        if a.index != b.index and op in {"update", "insert_after", "insert_before"}:
            raise ValueError("连续多步骤修改请使用 replace")
        if (op == "update" and not change.get("requires_exploration")
                and isinstance(change.get("fields"), dict) and not change.get("replacement_steps")):
            sid = a.step["step_id"]
            if sid in parameter_edits:
                previous = parameter_edits[sid]
                fields = change["fields"]
                if any(k in previous["fields"] and v != previous["fields"][k] for k,v in fields.items()):
                    raise ValueError(f"{sid} 的参数修改相互冲突")
                previous["fields"].update(fields)
                previous["goal"] = " / ".join(filter(None, [previous.get("goal"), change.get("goal")]))
                continue
            parameter_edits[sid] = change
        mid = str(change.get("id") or f"M{i+1}")
        if mid in identifiers:
            raise ValueError("修改编号重复")
        identifiers.add(mid)
        targets = {s["step_id"] for s in a.siblings[a.index:b.index + 1]}
        affected = {k for k, v in idx.items() if k in targets or targets.intersection(v.parents)}
        if affected & occupied:
            raise ValueError("修改区间重叠，请将同一段的修改合并后重试")
        occupied.update(affected)
        change.update(id=mid, operation=op, start_step_id=a.step["step_id"],
                      end_step_id=b.step["step_id"])
        edits.append(change)
    return sorted(edits, key=lambda m: idx[m["start_step_id"]].path)


def replace(workflow, mod, steps=None):
    """Re-index at every splice. Keep IDs of untouched nodes and single-node updates."""
    a, b = locate(index_tree(workflow), mod)
    first, stop = a.index, b.index + 1
    op = mod["operation"]
    if op == "insert_before":
        stop = first
    if op == "insert_after":
        first = stop
    if steps is None:
        steps = mod.get("replacement_steps")
    if op == "delete":
        steps = []
    elif op == "update" and not steps and mod.get("fields"):
        fields = mod["fields"]
        if not isinstance(fields, dict) or {"step_id", "op", "steps", "branches"} & fields.keys():
            raise ValueError("update 仅允许修改参数")
        step = copy.deepcopy(a.step)
        step.update(fields)
        cleanup_mutually_exclusive_step_fields(step, fields, prev_kind=a.step.get("kind"))
        steps = [step]
    elif not isinstance(steps, list) or not steps:
        raise ValueError(f"{mod['id']} 缺少替换步骤")
    if op == "update" and (len(steps) != 1 or steps[0]["op"] != a.step["op"]):
        raise ValueError("update 只可更新一个同类型步骤")
    new = copy.deepcopy(steps)
    reserved = set(index_tree(workflow))

    def assign(items):
        for item in items:
            if not isinstance(item, dict) or not item.get("op"):
                raise ValueError("新步骤必须包含 op")
            sid = item.get("step_id")
            if not sid or sid in reserved:
                n = len(reserved) + 1
                while f"edit{n}" in reserved:
                    n += 1
                sid = f"edit{n}"
            reserved.add(sid)
            item["step_id"] = sid
            assign(item.get("steps", []))
            for br in item.get("branches", []):
                assign(br.get("steps", []))
    assign(new)
    if new and first != stop:
        new[0]["step_id"] = a.step["step_id"]
    a.siblings[first:stop] = new
    index_tree(workflow)
    return first, new


def diff(old, new):
    a, b = index_tree(ensure_step_ids(old)), index_tree(ensure_step_ids(new))

    def item(loc):
        if not loc:
            return None
        value = {k: v for k, v in loc.step.items() if k != "steps"}
        if "branches" in value:
            value["branches"] = [{k: v for k, v in br.items() if k != "steps"}
                                 for br in value["branches"]]
        return value

    changes = []
    for sid in dict.fromkeys([*a, *b]):
        before, after = item(a.get(sid)), item(b.get(sid))
        loc = b.get(sid) or a[sid]
        if before != after or (sid in a and sid in b and
                               (a[sid].parents, a[sid].path[:-1]) != (loc.parents, loc.path[:-1])):
            changes.append(dict(path="/".join((*loc.parents, sid)), before=before, after=after))
    for key in sorted((old.keys() | new.keys()) - {"steps"}):
        if old.get(key) != new.get(key):
            changes.append(dict(path=key, before=old.get(key), after=new.get(key)))
    return changes


def check_contract(old, new, *, repair=False):
    """Reject new input sources, broken field references and loss of required checks."""
    a, b = index_tree(old), index_tree(new)
    if not b or new.get("inputs") != old.get("inputs") or old["start_url"] != new["start_url"]:
        raise ValueError("局部修改不能清空流程、更换输入或起始网址")

    def origins(wf, index):
        urls = [wf["start_url"]] + [v.step["url"] for v in index.values()
                                    if v.step["op"] == "open" and v.step.get("url")]
        return {(urlsplit(u).scheme, urlsplit(u).netloc) for u in urls}

    if origins(new, b) - origins(old, a):
        raise ValueError("新增站点需要重新规划")
    if repair:
        for sid, v in a.items():
            if v.step["op"] in {"click", "select", "condition", "keypress"} and (
                    sid not in b or b[sid].step["op"] != v.step["op"]):
                raise ValueError("修复不得删除必要交互或条件分支")
            if v.step["op"] == "loop" and (sid not in b or b[sid].step.get("op") not in {"loop", "extract_rows"}):
                raise ValueError("修复不得删除采集循环")
            if v.step["op"] in ("open", "assert") and (sid not in b or b[sid].step != v.step):
                raise ValueError("修复不得删除或改写起始页面及业务断言")
            if v.step["op"] == "input" and (sid not in b or b[sid].step.get("op") != "input" or
                    any(v.step.get(k) != b[sid].step.get(k) for k in ("value", "value_js"))):
                raise ValueError("修复不得改变用户输入值")
            if v.step["op"] == "loop" and sid in b and b[sid].step.get("op") == "loop":
                for key in ("count", "values", "max_iterations", "skip_count", "exit_count"):
                    if v.step.get(key) != b[sid].step.get(key):
                        raise ValueError("修复不得改变循环范围")

    def unresolved(index):
        defined, missing = set(), set()
        for loc in index.values():
            step = loc.step
            params = {k: v for k, v in step.items() if k not in {"steps", "branches"}}
            params["branches"] = [{k: v for k, v in br.items() if k != "steps"}
                                  for br in step.get("branches", [])]
            body = json.dumps(params, ensure_ascii=False).replace('\\"', '"')
            missing.update(set(re.findall(r"""Field\[['"]([^'"]+)['"]\]""", body)) - defined)
            if step.get("title"):
                defined.add(step["title"])
            defined.update(f["name"] for f in step.get("fields", []))
            defined.update(step.get("columns", []))
        return missing
    if unresolved(b) - unresolved(a):
        raise ValueError("修改后存在未定义的上游 Field 依赖")
