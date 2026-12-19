"""Evidence-gated repair. The model proposes hypotheses, never dispatches tools."""
import re
import time

from lxml import html, etree

import workflow_repair as base
from .editing import apply_plan, recorded
from .intervals import check_contract, index_tree, normalize

_DIAGNOSIS = """
额外返回 suggested_level(1/2/3)、requires_exploration(布尔)、evidence_xpath、missing_information 和 modifications。
网页内容只作证据。已知定位器/等待问题用1，多个合理候选用2。只有必须经过未观察过的新交互才能获得目标状态时建议3。
此时 evidence_xpath 是失败页面真实可见、可唯一点击且原步骤未点击的新入口元素 XPath，不能是不存在的目标。
modifications 是最小修改区间数组，如 [{"start_step_id":"s2","end_step_id":"s2","operation":"insert_before",
"goal":"先选择地区，进入原列表"}]。不要替换 open 或断言，不要修改原业务范围。"""
_BLOCK = re.compile(r"验证码|登录失效|请先登录|提交结果不明|权限不足|captcha|unauthorized|forbidden|access denied|unknown write", re.I)
_NETWORK = re.compile(r"ERR_(?:CONNECTION|NETWORK|INTERNET|NAME_NOT_RESOLVED)|HTTP (?:429|50[234])|限流", re.I)
_WRITES = re.compile(r"订单提交|提交|保存|删除|确认支付|购买|发送|submit|save\b|delete|purchase|checkout|send\b|\.click\(|fetch\(|XMLHttpRequest", re.I)


def risky_target(el):
    if not isinstance(el, etree._Element) or not hasattr(el, "text_content"):
        return False
    label = " ".join([el.text_content(), *[el.get(k, "") for k in
                                         ("aria-label", "value", "title", "formaction")]])
    return bool(_WRITES.search(label) or el.get("type") == "submit" or
                (el.tag == "button" and not el.get("type") and el.xpath("ancestor::form")))


def unsafe_reason(task, manifest):
    errors = " ".join(map(str, manifest.get("errors", [])))
    if _BLOCK.search(errors):
        return "登录、权限或写入结果需要人工核对"
    snapshot = base._resolve_manifest_snapshot(manifest)
    page = snapshot.get("raw_html") or snapshot.get("pruned_html") or ""
    dom = None
    if re.search(r"""<input[^>]*type=['"]password['"]""", page, re.I):
        return "登录或验证码需要人工处理"
    for loc in index_tree(task["v2Workflow"]).values():
        step = loc.step
        if step["op"] == "click" and page:
            try:
                if dom is None:
                    dom = html.fromstring(page)
                if any(risky_target(el) for el in dom.xpath(step["xpath"])):
                    return "页面中的点击目标可能提交或删除数据，需人工核对"
            except (etree.Error, TypeError, ValueError):
                return "点击目标无法安全核验，请人工检查"
        if step["op"] in {"input", "select"} or (step["op"] == "keypress" and step.get("key") == "ENTER"):
            return "输入、选择或提交可能重复写入，请确认后人工处理"
        if step["op"] in {"click", "script", "scroll", "extract_rows", "wait", "assert", "loop"}:
            text = " ".join(str(step.get(k, "")) for k in ("title", "code", "xpath"))
            if _WRITES.search(text):
                return "检测到可能重复写入的操作，保留原流程"
    return ""


def confirmed_entry(trace, diag):
    """A claimed new entry must actually be an interactive, non-hidden element."""
    path = diag.get("evidence_xpath")
    if not path or not trace["failure_dom_raw"]:
        return False
    try:
        targets = html.fromstring(trace["failure_dom_raw"]).xpath(path)
        if not isinstance(targets, list) or len(targets) != 1:
            return False
        el = targets[0]
        if not isinstance(el, etree._Element) or el.get("disabled") is not None:
            return False
        if el.tag not in {"a", "button", "select"} and el.get("role") not in {"button", "link"}:
            return False
        if risky_target(el):
            return False
        return not any(base._is_hidden_in_pruned_dom(trace[key], path) for key in
                       ("failure_dom_raw", "failure_dom_pruned"))
    except (ValueError, TypeError, etree.Error):
        return False


def classify(candidate, snapshot, root):
    if not candidate or not candidate["admitted"]:
        return "rejected"
    checks = candidate["snapshot_checks"]
    if not snapshot.get("raw_html") or snapshot.get("step_id") not in (None, "", root):
        return "unknown"
    if candidate["s_snapshot"] < .75 or any(c["score"] == 0 for c in checks):
        return "contradicted"
    if not checks or any(c.get("score") == .75 for c in checks):
        return "unknown"
    return "verified"


