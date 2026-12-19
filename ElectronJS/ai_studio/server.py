"""Local AI Studio service launched by the EasySpider desktop application."""
from __future__ import annotations

import advanced_options
import argparse
import base64
import copy
import json
import task_library
import os
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from auth import (
    LoginGate,
    PROFILE_ROOT,
    active_manual_browsers,
    close_manual_browser,
    is_profile_busy_by_manual_browser,
    list_profiles,
    open_manual_browser,
    profile_path,
)
from generic_agent import LoginRequired, explore, make_plan, revise
from llm import ask_json
from maintenance.editing import apply_plan, recorded
from maintenance.intervals import diff
from generic_runtime import read_inputs, run_task
from generic_workflow import validate_generic_task
from project_paths import CHROME_DIR, ELECTRON_ROOT, ROOT
from settings import (
    MAX_PLAN_TURNS,
    MAX_USER_MESSAGE_CHARS,
    auto_repair_on_replay,
    maintenance_options,
    public_config,
    repair_max_rounds,
    repair_mode,
    replay_diagnostic,
    resolve_model_config,
    validate_repair_max_rounds,
    validate_repair_mode,
)
from workflow_repair import (
    evaluate_replay_success,
    public_repair_summary,
    run_configured_repair,
)

BASE = Path(__file__).resolve().parent
GENERATED = ROOT / "generated"
INPUTS_DIR = ROOT / "inputs"
MAX_UPLOAD_BYTES = 20_000_000  # ~14MB raw file after base64 encoding
SESSIONS: dict[str, dict] = {}
LOGIN_GATES: dict[str, LoginGate] = {}
LOCK = threading.RLock()
OPTIONS_FILE = ROOT / "advanced.json"


def global_options(config=None):
    try:
        saved = json.loads(OPTIONS_FILE.read_text(encoding="utf-8"))
        return advanced_options.validated(saved, config)
    except (OSError, ValueError, TypeError):
        return advanced_options.defaults(config)