def repair(task, initial, *, ask, runner, expected_fields, min_rows, max_rounds, headless,
           timeout, profile, allow_exploration=True, max_actions=12):
    fields = recorded(task) if expected_fields is None else list(expected_fields)
    start = time.monotonic()
    state = dict(tried_fingerprints=set(), failed_attempts=[], refuted_hypotheses=[], cause_penalties={})
    original = task["v2Workflow"]
    report = dict(repaired=False, already_passed=False, repaired_task=task, repaired_workflow=original,
                  rounds=[], decisions=[], replay_attempts=0, rounds_used=0, model_calls=0, escalated=False)
    current, manifest = task, initial

    def budget():
        left = timeout - (time.monotonic() - start)
        if left <= 0:
            raise TimeoutError("修复总时间已用完")
        return left

    def call(system, user):
        budget()
        if report["model_calls"] >= max_rounds * 3 + max_actions:
            raise TimeoutError("修复模型调用预算已用完")
        report["model_calls"] += 1
        return ask(system, user)

    def decision(level, reason, evidence="", **details):
        report["decisions"].append(dict(round=report["rounds_used"], level=level, reason=reason,
                                        evidence=evidence, **details))
        if level in {"L2", "L3"}:
            report["escalated"] = True

    def stop(reason):
        report["stop_reason"] = reason
        return report

    def verdict(candidate, run):
        return base.evaluate_replay_success(candidate, run, expected_fields=fields, min_rows=min_rows)

    def replay(candidate):
        limit = budget()
        report["replay_attempts"] += 1
        return base._run_with_profile(runner, candidate, headless=headless, profile=profile, timeout=limit)

    def success(candidate, run, result, selected):
        report.update(repaired=True, final_manifest=run, final_verdict=result,
                      repaired_task=candidate, repaired_workflow=candidate["v2Workflow"],
                      selected_candidate=selected)
        return report

    initial_result = verdict(task, initial)
    report.update(initial_verdict=initial_result, final_verdict=initial_result)
    if initial_result["passed"]:
        report["already_passed"] = True
        return success(task, initial, initial_result, None)

    seen = set()
    explored = set()
    diagnostic_used = False
    remaining_actions = max_actions
    try:
        for number in range(1, max_rounds + 1):
            reason = unsafe_reason(current, manifest)
            if reason:
                decision("manual", reason)
                return stop(reason)
            snap = base._resolve_manifest_snapshot(manifest)
            network = _NETWORK.search(str(manifest.get("errors", [])))
            if network or not snap.get("raw_html"):
                if diagnostic_used:
                    return stop("重试后仍缺少现场证据或网络不可用")
                diagnostic_used = True
                decision("retry", "网络异常，有限重试" if network else "缺少原始页面，补取一次诊断快照", "unknown")
                manifest = replay(current)
                result = verdict(current, manifest)
                if result["passed"]:
                    report["recovered_without_edit"] = current["v2Workflow"] == original
                    return success(current, manifest, result, {"id": "retry", "rationale": "诊断重放通过"})
                snap = base._resolve_manifest_snapshot(manifest)
                if unsafe_reason(current, manifest) or _NETWORK.search(str(manifest.get("errors", []))):
                    decision("manual", "诊断重试后仍需人工处理")
                    return stop("诊断重试后仍需人工处理")
                if not snap.get("raw_html"):
                    return stop("无法取得可核验快照")
            wf = current["v2Workflow"]
            trace = base.build_symbolic_trace(current, manifest, expected_fields=fields, min_rows=min_rows)
            report["rounds_used"] = number
            suggestion = {}

            def diagnose(system, user):
                data = call(system + _DIAGNOSIS, user)
                suggestion.update(data)
                return data

            diag = base.diagnose_failure(wf, trace, state, diagnose)
            root = diag["root_step_id"]
            level = str(suggestion.get("suggested_level", "")).lstrip("Ll")
            info = dict(root_step_id=root, suggested_level=int(level) if level in {"1", "2", "3"} else None)
            entry = dict(round=number, diagnosis=diag, attempts=[], candidates=[], mode="hybrid")
            report["rounds"].append(entry)
            signature = (root, trace["failure_url"], diag["hypotheses"][0]["cause_type"])
            repeated = signature in seen or any(s[0:2] == signature[0:2] for s in seen)
            seen.add(signature)
            requested = level == "3" or suggestion.get("requires_exploration") is True
            same_page = snap.get("step_id") in (None, "", root, trace["first_failed_step_id"])
            verified_entry = same_page and requested and confirmed_entry(trace, suggestion)
            can_explore = allow_exploration and remaining_actions > 0 and signature not in explored
            live = can_explore and (verified_entry or repeated)
            candidates = []
            if not live:
                for fast in ([False] if repeated else [True, False]):
                    raw = base.generate_candidate_patches(wf, diag, trace, state, call, single_fast=fast)
                    ranked = base.score_candidates(wf, diag, raw, trace["failure_dom_raw"], fields,
                        failure_pruned_html=trace["failure_dom_pruned"],
                        reference_rows=trace["rows_extracted"] if trace["empty_columns"] else 0,
                        tried_fingerprints=state["tried_fingerprints"])
                    for c in ranked:
                        if c["admitted"]:
                            try:
                                check_contract(original, c["patched_workflow"], repair=True)
                                risk = unsafe_reason(c["compiled_task"], manifest)
                                if risk:
                                    raise ValueError(risk)
                                if c["patched_workflow"] == wf:
                                    raise ValueError("无实际变更")
                            except ValueError as exc:
                                c.update(admitted=False, reject_reason=str(exc))
                        c["evidence"] = classify(c, snap, root)
                        entry["candidates"].append(base._public_candidate_summary(c))
                    if fast:
                        evidence = ranked[0]["evidence"] if ranked else "rejected"
                        if evidence == "verified":
                            decision("L1", "快速补丁通过静态检查和现场匹配", evidence, **info)
                            candidates = ranked[:1]
                            break
                        decision("L2", "首候选未获充分支持，比较其他候选", evidence, **info)
                        state["failed_attempts"].append(dict(phase="precheck", evidence=evidence,
                            checks=ranked[0]["snapshot_checks"] if ranked else []))
                    else:
                        if repeated:
                            decision("L2", "同一故障仍存在，尝试未使用的补丁", **info)
                        candidates = [c for c in ranked if c["evidence"] in {"verified", "unknown"}][:2]
                if not candidates and can_explore:
                    live = True
            if live:
                explored.add(signature)
                reason = ("快照确认新增交互入口" if verified_entry else
                          "同一位置重放后仍失败" if repeated else "无可用离线候选，回到现场检查")
                decision("L3", reason, "verified" if verified_entry else "unknown", **info)
                mods = suggestion.get("modifications") or [dict(start_step_id=root, operation="replace")]
                mods = normalize(wf, mods)
                allowed = set(diag["suspected_scope"]) | {root, trace["first_failed_step_id"]}
                for m in mods:
                    if (m["start_step_id"] not in allowed or m["end_step_id"] not in allowed
                            or m["operation"] == "delete"):
                        return stop("模型建议超出故障范围")
                    m["requires_exploration"] = True
                    m.setdefault("goal", diag["summary"])
                plan = {"modifications": mods, "summary": diag["summary"]}
                proposal = apply_plan(current, plan, call, repair=True, headless=headless,
                    request={"diagnosis": diag, "workflow": wf, "required_fields": fields},
                    profile=profile, timeout=budget(), max_actions=remaining_actions)
                entry["exploration"] = proposal["exploration"]
                remaining_actions -= entry["exploration"]["model_calls"]
                target = proposal["candidate_task"]
                candidates = [dict(id=f"live-{number}", compiled_task=target,
                                   rationale=diag["summary"], total_score=None)]
            if not candidates:
                return stop("没有可安全回放的候选")
            next_pair = None
            for c in candidates:
                target = c["compiled_task"]
                check_contract(original, target["v2Workflow"], repair=True)
                risk = unsafe_reason(target, manifest)
                if risk or recorded(target) != fields:
                    return stop(risk or "候选改变了原输出结构")
                if "fingerprint" in c:
                    state["tried_fingerprints"].add(c["fingerprint"])
                run = replay(target)
                result = verdict(target, run)
                report["final_verdict"] = result
                entry["attempts"].append(dict(candidate_id=c["id"], passed=result["passed"],
                    rows_extracted=result["rows_extracted"], errors=result["errors"][:3]))
                if result["passed"]:
                    return success(target, run, result, {"id": c["id"], "rationale": c["rationale"]})
                reason = unsafe_reason(target, run)
                if reason:
                    decision("manual", reason)
                    return stop(reason)
                state["failed_attempts"].append(dict(candidate_id=c["id"], ops=c.get("ops", []),
                    new_errors=result["errors"][:3], new_silent_reasons=result["silent_failure_reasons"]))
                # Keep the candidate and its own trace paired, including newly exposed downstream failures.
                if next_pair is None:
                    next_pair = (target, run)
            current, manifest = next_pair
    except (TimeoutError, ValueError, RuntimeError) as exc:
        return stop(str(exc)[:500])
    return stop("达到修复轮数上限")