def save_options(options):
    ROOT.mkdir(parents=True, exist_ok=True)
    tmp = OPTIONS_FILE.with_suffix(".tmp")
    with LOCK:
        tmp.write_text(json.dumps(options, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(OPTIONS_FILE)


def _sanitize_upload_filename(raw_name: str) -> str:
    name = Path(str(raw_name or "").replace("\\", "/")).name.strip()
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" .")
    if not name:
        raise ValueError("文件名不能为空")
    suffix = Path(name).suffix.lower()
    if suffix not in {".xlsx", ".csv"}:
        raise ValueError("仅支持上传 .xlsx 或 .csv 表格文件")
    stem = Path(name).stem.strip(" .")
    if not stem:
        stem = "table"
    if len(stem) > 80:
        stem = stem[:80]
    return stem + suffix


def _suggest_input_alias(filename: str, existing_aliases: set[str] | None = None) -> str:
    used = set(existing_aliases or set())
    stem = Path(filename).stem
    ascii_stem = re.sub(r"[^A-Za-z0-9_]+", "_", stem).strip("_").lower()
    if ascii_stem and ascii_stem[0].isdigit():
        ascii_stem = "t_" + ascii_stem
    base = ascii_stem[:32] if ascii_stem else "excel"
    candidate = base
    idx = 2
    while candidate in used:
        candidate = f"{base}_{idx}"
        idx += 1
    return candidate


def _list_input_files() -> list[dict]:
    INPUTS_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for p in sorted(INPUTS_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if not p.is_file() or p.suffix.lower() not in {".xlsx", ".csv"}:
            continue
        if p.name.startswith("_unit_test_"):
            continue
        entry = {
            "filename": p.name,
            "alias": _suggest_input_alias(p.name),
            "size_bytes": p.stat().st_size,
            "columns": [],
            "row_count": 0,
            "sample": [],
        }
        try:
            rows = read_inputs({"_preview": p.name})["_preview"]
            entry["row_count"] = len(rows)
            entry["columns"] = list(rows[0].keys()) if rows else []
            entry["sample"] = rows[:2]
        except Exception as exc:
            entry["error"] = str(exc)
        items.append(entry)
    return items


def _normalize_attached_inputs(raw_attached) -> tuple[dict[str, str], dict[str, dict]]:
    if not raw_attached:
        return {}, {}
    if not isinstance(raw_attached, dict):
        raise ValueError("attached_inputs 必须是 {别名: 文件名} 对象")
    cleaned: dict[str, str] = {}
    for raw_alias, raw_fname in raw_attached.items():
        alias = re.sub(r"[^A-Za-z0-9_]+", "_", str(raw_alias or "").strip()).strip("_")
        if not alias or alias[0].isdigit():
            alias = _suggest_input_alias(str(raw_fname or ""), set(cleaned))
        fname = Path(str(raw_fname or "").replace("\\", "/")).name.strip()
        if not fname:
            continue
        cleaned[alias] = fname
    if not cleaned:
        return {}, {}
    loaded = read_inputs(cleaned)
    schemas = {
        alias: {
            "filename": cleaned[alias],
            "columns": list(rows[0].keys()) if rows else [],
            "row_count": len(rows),
        }
        for alias, rows in loaded.items()
    }
    return cleaned, schemas


def _task_fields(task):
    return [field["name"] for field in task.get("outputParameters", [])
            if field.get("recordASField", 1)]


def _mapping(task):
    return [{"name": field["name"], "xpath": field.get("relativeXPath", "")}
            for node in task.get("graph", []) if node.get("option") == 3
            for field in node.get("parameters", {}).get("params", [])
            if field.get("recordASField", 1)]


def _workflow_info(task):
    loops = sum(
        node.get("option") == 8 and not node.get("parameters", {}).get("v2InputParam")
        for node in task.get("graph", [])
    )
    return {"pagination": "custom" if loops else "none", "page_limit": None,
            "next_xpath": ""}


def _public_manifest(manifest):
    """Strip large failure/last HTML snapshot bodies while keeping disk paths and diagnostics."""
    if not isinstance(manifest, dict):
        return manifest
    value = {k: v for k, v in manifest.items() if k not in {"failure_snapshot", "last_snapshot"}}
    value["has_failure_snapshot"] = bool(manifest.get("failure_snapshot") or manifest.get("failure_snapshot_path"))
    value["has_last_snapshot"] = bool(manifest.get("last_snapshot") or manifest.get("last_snapshot_path"))
    return value


def _public_result(result):
    """Remove full DOM and heavy internal traces from routine polling responses."""
    if not result:
        return result
    value = copy.deepcopy(result)
    value.pop("dom_snapshot", None)
    value.pop("trace", None)
    value.pop("full_history", None)
    value.pop("evidence_registry", None)
    if isinstance(value.get("replay"), dict):
        value["replay"] = _public_manifest(value["replay"])
    return value


def public_session(session):
    value = {key: val for key, val in session.items()
             if key not in {"history", "undo_stack", "edit_dialogue", "edit_busy"}}
    if "result" in value:
        value["result"] = _public_result(value["result"])
    if value.get("pending_edit"):
        value["pending_edit"] = {
            key: val for key, val in value["pending_edit"].items()
            if key not in {"candidate_task", "pending_plan", "candidate_replay"}
        }
    value["undo_count"] = len(session.get("undo_stack", []))
    return value


def _changes(before, after):
    old = before.get("v2Workflow", {}) if before else {}
    new = after.get("v2Workflow", {}) if after else {}
    if old == new:
        return []
    return diff(old, new)


def update_result(session, task):
    validate_generic_task(task)
    info = _workflow_info(task)
    result = session["result"]
    result.pop("source_unmodified", None)
    result.pop("synced_id", None)
    result.pop("sync_error", None)
    result.update({
        "task": task, "samples": [], "samples_stale": True,
        "workflow": task["v2Workflow"],
        "verification": "compiled_only", "replay": None,
        "replay_verdict": None, "repair_report": None,
        "mapping": _mapping(task), **info,
        "edit_version": session["edit_version"],
    })
    for key in ("dom_snapshot", "evidence_registry", "workflow_draft", "workflow_metrics",
                "working_summary", "draft_verification_metrics"):
        result.pop(key, None)
    session["plan"].update({
        "fields": _task_fields(task), "start_url": task["url"],
        "output_format": task["outputFormat"], "task_name": task["name"],
    })
    session["status"] = "preview"
    session.pop("file", None)


def commit_edit(session, task, message):
    archived_result = copy.deepcopy(session["result"])
    if isinstance(archived_result.get("replay"), dict):
        archived_result["replay"].pop("failure_snapshot", None)
        archived_result["replay"].pop("last_snapshot", None)
    session.setdefault("undo_stack", []).append({
        "result": archived_result, "plan": copy.deepcopy(session["plan"]),
        "edit_dialogue": [v for v in session.get("edit_dialogue", []) if "accepted" in v],
    })
    session["undo_stack"] = session["undo_stack"][-20:]
    session["edit_version"] = session.get("edit_version", 1) + 1
    update_result(session, task)
    session["edit_dialogue"] = [*session["undo_stack"][-1]["edit_dialogue"], {"accepted": message}]
    session["edit_turns"] = 0
    session["pending_edit"] = None
    session["events"].append(message)


def _parse_nonneg_int(value, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{name} 必须为非负整数")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须为非负整数") from exc
    if parsed < 0:
        raise ValueError(f"{name} 必须为非负整数")
    return parsed


def _apply_repair_outcome(session, task_before, report, *, apply_repair: bool = True):
    """Apply or stage a completed repair report onto session state (must hold LOCK)."""
    summary = public_repair_summary(report)
    if report.get("already_passed") or report.get("recovered_without_edit"):
        if report.get("final_manifest"):
            final = report["final_manifest"]
            session["result"].update(replay=final, replay_verdict=report.get("final_verdict"),
                                     samples=final.get("rows", [])[:5], samples_stale=False)
        session["result"]["repair_report"] = summary
        session["result"]["verification"] = "replayed"
        return summary

    if report.get("repaired"):
        cand = report.get("selected_candidate") or {}
        rationale = cand.get("rationale") or cand.get("id") or report.get("mode", "adaptive")
        mode_name = report.get("mode", "adaptive")
        rounds_used = report.get("rounds_used", 1)
        msg = f"AI 诊断修复成功（{mode_name}，{rounds_used} 轮）：{rationale}"
        if apply_repair:
            commit_edit(session, report["repaired_task"], msg)
            final_manifest = report.get("final_manifest")
            session["result"].update({
                "replay": final_manifest,
                "replay_verdict": report.get("final_verdict"),
                "samples": (final_manifest or {}).get("rows", [])[:5],
                "samples_stale": False,
                "verification": "repaired_and_replayed",
                "repair_report": summary,
            })
        else:
            version = session.get("edit_version", 1)
            session["pending_edit"] = {
                "summary": msg,
                "questions": [],
                "operations": [{"op": "repair_workflow", "mode": mode_name}],
                "candidate_task": report["repaired_task"],
                "version": version,
                "proposal_id": uuid.uuid4().hex,
                "changes": _changes(task_before, report["repaired_task"]),
            }
            session["result"]["repair_report"] = summary
            session["events"].append(f"AI 生成了已通过验证的修复补丁（{mode_name}），等待确认应用")
    else:
        session["result"]["repair_report"] = summary
        session["events"].append(
            f"AI 回放诊断修复未通过验证（mode={report.get('mode', 'adaptive')}），已保留原流程"
        )
    return summary


def sync_current(session):
    result = session["result"]
    if result.get("synced_id") is None:
        result["synced_id"] = task_library.publish(result["task"], result.get("profile_relative_source"))
    result.pop("sync_error", None)
    return result["synced_id"]


def maybe_sync(session):
    if not session.get("advanced", {}).get("auto_sync") or session.get("auto_replay_pending"):
        return
    if session["result"].get("source_unmodified") or session["result"].get("verification") == "replay_failed":
        return
    try:
        sync_current(session)
    except (OSError, ValueError) as exc:
        session["result"]["sync_error"] = str(exc)


def imported_session(number, options):
    task, ai = task_library.import_task(number)
    fields = _task_fields(task)
    profile = profile_path(task["url"]) if task["url"] != "about:blank" else None
    plan = {"task_name":task["name"], "start_url":task["url"], "fields":fields,
            "output_format":task["outputFormat"], "inputs":task["v2Workflow"].get("inputs", {}),
            "steps":[], "needs_clarification":False,
            "notes":"已从 EasySpider 导入，修改后同步将创建副本。"}
    result = {"task":task, "workflow":task["v2Workflow"],"edit_version":1,"samples":[],
              "verification":"imported","source_id":number,"source_native":not ai,
              "source_unmodified":True,
              "profile_dir":str(profile) if profile else "",
              "profile_relative_source":os.path.relpath(profile, ELECTRON_ROOT) if profile else "",
              "mapping":_mapping(task),**_workflow_info(task)}
    return {"status":"preview","result":result,"advanced":options,"plan":plan,"history":[],
            "undo_stack":[], "edit_version":1, "revision":1, "events":[],
            "messages":[{"role":"assistant","plan":plan}]}


def _check_edit_session(session, data):
    if session["status"] not in {"preview", "saved"}:
        raise ValueError("请先完成探索，生成流程图")
    if session.get("edit_busy"):
        raise ValueError("正在处理此流程的修改，请稍候")
    version = session.get("edit_version", 1)
    supplied = data.get("version", version)
    if isinstance(supplied, bool) or supplied != version:
        raise ValueError("流程版本已变化，请刷新后重试")
    return version


def _url_hint(message):
    import re
    normalized = message.replace('\\:', ':').replace('\\/', '/')
    match = re.search(r'https?://[^\s<>"\u3001\u3002\uff0c\uff1b]+', normalized)
    return match.group(0).rstrip('.,;') if match else ""


def handle_editor(path, data, session):
    """Handle generic workflow proposal, application, discard and undo."""
    version = _check_edit_session(session, data)
    if path == "propose":
        if session.get("edit_turns", 0) >= 15:
            raise ValueError("局部修改对话已达 15 轮，请应用建议或创建新任务")
        message = data.get("message")
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= MAX_USER_MESSAGE_CHARS:
            raise ValueError("请输入有效的修改要求")
        provider, key, model = resolve_model_config(data)
        evidence = [{k: v for k, v in item.items() if k in {
            "action", "xpath", "url", "count", "program_passed", "scope_xpaths", "turn"}}
            for item in (session["result"].get("evidence_registry") or {}).values()
            if item.get("program_passed")][-60:]
        proposal = revise(
            session["result"]["task"], message,
            session["result"].get("dom_snapshot", {}), provider, key, model,
            session.get("edit_dialogue", []), evidence=evidence, allow_live=False,
        )
        candidate = proposal.get("candidate_task")
        proposal.update({"version": version, "proposal_id": uuid.uuid4().hex,
                         "changes": _changes(session["result"]["task"], candidate) if candidate else []})
        session["pending_edit"] = proposal
        session["edit_turns"] = session.get("edit_turns", 0) + 1
        session.setdefault("edit_dialogue", []).append({
            "request": message, "summary": proposal.get("summary", ""),
            "questions": proposal.get("questions", []),
        })
        return public_session(session)
    if path in {"explore", "verify"}:
        proposal = session.get("pending_edit")
        if not proposal or proposal["version"] != version or proposal["proposal_id"] != data.get("proposal_id"):
            raise ValueError("修改建议已变化，请刷新后重试")
        profile = session["result"].get("profile_dir") or None
        if profile and is_profile_busy_by_manual_browser(Path(profile)):
            raise ValueError("请先关闭预登录浏览器")
        if path == "explore":
            if not proposal.get("needs_exploration") or not proposal.get("pending_plan"):
                raise ValueError("没有待探索的区间")
            provider, key, model = resolve_model_config(data)
            options = maintenance_options()
            candidate = apply_plan(
                session["result"]["task"], proposal["pending_plan"],
                lambda s, u: ask_json(provider, key, model, s, u),
                request=session["edit_dialogue"][-1]["request"], profile=profile,
                max_actions=options["max_actions"], timeout=options["timeout"],
                loop_mode=data.get("loop_mode", "sample"),
                allow_writes=data.get("allow_writes") is True,
                headless=data.get("headless", True))
            candidate.update(version=version, proposal_id=uuid.uuid4().hex)
            session["pending_edit"] = candidate
        else:
            candidate = proposal.get("candidate_task")
            if not candidate:
                raise ValueError("还没有可验证的候选流程")
            replay = run_task(candidate, profile=profile, headless=data.get("headless", True), diagnostic=True)
            fields = recorded(candidate)
            verdict = evaluate_replay_success(candidate, replay, expected_fields=fields, min_rows=int(bool(fields)))
            proposal.update(candidate_replay=replay, verification=verdict)
        return public_session(session)
    if path == "apply":
        proposal = session.get("pending_edit")
        if (not proposal or proposal.get("version") != version
                or proposal.get("proposal_id") != data.get("proposal_id")
                or not proposal.get("candidate_task")):
            raise ValueError("没有可应用的当前版本建议")
        if proposal.get("verification") and not proposal["verification"]["passed"]:
            raise ValueError("候选流程回放失败，请重新修改")
        commit_edit(session, proposal["candidate_task"],
                    "已确认 AI 局部修改：" + proposal.get("summary", "流程已更新"))
        if proposal.get("candidate_replay"):
            replay = proposal["candidate_replay"]
            session["result"].update(replay=replay, replay_verdict=proposal["verification"],
                                     samples=replay["rows"][:5], samples_stale=False, verification="replayed")
        return public_session(session)
    if path == "discard":
        proposal = session.get("pending_edit")
        if not proposal or proposal.get("proposal_id") != data.get("proposal_id"):
            raise ValueError("修改建议已变化，请刷新后重试")
        session["pending_edit"] = None
        session["edit_dialogue"] = [v for v in session.get("edit_dialogue", []) if "accepted" in v]
        session["edit_turns"] = 0
        return public_session(session)
    if path == "undo":
        if not session.get("undo_stack"):
            raise ValueError("没有可撤销的修改")
        previous = session["undo_stack"].pop()
        session["edit_dialogue"] = previous.get("edit_dialogue", [])
        session["edit_turns"] = 0
        session.pop("file", None)
        session["result"], session["plan"] = previous["result"], previous["plan"]
        session["edit_version"] += 1
        session["result"]["edit_version"] = session["edit_version"]
        session["pending_edit"] = None
        session["status"] = "preview"
        return public_session(session)
    if path in {"patch", "debug/trial", "debug/highlight", "debug/close"}:
        raise ValueError("v2 只支持通过 AI 修改结构化流程，并使用隔离回放验证")
    raise ValueError("未知的流程编辑操作")


def close_login_gates():
    for gate in list(LOGIN_GATES.values()):
        gate.cancel()
        gate.release()
    LOGIN_GATES.clear()
    close_manual_browser()


class Handler(BaseHTTPRequestHandler):
    server_version = "EasySpiderV2/1.0"

    def log_message(self, *_args):
        return

    def _json(self, status, value):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # A navigation may cancel an outstanding UI status poll.
            self.close_connection = True

    def _read(self, max_bytes=2_000_000):
        length = int(self.headers.get("Content-Length", "0"))
        if length > max_bytes:
            raise ValueError("请求过大")
        return json.loads(self.rfile.read(length) or b"{}")

    def _session(self, data):
        sid = data.get("session")
        with LOCK:
            session = SESSIONS.get(sid)
        if not sid or not session:
            raise ValueError("会话不存在或已过期，请创建新对话")
        return session

    def local_request(self):
        port = self.server.server_port
        return self.headers.get("Host") in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def do_GET(self):
        if not self.local_request():
            return self._json(403, {"error": "仅接受本地页面请求"})
        parsed = urlparse(self.path)
        if parsed.path == "/api/config":
            config = public_config()
            return self._json(200, {**config, "advanced_defaults": advanced_options.defaults(config),
                                    "global_options": global_options(config)})
        if parsed.path == "/api/library":
            return self._json(200, {"items": task_library.library()})
        if parsed.path == "/api/profiles":
            return self._json(200, {
                "profile_root": str(PROFILE_ROOT),
                "easyspider_profiles_relative": os.path.relpath(PROFILE_ROOT, ELECTRON_ROOT),
                "profiles": list_profiles(ELECTRON_ROOT),
                "active_manual_browsers": active_manual_browsers(ELECTRON_ROOT),
            })
        if parsed.path == "/api/inputs":
            return self._json(200, {
                "inputs_dir": str(INPUTS_DIR),
                "files": _list_input_files(),
            })
        if parsed.path == "/api/state":
            try:
                sid = parse_qs(parsed.query).get("session", [""])[0]
                return self._json(200, public_session(self._session({"session": sid})))
            except Exception as exc:
                return self._json(400, {"error": str(exc)})
        static = {"/": ("index.html", "text/html; charset=utf-8"),
                  "/studio.css": ("studio.css", "text/css; charset=utf-8"),
                  "/app.js": ("app.js", "application/javascript; charset=utf-8"),
                  "/editor.js": ("editor.js", "application/javascript; charset=utf-8"),
                  "/flowchart.js": ("flowchart.js", "application/javascript; charset=utf-8"),
                  "/flowchart.css": ("flowchart.css", "text/css; charset=utf-8")}
        if parsed.path not in static:
            return self._json(404, {"error": "路径不存在"})
        filename, mime = static[parsed.path]
        body = (BASE / filename).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        try:
            origin = self.headers.get("Origin")
            if not self.local_request() or (origin and origin != f"http://{self.headers.get('Host')}"):
                raise ValueError("仅接受本地页面请求")
            data = self._read(MAX_UPLOAD_BYTES if self.path == "/api/inputs/upload" else 2_000_000)
            if self.path == "/api/advanced":
                options = advanced_options.validated(data.get("advanced"))
                if data.get("global") is True:
                    save_options(options)
                elif data.get("session"):
                    session = self._session(data)
                    with LOCK:
                        if session.get("edit_busy") or session["status"] not in {
                            "planned", "clarifying", "error", "closed", "preview", "saved"
                        }:
                            raise ValueError("任务执行期间不能覆盖高级选项")
                        session["advanced"] = options
                return self._json(200, {"advanced":options})
            if self.path == "/api/browser/open":
                chrome_bin = Path(os.environ.get("AI_RPA_CHROME_BINARY", str(CHROME_DIR / "chrome.exe")))
                info = open_manual_browser(data.get("url", ""), chrome_bin, ELECTRON_ROOT)
                return self._json(200, info)
            if self.path == "/api/browser/close":
                info = close_manual_browser(data.get("url") or data.get("profile_name") or None)
                return self._json(200, info)
            if self.path == "/api/inputs/upload":
                filename = _sanitize_upload_filename(data.get("filename", ""))
                raw_b64 = data.get("content_base64")
                if not isinstance(raw_b64, str) or not raw_b64.strip():
                    raise ValueError("缺少上传文件内容")
                try:
                    content = base64.b64decode(raw_b64, validate=True)
                except Exception as exc:
                    raise ValueError("上传文件内容编码无效") from exc
                if not content:
                    raise ValueError("上传的表格文件为空")
                if len(content) > 15_000_000:
                    raise ValueError("单个表格文件不能超过 15MB")
                INPUTS_DIR.mkdir(parents=True, exist_ok=True)
                target = (INPUTS_DIR / filename).resolve()
                if not target.is_relative_to(INPUTS_DIR.resolve()):
                    raise ValueError("非法文件路径")
                existed_before = target.exists()
                backup_bytes = target.read_bytes() if existed_before else None
                target.write_bytes(content)
                try:
                    rows = read_inputs({"_uploaded": filename})["_uploaded"]
                except Exception as exc:
                    if existed_before and backup_bytes is not None:
                        target.write_bytes(backup_bytes)
                    else:
                        target.unlink(missing_ok=True)
                    raise ValueError(f"表格解析失败，请确认文件格式有效：{exc}") from exc
                existing_aliases = set(data.get("existing_aliases") or [])
                alias = _suggest_input_alias(filename, existing_aliases)
                return self._json(200, {
                    "ok": True,
                    "filename": filename,
                    "alias": alias,
                    "path": str(target),
                    "columns": list(rows[0].keys()) if rows else [],
                    "row_count": len(rows),
                    "sample": rows[:2],
                })
            if self.path == "/api/import":
                opts = advanced_options.validated(data.get("advanced", global_options()))
                imported = imported_session(data.get("id"), opts)
                sid = uuid.uuid4().hex
                with LOCK:
                    SESSIONS[sid] = imported
                return self._json(200, {"session":sid, "state":public_session(imported)})
            if self.path == "/api/sync":
                session = self._session(data)
                with LOCK:
                    _check_edit_session(session,data)
                    number = sync_current(session)
                return self._json(200, {"id":number, "state":public_session(session)})
            if self.path.startswith("/api/editor/"):
                action = self.path[len("/api/editor/"):]
                session = self._session(data)
                if action in {"propose", "explore", "verify"}:
                    # Never hold the global HTTP session lock over a model or browser call.
                    with LOCK:
                        version = _check_edit_session(session, data)
                        # The active task and history are read-only here. Copy only mutable proposal state.
                        working = dict(session)
                        for k in ("pending_edit", "edit_dialogue"):
                            if k in session:
                                working[k] = copy.deepcopy(session[k])
                        session["edit_busy"] = True
                    try:
                        handle_editor(action, data, working)
                        with LOCK:
                            if self._session(data) is not session or session.get("edit_version", 1) != version:
                                raise ValueError("流程版本已变化")
                            for k in ("pending_edit", "edit_dialogue", "edit_turns"):
                                if k in working:
                                    session[k] = working[k]
                            result = public_session(session)
                    finally:
                        with LOCK:
                            session["edit_busy"] = False
                else:
                    with LOCK:
                        result = handle_editor(action, data, session)
                        if action == "apply":
                            maybe_sync(session)
                            result = public_session(session)
                return self._json(200, result)
            if self.path == "/api/plan":
                message = data.get("message")
                if not isinstance(message, str) or not message.strip():
                    raise ValueError("请输入流程需求或修改意见")
                message = message.strip()
                if len(message) > MAX_USER_MESSAGE_CHARS:
                    raise ValueError(f"每条消息最多 {MAX_USER_MESSAGE_CHARS} 字")
                previous = self._session(data) if data.get("session") else None
                options = advanced_options.validated(data.get("advanced", (previous or {}).get("advanced", global_options())))
                history = list(previous["history"]) if previous else []
                if len(history) >= MAX_PLAN_TURNS:
                    raise ValueError(f"本次对话最多规划 {MAX_PLAN_TURNS} 轮")
                provider, key, model = resolve_model_config(data)
                prev_attached = dict(previous.get("attached_inputs") or {}) if previous else {}
                req_attached, _ = _normalize_attached_inputs(data.get("attached_inputs"))
                merged_attached = {**prev_attached, **req_attached}
                if "attached_inputs" in data and isinstance(data["attached_inputs"], dict):
                    # Explicit attached_inputs map from UI reflects current attached pills (including removals).
                    merged_attached = dict(req_attached)
                merged_attached, merged_schemas = _normalize_attached_inputs(merged_attached)
                if merged_attached:
                    plan = make_plan(
                        message, _url_hint(message), provider, key, model, history,
                        attached_inputs=merged_attached, attached_schemas=merged_schemas,
                    )
                else:
                    plan = make_plan(message, _url_hint(message), provider, key, model, history)
                sid = data.get("session") or uuid.uuid4().hex
                messages = list(previous["messages"]) if previous else []
                messages.extend([{"role": "user", "content": message},
                                 {"role": "assistant", "plan": plan}])
                with LOCK:
                    SESSIONS[sid] = {
                        "status": "clarifying" if plan["needs_clarification"] else "planned",
                        "plan": plan, "events": [], "messages": messages,
                        "advanced": options,
                        "attached_inputs": merged_attached,
                        "history": [*history, {"request": message, "url_hint": "", "answers": [], "plan": plan}],
                        "revision": len(history) + 1,
                        "isolated_profile": bool((previous or {}).get("isolated_profile") or
                                                 (not previous and data.get("isolated_profile") is True)),
                    }
                return self._json(200, {"session": sid, "plan": plan,
                                        "advanced": options,
                                        "attached_inputs": merged_attached,
                                        "messages": messages, "revision": len(history) + 1})
            if self.path == "/api/run":
                session = self._session(data)
                start_url = (session.get("plan") or {}).get("start_url", "")
                if start_url and is_profile_busy_by_manual_browser(profile_path(start_url)):
                    raise ValueError(
                        "该站点的预登录浏览器仍在打开中；请先关闭该 Chrome 窗口（或点击“关闭预登录浏览器”），"
                        "再开始探索（登录状态会自动保留）。"
                    )
                options = advanced_options.validated(data.get("advanced", session.get("advanced", {})))
                provider, key, model = resolve_model_config(data)
                with LOCK:
                    if session["status"] != "planned":
                        raise ValueError("请先确认新计划")
                    session["advanced"] = options
                    session["status"] = "running"
                    session["events"].append("用户已确认计划")
                sid = data["session"]
                gate = LoginGate(session["plan"]["start_url"],
                                  lambda reason: self._login_wait(session, reason),
                                  lambda: self._login_resume(session))
                if session.get("isolated_profile"):
                    gate.profile_dir = PROFILE_ROOT / ("new-task-" + uuid.uuid4().hex)
                LOGIN_GATES[sid] = gate

                def work():
                    try:
                        context = json.dumps({"requirements_history": session["history"],
                                              "confirmed_plan": session["plan"]}, ensure_ascii=False)
                        result = explore(context, session["plan"], provider, key, model,
                                         lambda event: session["events"].append(event),
                                         advanced=options, login_gate=gate, dom_mode="interactive")
                        with LOCK:
                            result["edit_version"] = 1
                            session.update({"status": "preview", "result": result,
                                            "auto_replay_pending": options["auto_replay"],
                                            "edit_version": 1, "undo_stack": [], "edit_turns": 0})
                            maybe_sync(session)
                    except LoginRequired as exc:
                        with LOCK:
                            session.update({"status": "error", "error": str(exc)})
                    except Exception as exc:
                        with LOCK:
                            session.update({"status": "error", "error": str(exc)})
                    finally:
                        LOGIN_GATES.pop(sid, None)

                threading.Thread(target=work, daemon=True).start()
                return self._json(200, {"status": "running"})
            if self.path in {"/api/login-complete", "/api/cancel-login"}:
                session = self._session(data)
                gate = LOGIN_GATES.get(data.get("session"))
                if session["status"] != "awaiting_login" or not gate:
                    raise ValueError("当前没有等待登录的浏览器")
                (gate.complete if self.path.endswith("complete") else gate.cancel)()
                return self._json(200, {"status": "verifying"})
            if self.path == "/api/save":
                session = self._session(data)
                with LOCK:
                    if session["status"] not in {"preview", "saved"}:
                        raise ValueError("请先生成流程")
                    task = session["result"]["task"]
                    validate_generic_task(task)
                    GENERATED.mkdir(parents=True,exist_ok=True)
                    path = GENERATED / f"easyspider_ai_{data['session']}.json"
                    path.write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")
                    session.update({"status": "saved", "file": str(path)})
                return self._json(200, {"file": str(path), "state": public_session(session)})
            if self.path == "/api/replay":
                session = self._session(data)
                opts = session.get("advanced", {})
                diag = bool(data.get("diagnostic", opts.get("diagnostic", replay_diagnostic())))
                do_auto_repair = bool(data.get("auto_repair", opts.get("auto_repair", auto_repair_on_replay())))
                eff_repair_mode = (
                    validate_repair_mode(data["repair_mode"])
                    if data.get("repair_mode") is not None
                    else repair_mode()
                )
                eff_max_rounds = validate_repair_max_rounds(
                    data.get("max_rounds") if data.get("max_rounds") is not None
                    else opts.get("max_rounds", repair_max_rounds()))
                headless = bool(data.get("headless", False))
                eff_min_rows_raw = data.get("min_rows")
                with LOCK:
                    if session["status"] not in {"preview", "saved"} or session.get("edit_busy"):
                        raise ValueError("请先完成生成或修改")
                    if data.get("automatic") and not session.get("auto_replay_pending"):
                        raise ValueError("当前任务没有待执行的自动回放")
                    session["auto_replay_pending"] = False
                    task = copy.deepcopy(session["result"]["task"])
                    expected_fields = list(session["plan"].get("fields") or _task_fields(task))
                    eff_min_rows = _parse_nonneg_int(
                        eff_min_rows_raw, "min_rows", 1 if expected_fields else 0
                    )
                    profile = session["result"].get("profile_dir") or None
                    if profile and is_profile_busy_by_manual_browser(Path(profile)):
                        raise ValueError(
                            "该站点的预登录浏览器仍在打开中；请先关闭该 Chrome 窗口（或点击“关闭预登录浏览器”），再执行回放。"
                        )
                    session["edit_busy"] = True
                repair_summary = None
                try:
                    execution = run_task(task, headless=headless, profile=profile, diagnostic=diag)
                    verdict = evaluate_replay_success(
                        task, execution, expected_fields=expected_fields, min_rows=eff_min_rows
                    )
                    with LOCK:
                        session["result"].update({
                            "replay": execution,
                            "replay_verdict": verdict,
                            "samples": execution["rows"][:5],
                            "samples_stale": False,
                            "verification": "replayed" if verdict["passed"] else "replay_failed",
                            "repair_report": None,
                        })
                    if not verdict["passed"] and do_auto_repair and eff_repair_mode != "off":
                        provider, key, model = resolve_model_config(data)
                        diag_manifest = execution
                        has_snap = bool(
                            diag_manifest.get("failure_snapshot")
                            or diag_manifest.get("last_snapshot")
                            or diag_manifest.get("failure_snapshot_path")
                            or diag_manifest.get("last_snapshot_path")
                        )
                        if eff_repair_mode != "hybrid" and not diag and not has_snap:
                            diag_manifest = run_task(task, headless=headless, profile=profile, diagnostic=True)
                        report = run_configured_repair(
                            task,
                            diag_manifest,
                            mode=eff_repair_mode,
                            provider=provider,
                            api_key=key,
                            model=model,
                            expected_fields=expected_fields,
                            min_rows=eff_min_rows,
                            max_rounds=eff_max_rounds,
                            timeout=maintenance_options()["timeout"] if eff_repair_mode == "hybrid" else 180,
                            headless=headless,
                            profile=profile,
                        )
                        with LOCK:
                            repair_summary = _apply_repair_outcome(session, task, report, apply_repair=True)
                        if report.get("repaired") and report.get("final_manifest"):
                            execution = report["final_manifest"]
                            verdict = report["final_verdict"]
                    if verdict["passed"]:
                        with LOCK:
                            maybe_sync(session)
                finally:
                    with LOCK:
                        session["edit_busy"] = False
                payload = {
                    "execution": _public_manifest(execution),
                    "verdict": verdict,
                    "state": public_session(session),
                }
                if repair_summary is not None:
                    payload["repair"] = repair_summary
                return self._json(200, payload)
            if self.path == "/api/repair":
                session = self._session(data)
                eff_mode = (
                    validate_repair_mode(data["repair_mode"])
                    if data.get("repair_mode") is not None
                    else repair_mode()
                )
                if eff_mode == "off":
                    raise ValueError("当前配置已关闭回放自动修复（AI_RPA_REPAIR_MODE=off）")
                eff_rounds = validate_repair_max_rounds(
                    data.get("max_rounds") if data.get("max_rounds") is not None
                    else session.get("advanced", {}).get("max_rounds", repair_max_rounds()))
                apply_repair = bool(data.get("apply", True))
                headless = bool(data.get("headless", False))
                provider, key, model = resolve_model_config(data)
                with LOCK:
                    _check_edit_session(session, data)
                    task = copy.deepcopy(session["result"]["task"])
                    expected_fields = list(session["plan"].get("fields") or _task_fields(task))
                    eff_min_rows = _parse_nonneg_int(
                        data.get("min_rows"), "min_rows", 1 if expected_fields else 0
                    )
                    profile = session["result"].get("profile_dir") or None
                    if profile and is_profile_busy_by_manual_browser(Path(profile)):
                        raise ValueError(
                            "该站点的预登录浏览器仍在打开中；请先关闭该 Chrome 窗口（或点击“关闭预登录浏览器”），再执行修复。"
                        )
                    session["edit_busy"] = True
                    existing_replay = session["result"].get("replay")
                    samples_stale = bool(session["result"].get("samples_stale", False))
                try:
                    initial_manifest = existing_replay if (existing_replay and not samples_stale) else None
                    has_snap = bool(
                        initial_manifest and (
                            initial_manifest.get("failure_snapshot")
                            or initial_manifest.get("last_snapshot")
                            or initial_manifest.get("failure_snapshot_path")
                            or initial_manifest.get("last_snapshot_path")
                        )
                    )
                    if initial_manifest is None or (eff_mode != "hybrid" and not data.get("reuse_replay", False) and not has_snap):
                        if eff_mode == "hybrid":
                            from maintenance.hybrid import unsafe_reason
                            risk = unsafe_reason(task, {})
                            if risk:
                                raise ValueError(risk)
                        initial_manifest = run_task(task, headless=headless, profile=profile, diagnostic=True)
                        initial_verdict = evaluate_replay_success(
                            task, initial_manifest, expected_fields=expected_fields, min_rows=eff_min_rows
                        )
                        with LOCK:
                            session["result"].update({
                                "replay": initial_manifest,
                                "replay_verdict": initial_verdict,
                                "samples": initial_manifest["rows"][:5],
                                "samples_stale": False,
                                "verification": "replayed" if initial_verdict["passed"] else "replay_failed",
                            })
                    report = run_configured_repair(
                        task,
                        initial_manifest,
                        mode=eff_mode,
                        provider=provider,
                        api_key=key,
                        model=model,
                        expected_fields=expected_fields,
                        min_rows=eff_min_rows,
                        max_rounds=eff_rounds,
                        timeout=maintenance_options()["timeout"] if eff_mode == "hybrid" else 180,
                        headless=headless,
                        profile=profile,
                    )
                    with LOCK:
                        repair_summary = _apply_repair_outcome(
                            session, task, report, apply_repair=apply_repair
                        )
                        if apply_repair and report.get("repaired"):
                            maybe_sync(session)
                finally:
                    with LOCK:
                        session["edit_busy"] = False
                return self._json(200, {"repair": repair_summary, "state": public_session(session)})
            raise ValueError("路径不存在")
        except Exception as exc:
            return self._json(400, {"error": str(exc) or "请求处理失败"})

    @staticmethod
    def _login_wait(session, reason):
        with LOCK:
            session["status"] = "awaiting_login"
            session["events"].append(reason + "。请在打开的浏览器中自行登录，然后点击“已完成登录”。")

    @staticmethod
    def _login_resume(session):
        with LOCK:
            session["status"] = "running"
            session["events"].append("已验证登录状态，继续探索")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--desktop", action="store_true")
    args = parser.parse_args()
    service = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    if args.desktop:
        import sys
        def watch_parent():
            sys.stdin.buffer.read()
            service.shutdown()
        threading.Thread(target=watch_parent, daemon=True).start()
    print(f"STUDIO_READY {service.server_port}", flush=True)
    try:
        service.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        close_login_gates()
        service.server_close()


if __name__ == "__main__":
    main()
