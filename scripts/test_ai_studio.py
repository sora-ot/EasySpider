"""Run with the EasySpider Python environment. Uses disposable data and local pages."""
import base64
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.request import Request, ProxyHandler, build_opener
from urllib.error import HTTPError

STUDIO = Path(__file__).resolve().parents[1] / "ElectronJS" / "ai_studio"
sys.path.insert(0, str(STUDIO))
sandbox = tempfile.TemporaryDirectory(prefix="studio-test-")
data = Path(sandbox.name)
os.environ["EASYSPIDER_DATA_DIR"] = str(data)
os.environ["EASYSPIDER_STUDIO_DATA"] = str(data / "Data" / "ai_studio")
import server
import generic_agent
import auth
auth.LEGACY = data / "archive"
import task_library
from generic_workflow import compile_generic_workflow
import settings

settings.ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
settings.ENV_FILE.write_text("", encoding="utf-8")


class TestHandler(server.Handler):
    def do_GET(self):
        if self.path == "/fixture":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<html><body><h1>Studio sample</h1><input placeholder='Search'>"
                             b"<button id='go'>Go</button></body></html>")
            return
        super().do_GET()


class StudioTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.http = server.ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        cls.base = f"http://127.0.0.1:{cls.http.server_port}"
        threading.Thread(target=cls.http.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()

    def setUp(self):
        self.tasks = data / "tasks"
        self.tasks.mkdir(exist_ok=True)
        for path in self.tasks.glob("*.json"):
            path.unlink()
        server.OPTIONS_FILE.unlink(missing_ok=True)
        server.SESSIONS.clear()
        self.url = self.base + "/fixture"
        self.spec = dict(task_name="样例流程", start_url=self.url, steps=[
            dict(op="open", url=self.url),
            dict(op="extract", fields=[dict(name="title", xpath="//h1")])])
        self.original = compile_generic_workflow(self.spec)
        self.original["id"] = 2
        self.write(self.original)
        self.native = dict(id=4, name="本地文章", links=self.url, outputFormat="csv", graph=[
            dict(option=0, sequence=[2, 1]),
            dict(option=3, parameters=dict(params=[dict(name="title", relativeXPath="//h1")])),
            dict(option=1, parameters=dict(links=self.url))])
        self.write(self.native)
        self.write(dict(self.original, id=-2), 6)

    def write(self, obj, number=None):
        path = self.tasks / f"{obj['id'] if number is None else number}.json"
        path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

    def call(self, path, **payload):
        req = Request(self.base + "/api/" + path, json.dumps(payload).encode() if payload else None,
                      {"Content-Type": "application/json"})
        # Wait for the browser/executor's own deadline so the next test never races its cleanup.
        timeout = 210 if path in {"editor/verify", "editor/explore"} else 15
        with build_opener(ProxyHandler({})).open(req, timeout=timeout) as response:
            return json.load(response)

    @staticmethod
    def workbook(*rows):
        from openpyxl import Workbook
        book = Workbook()
        for row in rows:
            book.active.append(row)
        stream = io.BytesIO()
        book.save(stream)
        book.close()
        return stream.getvalue()

    def upload(self, name, content, aliases=()):
        return self.call("inputs/upload", filename=name, existing_aliases=aliases,
                         content_base64=base64.b64encode(content).decode())

    def test_edit_generated_workflow_with_two_workbooks(self):
        first = self.upload("orders.xlsx", self.workbook(["订单号"], ["0037"]))
        old = {first["alias"]:first["filename"]}
        spec = dict(self.spec, inputs=old, steps=[
            dict(op="open", url=self.url),
            dict(op="input", xpath="//input", value_js='return window.rpa.inputs["orders"][0]["订单号"];'),
            dict(op="extract", fields=[dict(name="result", xpath="//input", attribute="value")])])
        plan = dict(task_name="订单", needs_clarification=False, start_url=self.url, fields=["result"], inputs=old)
        with patch.object(server, "resolve_model_config", return_value=("custom", "dummy", "fixture")), \
                patch.object(server, "make_plan", return_value=plan), \
                patch.object(server, "explore", return_value={"task":compile_generic_workflow(spec)}):
            sid = self.call("plan", message="输入订单号", attached_inputs=old)["session"]
            self.call("run", session=sid)
            for _ in range(80):
                state = self.call("state?session=" + sid)
                if state["status"] != "running":
                    break
                time.sleep(.05)
            self.assertEqual("preview", state["status"], state.get("error"))
            second = self.upload("orders.xlsx", self.workbook(["订单号","城市"], ["0029","宁波"], ["0037","杭州"]), list(old))
            self.assertEqual("orders_2.xlsx", second["filename"])
            self.assertEqual("orders_2", second["alias"])
            both = {**old, second["alias"]:second["filename"]}
            code = ('const id = window.rpa.inputs.orders[0]["订单号"]; '
                    'return id + "-" + window.rpa.inputs.orders_2.find(r => r["订单号"] === id)["城市"];')
            edit = dict(summary="按订单号匹配城市", expected_fields=["result"],
                        modifications=[dict(operation="update", start_step_id="s2", fields=dict(value_js=code))])
            with patch.object(generic_agent, "ask_json", side_effect=[dict(questions=["按哪列关联？"]), edit]) as llm:
                pending = self.call("editor/propose", session=sid, message="请追加城市",
                                    attached_inputs=both)["pending_edit"]
                self.assertEqual(both, pending["attached_inputs"])
                state = self.call("editor/propose", session=sid, message="按订单号")
                context = json.loads(llm.call_args.args[-1])
                self.assertEqual(old, context["current_workflow"]["inputs"])
                self.assertEqual(["订单号"], context["input_schema"]["orders"]["columns"])
                self.assertEqual(["订单号","城市"], context["input_schema"]["orders_2"]["columns"])
                self.assertEqual(2, context["input_schema"]["orders_2"]["row_count"])
                self.assertNotIn("杭州", llm.call_args.args[-1])
            self.assertEqual(old, state["attached_inputs"])
            pending = state["pending_edit"]
            self.assertTrue(any(change["path"] == "inputs" for change in pending["changes"]))
            proposal = dict(session=sid, proposal_id=pending["proposal_id"])
            verified = self.call("editor/verify", **proposal)
            self.assertTrue(verified["pending_edit"]["verification"]["passed"], verified["pending_edit"])
            self.assertEqual(old, verified["result"]["task"]["v2Workflow"]["inputs"])
            applied = self.call("editor/apply", **proposal)
            self.assertEqual([{"result":"0037-杭州"}], applied["result"]["samples"])
            self.assertEqual(both, applied["plan"]["inputs"])
            self.assertEqual(both, applied["attached_inputs"])
            number = self.call("sync", session=sid)["id"]
            imported = self.call("import", id=number)["state"]
            self.assertEqual(both, imported["attached_inputs"])
            self.assertEqual(both, imported["result"]["task"]["v2Workflow"]["inputs"])
            undo = self.call("editor/undo", session=sid)
            self.assertEqual(old, undo["plan"]["inputs"])
            self.assertEqual(old, undo["attached_inputs"])
            self.assertEqual(old, undo["result"]["task"]["v2Workflow"]["inputs"])

    def test_import_edit_workbook_live(self):
        old = {"原_表":self.upload("source.xlsx", self.workbook(["城市"], ["上海"]))["filename"]}
        spec = dict(self.spec, inputs=old)
        self.write(dict(compile_generic_workflow(spec), id=8))
        sid = self.call("import", id=8)["session"]
        new = self.upload("addresses.csv", "收件人,邮编\n张三,012345\n".encode("utf-8-sig"))
        both = {**old, "addresses":new["filename"]}
        live_plan = dict(modifications=[dict(operation="insert_after", start_step_id="s1",
                                             requires_exploration=True, goal="在搜索框填写邮编")])
        with patch.object(server, "resolve_model_config", return_value=("custom","dummy","fixture")), \
                patch.object(generic_agent, "ask_json", return_value=live_plan) as planner:
            for invalid in ({"原_表":new["filename"]}, {"other":"../source.xlsx"}, {"other":"no-file.xlsx"}):
                with self.assertRaises(HTTPError):
                    self.call("editor/propose", session=sid, message="新增表格", attached_inputs=invalid)
            planner.assert_not_called()
            pending = self.call("editor/propose", session=sid, message="填写邮编",
                                attached_inputs=both)["pending_edit"]
            self.assertTrue(pending["needs_exploration"])
            change = dict(session=sid, proposal_id=pending["proposal_id"], allow_writes=True)
            def live(value_js):
                return dict(replacement_steps=[dict(op="input", xpath="//input", value_js=value_js)], done=True)
            with patch.object(server, "ask_json", return_value=live('return window.rpa.inputs["addresses"][0]["邮编"];')):
                with self.assertRaises(HTTPError) as denied:
                    self.call("editor/explore", **dict(change, allow_writes=False))
                self.assertIn("确认可重复执行", json.load(denied.exception)["error"])
            with patch.object(server, "ask_json", return_value=live('return document.title;')):
                with self.assertRaises(HTTPError) as denied:
                    self.call("editor/explore", **change)
                self.assertIn("离线审查", json.load(denied.exception)["error"])
            with patch.object(server, "ask_json", return_value=live('return window.rpa.inputs["addresses"][0]["邮编"];')) as model:
                try:
                    state = self.call("editor/explore", **change)
                except HTTPError as exc:
                    self.fail(json.load(exc)["error"])
                schema = json.loads(model.call_args.args[-1])["input_schema"]
                self.assertEqual(["收件人","邮编"], schema["addresses"]["columns"])
                self.assertEqual(["城市"], schema["原_表"]["columns"])
            self.assertEqual(old, state["attached_inputs"])
            self.assertEqual(both, state["pending_edit"]["attached_inputs"])
            self.assertEqual(both, server.SESSIONS[sid]["pending_edit"]["candidate_task"]["v2Workflow"]["inputs"])
            state = self.call("editor/discard", session=sid, proposal_id=state["pending_edit"]["proposal_id"])
            self.assertIsNone(state["pending_edit"])
            self.assertEqual(old, state["attached_inputs"])
            self.assertEqual(old, task_library.read_task(8)["v2Workflow"]["inputs"])

    def test_import_editor_attachments_ui(self):
        from playwright.sync_api import sync_playwright
        request = "仅绑定新表，暂不修改网页操作"
        table = self.workbook(["编号", "金额"], ["001", 10])
        with patch.object(server, "resolve_model_config", return_value=("custom","dummy","fixture")), \
                patch.object(generic_agent, "ask_json", return_value=dict(attach_only=True, summary="新增输入表格")) as model, \
                sync_playwright() as pw, pw.chromium.launch(
                    executable_path=str(server.CHROME_DIR / "chrome.exe"), headless=True) as browser:
            page = browser.new_page(viewport={"width":1240, "height":800})
            page.set_default_timeout(8000)
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(self.base)
            self.assertTrue(page.is_visible("#plan-composer #chat-input"))
            self.assertFalse(page.is_visible("#edit-message"))
            page.click("#import-task")
            page.fill("#library-search", "本地文章")
            page.click(".library-row")
            page.click("#import-confirm")
            page.wait_for_selector("#edit-composer #edit-message")
            self.assertFalse(page.is_visible("#chat-card"))
            self.assertEqual(1, page.locator("textarea:visible").count())
            self.assertTrue(page.is_enabled("#edit-composer #task-options"))
            with page.expect_file_chooser() as pick:
                page.click("#upload-excel")
            pick.value.set_files([dict(name="账单.xlsx", mimeType="application/octet-stream", buffer=table),
                                  dict(name="regions.csv", mimeType="text/csv", buffer="城市\n杭州".encode())])
            page.wait_for_selector("#attached-inputs-bar .pill:nth-child(2)")
            page.wait_for_selector("#upload-excel:enabled")
            self.assertEqual(2, page.locator(".pill.pending").count())
            self.assertIn("编号、金额", page.inner_text("#attached-inputs-bar"))
            page.click("#task-options")
            page.click("#apply-options")
            page.wait_for_selector("#advanced-dialog", state="hidden")
            self.assertEqual(2, page.locator(".pill.pending").count())
            page.fill("#edit-message", request)
            page.press("#edit-message", "Control+Enter")
            page.wait_for_selector("#confirm-edit:enabled")
            self.assertEqual({"excel":"账单.xlsx", "regions":"regions.csv"},
                             json.loads(model.call_args.args[-1])["added_inputs"])
            page.click('button[aria-label="移除 regions.csv"]')
            self.assertTrue(page.is_visible("#edit-outdated"))
            self.assertTrue(page.is_disabled("#confirm-edit"))
            page.select_option("#existing-input-select", "regions.csv")
            self.assertTrue(page.is_enabled("#confirm-edit"))
            page.reload()
            page.wait_for_selector("#confirm-edit:visible")
            self.assertEqual(2, page.locator(".pill.pending").count())
            page.click("#confirm-edit")
            page.wait_for_selector("#edit-proposal", state="hidden")
            self.assertEqual(2, page.locator(".pill").count())
            self.assertEqual(0, page.locator(".pill button").count())
            self.assertEqual(2, page.inner_text("#attached-inputs-bar").count("原流程"))
            page.click("#undo-edit")
            page.wait_for_selector("#attached-inputs-bar", state="hidden")
            page.select_option("#existing-input-select", "regions.csv")
            page.fill("#edit-message", request)
            page.click("#propose-edit")
            page.click("#discard-edit")
            page.wait_for_selector("#attached-inputs-bar", state="hidden")
            page.click("#new-task")
            self.assertTrue(page.is_visible("#plan-composer #upload-excel"))
            self.assertEqual(1, page.locator("textarea:visible").count())
            self.assertEqual(0, page.locator(".pill").count())
            self.assertFalse(errors)

    def test_template_clarification_round_trip(self):
        from playwright.sync_api import sync_playwright
        # The old file is deliberately absent. The reference in the input step must still work.
        spec = dict(self.spec, inputs={"students":"missing-original.xlsx"}, steps=[
            self.spec["steps"][0],
            dict(op="input", xpath="//input", value_js='return window.rpa.inputs.students[0]["学号"];'),
            self.spec["steps"][1]])
        original = dict(compile_generic_workflow(spec), id=9, name="模板示例")
        self.write(original)
        request = "优先输入学号，没有学号列时使用姓名"
        answer = "遇到重名就跳过"
        code = 'const r=window.rpa.inputs.students[0]; return "学号" in r ? r["学号"] : r["姓名"];'
        replies = [
            dict(summary="请确认匹配方式", questions=["重名如何处理？", "没有匹配时怎么做？"]),
            dict(summary="已记录重名策略", questions=["没有匹配时怎么做？"]),
            dict(summary="更新输入列", modifications=[dict(operation="update", start_step_id="s2",
                                                        fields={"value_js":code})])]
        with patch.object(server, "resolve_model_config", return_value=("custom","dummy","fixture")), \
                patch.object(generic_agent, "ask_json", side_effect=replies) as model, \
                sync_playwright() as pw, pw.chromium.launch(
                    executable_path=str(server.CHROME_DIR / "chrome.exe"), headless=True) as browser:
            page = browser.new_page(viewport={"width":1150, "height":750})
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.set_default_timeout(8000)
            page.goto(self.base)
            page.click("#import-task")
            self.assertTrue(page.is_checked("#import-edit"))
            page.check("#import-template")
            page.fill("#library-search", "模板示例")
            page.click(".library-row")
            page.click("#import-confirm")
            page.wait_for_selector("#template-inputs select")
            self.assertEqual(0, page.locator(".pill").count())
            sid = page.evaluate("sessionStorage.getItem('ai_rpa_session')")
            for action in ("sync", "save", "replay", "repair"):
                self.assertTrue(page.is_disabled("#" + action))
                with self.assertRaises(HTTPError):
                    self.call(action, session=sid)
            self.assertTrue(page.is_disabled("#propose-edit"))
            page.set_input_files("#excel-file-input", dict(name="替换名单.xlsx", mimeType="application/octet-stream",
                                                          buffer=self.workbook(["姓名"], ["测试甲"])))
            page.wait_for_selector("#propose-edit:enabled")
            self.assertEqual("students", page.input_value("#template-inputs select"))
            page.fill("#edit-message", request)
            page.click("#propose-edit")
            page.wait_for_selector("#edit-clarify")
            self.assertEqual("发送补充", page.inner_text("#propose-edit"))
            self.assertEqual("", page.input_value("#edit-message"))
            self.assertFalse(page.is_visible("#edit-proposal"))
            self.assertEqual(2, page.locator("#edit-log li").count())
            self.assertTrue(page.evaluate("document.activeElement.id === 'edit-message'"))
            self.assertLess(page.locator("#edit-log").bounding_box()["y"], page.locator("#edit-message").bounding_box()["y"])
            self.assertIn(request, page.inner_text("#edit-log"))
            page.fill("#edit-message", answer)
            page.press("#edit-message", "Control+Enter")
            page.wait_for_selector("#edit-log .assistant:nth-child(4)")
            page.reload()
            page.wait_for_selector("#edit-clarify")
            self.assertIn(answer, page.inner_text("#edit-log"))
            self.assertEqual("students", page.input_value("#template-inputs select"))
            page.fill("#edit-message", "也跳过")
            page.click("#propose-edit")
            page.wait_for_selector("#confirm-edit:visible")
            self.assertFalse(page.is_visible("#edit-clarify"))
            context = json.loads(model.call_args.args[-1])
            self.assertEqual("template", context["import_mode"])
            self.assertEqual(["students"], context["template_aliases"])
            self.assertEqual(["姓名"], context["input_schema"]["students"]["columns"])
            self.assertEqual([request, answer], [e["request"] for e in context["edit_history"]])
            self.assertNotIn("missing-original.xlsx", model.call_args.args[-1])
            self.assertEqual("也跳过", context["request"])
            page.click("#confirm-edit")
            page.wait_for_selector("#sync:enabled")
            self.assertEqual(3, page.locator("#edit-log .user").count())
            new_id = self.call("sync", session=sid)["id"]
            self.assertNotEqual(9, new_id)
            published = task_library.read_task(new_id)
            self.assertEqual({"students":"替换名单.xlsx"}, published["v2Workflow"]["inputs"])
            self.assertNotIn("missing-original.xlsx", json.dumps(published))
            self.assertEqual(code, published["v2Workflow"]["steps"][1]["value_js"])
            self.assertEqual(original, task_library.read_task(9))
            page.click("#undo-edit")
            page.wait_for_selector("#template-inputs select")
            self.assertTrue(page.is_disabled("#replay"))
            self.assertEqual(0, page.locator("#edit-log .user").count())
            self.assertFalse(errors)

    def test_template_multitable_and_cancel_followup(self):
        original = dict(compile_generic_workflow(dict(self.spec, inputs={"原表":"a.xlsx", "second":"b.xlsx"})), id=8)
        self.write(original)
        with self.assertRaises(HTTPError):
            self.call("import", id=8, mode="invalid")
        self.assertEqual({"原表":"a.xlsx","second":"b.xlsx"}, self.call("import", id=8)["state"]["attached_inputs"])
        sid = self.call("import", id=8, mode="template")["session"]
        selected = {"原表":self.upload("first.csv", b"item\nfirst")["filename"]}
        with patch.object(server, "resolve_model_config", return_value=("custom","dummy","fixture")), \
                patch.object(generic_agent,"ask_json",return_value=dict(questions="如何处理同名？")) as model:
            with self.assertRaises(HTTPError):
                self.call("editor/propose", session=sid, message="修改", attached_inputs=selected)
            model.assert_not_called()
            selected["second"] = self.upload("second.csv", b"item\nsecond")["filename"]
            state = self.call("editor/propose", session=sid, message="修改", attached_inputs=selected)
            pending = state["pending_edit"]
            self.assertEqual(["如何处理同名？"], pending["questions"])
            self.assertEqual(selected, pending["attached_inputs"])
            with self.assertRaises(HTTPError):
                self.call("editor/apply", session=sid, proposal_id=pending["proposal_id"])
            state = self.call("editor/discard", session=sid, proposal_id=pending["proposal_id"])
            self.assertFalse(state["edit_messages"] or state["pending_edit"] or state["attached_inputs"])
            self.assertTrue(state["result"]["template_slots"])
            self.assertEqual(original, task_library.read_task(8))

    def test_desktop_first_excel_with_parent_pipe_open(self):
        # A server running in this test process has already imported openpyxl.
        # Start a fresh interpreter with the same parent pipe as Electron.
        name = "桌面输入.xlsx"
        body = dict(filename=name, content_base64=base64.b64encode(
            self.workbook(["编号", "金额"], ["001", 10])).decode())
        with tempfile.TemporaryDirectory(dir=data) as folder:
            env = dict(os.environ, EASYSPIDER_DATA_DIR=folder,
                       EASYSPIDER_STUDIO_DATA=str(Path(folder) / "Data" / "ai_studio"))
            with subprocess.Popen([sys.executable, "-X", "utf8", "-B", "-u", "server.py",
                                   "--port", "0", "--desktop"], cwd=STUDIO, env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
                deadline = threading.Timer(45, child.kill)
                deadline.start()
                try:
                    ready = child.stdout.readline().decode().strip()
                    self.assertRegex(ready, r"^STUDIO_READY [0-9]+$")
                    url = f"http://127.0.0.1:{ready.split()[1]}/api/inputs"
                    request = Request(url + "/upload", json.dumps(body).encode(),
                                      {"Content-Type": "application/json"})
                    client = build_opener(ProxyHandler({}))
                    with client.open(request, timeout=12) as response:
                        self.assertEqual(1, json.load(response)["row_count"])
                    with client.open(url, timeout=12) as response:
                        files = json.load(response)["files"]
                        self.assertEqual([name], [item["filename"] for item in files])
                        self.assertEqual(["编号", "金额"], files[0]["columns"])
                    child.stdin.close()
                    self.assertEqual(0, child.wait(timeout=8))
                finally:
                    deadline.cancel()
                    if child.poll() is None:
                        child.kill()

    def test_workbook_collision_and_edit_boundaries(self):
        from maintenance.editing import apply_plan
        first = self.upload("original.xlsx", self.workbook(["列"], ["原始值"]))
        with self.assertRaises(HTTPError):
            self.upload("original.xlsx", b"not a workbook")
        self.assertFalse((server.INPUTS_DIR / "original_2.xlsx").exists())
        self.assertEqual("原始值", server.read_inputs({"old":first["filename"]})["old"][0]["列"])
        source = compile_generic_workflow(dict(self.spec, inputs={"old":first["filename"]}))
        with self.assertRaises(ValueError):
            apply_plan(source, {"global_changes":{"inputs":{"other":"original.xlsx"}}}, None)
        with self.assertRaises(ValueError):
            apply_plan(source, {"attach_only":True}, None, added_inputs={"other":"more.csv"}, repair=True)
        with self.assertRaises(ValueError):
            apply_plan(source, {"attach_only":True}, None, added_inputs={"old":"more.csv"})

    def test_manual_round_trip(self):
        self.assertEqual({2, 4}, {i["id"] for i in self.call("library")["items"]})
        for invalid in (6, 1, True, "../2"):
            with self.assertRaises(HTTPError):
                self.call("import", id=invalid)
        response = self.call("import", id=4)
        sid = response["session"]
        self.assertFalse(response["state"]["advanced"]["auto_sync"])
        self.assertEqual([0, 1, 3], [n["option"] for n in response["state"]["result"]["task"]["graph"]])
        with self.assertRaises(HTTPError):
            self.call("sync", session=sid, version=99)
        for _ in range(2):
            self.assertEqual(7, self.call("sync", session=sid, version=1)["id"])
        self.assertEqual(self.native, task_library.read_task(4))
        self.assertEqual(7, self.call("import", id=7)["state"]["result"]["source_id"])
        self.assertEqual(3, len(self.call("library")["items"]))

    def test_edit_and_undo(self):
        self.call("advanced", **{"global": True}, advanced={"auto_sync": True})
        self.assertTrue(self.call("config")["global_options"]["auto_sync"])
        self.assertFalse(self.call("config")["advanced_defaults"]["auto_sync"])
        sid = self.call("import", id=4)["session"]
        candidate = compile_generic_workflow(dict(self.spec, task_name="新版本"))
        proposal = dict(candidate_task=candidate, summary="重命名", operations=[{"op":"rename"}])
        with patch.object(server, "resolve_model_config", return_value=("","","")), \
             patch.object(server, "revise", return_value=proposal):
            state = self.call("editor/propose", session=sid, version=1, message="改名")
        self.assertFalse((self.tasks / "7.json").exists())
        state = self.call("editor/apply", session=sid, version=1, proposal_id=state["pending_edit"]["proposal_id"])
        self.assertEqual(7, state["result"]["synced_id"])
        self.assertEqual("新版本", task_library.read_task(7)["name"])
        self.assertEqual(self.native, task_library.read_task(4))
        self.assertEqual("本地文章", self.call("editor/undo", session=sid)["result"]["task"]["name"])
        self.assertEqual(3, len(self.call("library")["items"]))

    def test_generate_auto(self):
        plan = dict(task_name="样例流程", needs_clarification=False, start_url=self.url, fields=["title"])
        with patch.object(server, "resolve_model_config", return_value=("","","")), \
             patch.object(server, "make_plan", return_value=plan), \
             patch.object(server, "explore", return_value={"task":compile_generic_workflow(self.spec)}):
            sid = self.call("plan", message="查看样例", advanced={"auto_sync": True})["session"]
            self.call("run", session=sid)
            for _ in range(80):
                state = self.call("state?session=" + sid)
                if state["status"] != "running":
                    break
                time.sleep(.05)
        self.assertEqual("preview", state["status"], state.get("error"))
        self.assertEqual(7, state["result"]["synced_id"])

    def test_exploration_progress(self):
        plan = dict(task_name="测试搜索", needs_clarification=False, start_url=self.url, fields=["title"])
        answers = [
            dict(action="inspect_xpath", xpath="//button", fallback_xpaths=["//*[@id='go']", "//h1"]),
            dict(action="inspect_xpath", xpath="//article"),
            dict(action="click", xpath="//missing"),
            dict(action="input", xpath="//input", value="private test input"),
            dict(action="click", xpath="//button"),
            dict(action="evaluate", code="return 'private script result';"),
            dict(action="inspect_xpath", xpath="//h1"),
            dict(action="finish", workflow=self.spec),
        ]
        with patch.dict(os.environ, AI_RPA_HEADLESS="1"), \
                patch.object(server, "resolve_model_config", return_value=("custom", "dummy", "fixture")), \
                patch.object(server, "make_plan", return_value=plan), \
                patch.object(generic_agent, "ask_json", side_effect=answers):
            sid = self.call("plan", message="查看标题", advanced={"use_profile": False})["session"]
            self.call("run", session=sid)
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                state = self.call("state?session=" + sid)
                if state["status"] != "running":
                    break
                time.sleep(.12)
        self.assertEqual("preview", state["status"], state.get("error"))
        history = "\n".join(state["events"])
        for phrase in ("「Go」按钮", "2 种查找方式，其中 1 种", "没有找到匹配", "正在重新分析",
                       "已填写「Search」", "已点击「Go」", "流程已生成"):
            self.assertIn(phrase, history)
        for internal in ("private", "trace.jsonl", "DOM", "inspect_xpath", "XPath", "//missing", "snapshot@"):
            self.assertNotIn(internal, history)
        trace = Path(state["result"]["trace_file"]).read_text(encoding="utf-8")
        self.assertIn("inspect_xpath", trace)
        self.assertIn("dom_chars", trace)

    def test_progress_follow_and_pause(self):
        from playwright.sync_api import sync_playwright
        sid = self.call("import", id=4)["session"]
        state = server.SESSIONS[sid]
        result = state.pop("result")
        events = [f"第 {i} 项，找到了 3 个链接。" for i in range(30)]
        state.update(status="running", activity="正在检查下一页…", events=events)
        with sync_playwright() as pw, pw.chromium.launch(
                executable_path=str(server.CHROME_DIR / "chrome.exe"), headless=True) as browser:
            page = browser.new_page(viewport={"width":1150, "height":680})
            page.set_default_timeout(6500)
            page.add_init_script(f"sessionStorage.setItem('ai_rpa_session', '{sid}')")
            page.goto(self.base)
            page.wait_for_selector("#events li:nth-child(30)")
            bottom = "document.scrollingElement.scrollHeight - innerHeight - scrollY <= 2"
            def append(message):
                events.append(message)
                page.wait_for_function("msg => document.querySelector('#events li:last-child')?.textContent === msg",
                                       arg=message)
            self.assertTrue(page.evaluate(bottom))
            self.assertIn("正在检查下一页", page.inner_text("#status"))
            append("已滚动页面。")
            self.assertTrue(page.evaluate(bottom))
            self.assertFalse(page.is_visible("#progress-latest"))
            page.mouse.move(650, 380)
            page.mouse.wheel(0, -320)
            page.wait_for_selector("#progress-latest")
            position = page.evaluate("scrollY")
            page.evaluate("getSelection().selectAllChildren(document.querySelector('#events li:nth-child(13)'))")
            append("检测到下一页。")
            self.assertEqual(position, page.evaluate("scrollY"))
            self.assertEqual(events[12], page.evaluate("getSelection().toString()"))
            self.assertIn("新进展", page.inner_text("#progress-latest"))
            page.click("#progress-latest")
            self.assertTrue(page.evaluate(bottom))
            state.update(status="awaiting_login")
            append("需要登录。")
            self.assertTrue(page.is_visible("#login-complete"))
            self.assertTrue(page.evaluate(bottom))
            state.update(status="running")
            append("已登录。")
            self.assertTrue(page.evaluate(bottom))
            page.evaluate("scrollTo(0,0)")
            page.wait_for_selector("#progress-latest")
            page.evaluate("scrollTo(0,document.scrollingElement.scrollHeight)")
            append("已检查标题。")
            self.assertTrue(page.evaluate(bottom))
            page.evaluate("scrollBy(0,-500)")
            page.wait_for_selector("#progress-latest")
            position = page.evaluate("scrollY")
            # Finishing the optional automatic replay must not remove the history under the reader.
            with patch.object(server, "run_task", return_value=dict(ok=True, rows=[{"title":"sample"}])), \
                    patch.object(server, "evaluate_replay_success", return_value={"passed": True}), \
                    page.expect_response(self.base + "/api/replay"):
                state.update(status="preview", result=result, auto_replay_pending=True)
            page.wait_for_selector("#replay:enabled")
            self.assertTrue(page.is_visible("#result-card"))
            self.assertTrue(page.is_visible("#events"))
            self.assertEqual(position, page.evaluate("scrollY"))
            self.assertIn("查看生成结果", page.inner_text("#progress-latest"))
            page.click("#progress-latest")
            self.assertLess(page.locator("#result-card").bounding_box()["y"], 100)
            self.assertFalse(page.is_visible("#progress-latest"))
            page.click("#new-task")
            self.assertFalse(page.is_visible("#progress-card"))
            self.assertFalse(page.is_visible("#progress-latest"))

    def test_long_plan_and_exploration_end(self):
        from playwright.sync_api import sync_playwright
        plan = dict(task_name="查看标题", needs_clarification=False, start_url=self.url,
                    fields=["title"], steps=[f"检查第 {n} 页的标题" for n in range(18)])
        def generate(request, plan, provider, key, model, progress, **kwargs):
            for i in range(18):
                progress(f"已检查第 {i + 1} 页。")
            return {"task": compile_generic_workflow(self.spec)}

        with patch.object(server, "resolve_model_config", return_value=("custom", "dummy", "fixture")), \
                patch.object(server, "make_plan", return_value=plan), \
                patch.object(server, "explore", side_effect=generate) as explore, \
                sync_playwright() as pw, pw.chromium.launch(
                    executable_path=str(server.CHROME_DIR / "chrome.exe"), headless=True) as browser:
            page = browser.new_page(viewport={"width":780, "height":620})
            page.set_default_timeout(6000)
            page.goto(self.base)
            def send(text):
                page.fill("#chat-input", text)
                page.click("#send")
                page.wait_for_selector("#run:enabled")
            send("查看标题")
            chat = page.locator("#chat-log")
            at_bottom = "el => el.scrollHeight - el.scrollTop - el.clientHeight <= 2"
            self.assertTrue(chat.evaluate(at_bottom))
            chat.evaluate("el => el.scrollTop = 80")
            page.wait_for_selector("#chat-latest")
            send("先查看第一页")
            self.assertEqual(80, chat.evaluate("el => el.scrollTop"))
            page.click("#chat-latest")
            self.assertTrue(chat.evaluate(at_bottom))
            page.evaluate("scrollTo(0, document.scrollingElement.scrollHeight)")
            page.click("#run")
            page.wait_for_selector("#result-card")
            self.assertLess(page.locator("#result-card").bounding_box()["y"], 100)
            self.assertFalse(page.is_visible("#progress-latest"))
            page.click("#menu")
            page.click("#new-task")
            explore.side_effect = RuntimeError("完整DOM探索达到模型决策预算；探索记录：trace.jsonl")
            send("再次查看标题")
            page.evaluate("scrollTo(0, document.scrollingElement.scrollHeight)")
            page.click("#run")
            page.wait_for_selector('#status[data-state="error"]')
            self.assertIn("生成轮数上限", page.inner_text("#status"))
            self.assertNotIn("trace.jsonl", page.inner_text("#progress-card"))
            self.assertEqual(1, page.locator("#events li").count())
            page.click("#progress-details summary")
            self.assertIn("trace.jsonl", page.inner_text("#progress-error"))

    def test_native_loop_and_unsupported_task(self):
        graph = self.native["graph"]
        graph[0]["sequence"] = [2,3]
        graph.append(dict(option=8, parameters=dict(loopType=0, xpath="//a", exitCount=4), sequence=[1]))
        graph[1]["parameters"]["params"][0].update(contentType=1, relativeXPath="/span", relative=True)
        self.write(self.native)
        result = self.call("import", id=4)["state"]["result"]
        _, _, loop, extract = result["task"]["graph"]
        self.assertEqual("//a", loop["parameters"]["xpath"])
        col = extract["parameters"]["params"][0]
        self.assertEqual((True,1,"/span"), (col["relative"],col["contentType"],col["relativeXPath"]))
        graph.append(dict(option=5, parameters=dict(codeMode=5, code="unsafe")))
        graph[0]["sequence"].append(4)
        self.write(self.native)
        item = next(t for t in self.call("library")["items"] if t["id"] == 4)
        self.assertIn("节点 4", item["issue"])
        with self.assertRaises(HTTPError):
            self.call("import", id=4)

    def test_profile_and_option_isolation(self):
        conf = data / "config.json"
        self.addCleanup(conf.unlink, missing_ok=True)
        conf.write_text(json.dumps({"user_data_folder":"./browser-test"}))
        self.call("advanced", **{"global": True}, advanced=dict(auto_sync=True))
        response = self.call("import", id=2, advanced={"auto_sync":False})
        self.assertEqual("browser-test", response["state"]["result"]["profile_relative_source"])
        self.assertFalse(response["state"]["advanced"]["auto_sync"])
        self.assertTrue(self.call("config")["global_options"]["auto_sync"])
        with self.assertRaises(HTTPError):
            self.call("advanced", **{"global":True}, advanced=dict(api_key="must-not-save"))
        self.assertNotIn("api_key", server.OPTIONS_FILE.read_text())
        self.assertEqual(2,len(self.call("library")["items"]))

    def test_concurrent_publish_and_stale_graph(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(task_library.publish, [self.original] * 4))
        self.assertEqual([7,8,9,10], sorted(ids))
        self.original["graph"][-1]["parameters"]["params"][0]["relativeXPath"] = "//h2"
        self.write(self.original)
        with self.assertRaises(HTTPError):
            self.call("import", id=2)
        self.assertEqual(self.original,task_library.read_task(2))

    def test_sync_waits_for_successful_replay(self):
        response = self.call("import", id=2, advanced={"auto_sync":True, "auto_repair":False})
        sid = response["session"]
        with patch.object(server, "run_task", return_value={"ok":True,"rows":[{"title":"A"}]}), \
             patch.object(server, "evaluate_replay_success", return_value={"passed":True}):
            self.call("replay", session=sid)
        self.assertFalse((self.tasks / "7.json").exists(), "Replaying an unedited import should not publish")
        session = server.SESSIONS[sid]
        server.commit_edit(session, compile_generic_workflow(self.spec), "edit")
        session["auto_replay_pending"] = True
        server.maybe_sync(session)
        self.assertFalse((self.tasks / "7.json").exists())
        with patch.object(server, "run_task", return_value={"ok":False,"rows":[]}), \
             patch.object(server, "evaluate_replay_success", return_value={"passed":False}):
            self.call("replay", session=sid, automatic=True)
        self.assertFalse((self.tasks / "7.json").exists())
        with patch.object(server, "run_task", return_value={"ok":True,"rows":[{"title":"A"}]}), \
             patch.object(server, "evaluate_replay_success", return_value={"passed":True}):
            state = self.call("replay", session=sid)["state"]
        self.assertEqual(7,state["result"]["synced_id"])

    def test_manual_and_auto_repair_use_task_limits(self):
        options = dict(auto_repair=True, max_rounds=4, repair_timeout=1030, reexplore_steps=5,
                       max_reexplorations=0, allow_reexploration=False, exploration_policy="observe")
        sid = self.call("import", id=2, advanced=options)["session"]
        with patch.object(server, "run_task", return_value=dict(ok=False, rows=[], errors=["提交结果不明"])), \
             patch.object(server, "resolve_model_config", return_value=("custom","dummy","fixture")), \
             patch.object(server, "run_configured_repair", wraps=server.run_configured_repair) as repair:
            for path in ("replay", "repair"):
                response = self.call(path, session=sid)
                self.assertIn("人工", response["repair"]["stop_reason"])
                self.assertEqual(0, response["repair"]["exploration_count"])
                self.assertEqual(1030, repair.call_args.kwargs["timeout"])
                for name in options.keys() - {"auto_repair", "repair_timeout"}:
                    self.assertEqual(options[name], repair.call_args.kwargs[name])
            self.assertEqual(2, repair.call_count)
        self.assertEqual(self.original, task_library.read_task(2))

    def test_replay_import(self):
        task = self.call("import", id=4)["state"]["result"]["task"]
        result = server.run_task(task, headless=True, timeout=60)
        self.assertTrue(result["ok"], str(result.get("errors"))[:300])
        self.assertEqual("Studio sample", result["rows"][0]["title"])

    def test_replay_failure_feedback_and_retry(self):
        from playwright.sync_api import sync_playwright
        sid = self.call("import", id=2, advanced={"auto_repair":False})["session"]
        # Expire before Python can initialize. Reuse the real timeout report in the UI.
        expired = server.run_task(self.original, headless=True, timeout=0)
        self.assertTrue(expired["timed_out"])
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(server.CHROME_DIR / "chrome.exe"), headless=True)
            try:
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.on("dialog", lambda d: d.accept())
                page.add_init_script(f"sessionStorage.setItem('ai_rpa_session', '{sid}')")
                page.goto(self.base)
                for report, expected in [
                    (expired, "启动超时"),
                    (dict(expired, executor_started=True, timeout_seconds=180), "180 秒"),
                    (dict(ok=False, rows=[], errors=["Workflow condition failed"],
                          failure_snapshot={"title":"安全验证码-独立验证"}), "人工验证"),
                    (dict(ok=True, rows=[], errors=[]), "rows_extracted=0"),
                    (RuntimeError("无法启动测试进程"), "无法启动测试进程"),
                ]:
                    with patch.object(server, "run_task", side_effect=[report]):
                        with page.expect_response(self.base + "/api/replay"):
                            page.click("#replay")
                        page.wait_for_selector("#replay:enabled")
                    self.assertIn(expected, page.inner_text("#error"))
                    if expected != "rows_extracted=0":
                        self.assertNotIn("rows_extracted", page.inner_text("#error"))
                    self.assertNotIn("正在隔离回放", page.inner_text("#verification"))
                    self.assertEqual("执行隔离回放", page.inner_text("#replay"))
                    for key in ("save", "sync", "propose-edit", "task-options"):
                        self.assertTrue(page.is_enabled("#" + key))
                self.assertTrue(self.call("save", session=sid)["file"])
            finally:
                browser.close()

    def test_profile_management(self):
        profile_id = self.call("profiles/create", name="测试资料")["profile_id"]
        def item():
            return next(p for p in self.call("profiles")["profiles"] if p["id"] == profile_id)
        options = {"use_profile":True,"profile_id":profile_id}
        folder = data / item()["easyspider_relative_path"]
        self.assertTrue(folder.is_dir())
        (folder / 'sample.txt').write_text('sample',encoding='utf-8')
        with patch.object(auth, "_save_labels", side_effect=OSError("写入失败")):
            with self.assertRaises(OSError):
                auth.change_profile("rename", profile_id, "失败的改名")
        self.assertTrue((folder / "sample.txt").is_file())
        self.assertEqual("测试资料", item()["name"])
        self.call("profiles/rename", profile_id=profile_id, name="资料 A", description="用来测试\n第二行")
        self.assertEqual("资料 A",item()["name"])
        self.assertEqual("用来测试\n第二行",item()["description"])
        self.assertFalse(folder.exists())
        folder = data / item()["easyspider_relative_path"]
        self.assertEqual("资料 A",folder.name)
        self.assertEqual('sample',(folder/'sample.txt').read_text(encoding='utf-8'))
        for invalid in ("../other","A/B","NUL","bad."):
            with self.assertRaises(HTTPError):
                self.call("profiles/rename", profile_id=profile_id,name=invalid)
        with self.assertRaises(HTTPError):
            self.call("profiles/rename", profile_id=profile_id,name="A", description="X"*501)
        for key in ("../config.json", "", "invalid"):
            with self.assertRaises(HTTPError):
                self.call("profiles/delete",profile_id=key,confirm=True)
        desktop = next(p for p in self.call("profiles")["profiles"] if p["source"] == "EasySpider")
        with self.assertRaises(HTTPError):
            self.call("profiles/delete",profile_id=desktop["id"],confirm=True)
        with self.assertRaises(HTTPError):
            self.call("profiles/delete",profile_id=profile_id)
        gate = auth.LoginGate(self.url, None, None, options=options)
        gate.acquire()
        try:
            self.assertEqual(folder,gate.profile_dir)
            with self.assertRaises(HTTPError):
                self.call("profiles/rename", profile_id=profile_id, name="使用中改名")
            with self.assertRaises(HTTPError):
                self.call("profiles/delete",profile_id=profile_id,confirm=True)
        finally:
            gate.release()
        with patch.object(auth.subprocess,"Popen") as launch:
            proc = launch.return_value
            proc.poll.return_value = None
            proc.pid = 100
            opened = self.call("browser/open",profile_id=profile_id,url=self.url)
            self.assertEqual(str(folder),opened["profile_dir"])
            self.assertIn("--user-data-dir=" + str(folder),launch.call_args.args[0])
            self.assertEqual(self.url,launch.call_args.args[0][-1])
            with self.assertRaises(HTTPError):
                self.call("profiles/delete",profile_id=profile_id,confirm=True)
            with patch.object(auth, "_terminate_browser_process",side_effect=lambda p: setattr(p.poll,"return_value",0)):
                self.call("browser/close",profile_id=profile_id)
        self.call("advanced",**{"global":True},advanced=options)
        with self.assertRaises(HTTPError):
            self.call("profiles/delete",profile_id=profile_id,confirm=True)
        self.call("advanced",**{"global":True},advanced={"use_profile":False})
        self.call("profiles/delete",profile_id=profile_id,confirm=True)
        self.assertFalse(folder.exists())
        self.assertTrue((server.ROOT / "deleted_profiles" / folder.name).is_dir())
        with self.assertRaises(HTTPError):
            self.call("import",id=4,advanced=options)

    def test_task_profile_and_temporary_replay(self):
        key = self.call("profiles/create",name="回放测试")["profile_id"]
        options = {"profile_id":key, "use_profile":True, "auto_repair":False}
        self.call("advanced",**{"global":True},advanced=options)
        response = self.call("import",id=4)
        sid = response["session"]
        path = response["state"]["result"]["profile_dir"]
        self.assertTrue(Path(path).is_relative_to(auth.PROFILE_ROOT))
        with patch.object(server, "run_task", return_value={"ok":True,"rows":[{"title":"A"}]}) as runner, \
             patch.object(server, "evaluate_replay_success", return_value={"passed":True}):
            self.call("replay",session=sid)
            self.assertEqual(path,runner.call_args.kwargs["profile"])
            options["use_profile"] = False
            changed = self.call("advanced",session=sid,advanced=options)
            self.assertEqual("",changed["state"]["result"]["profile_dir"])
            self.assertIsNone(changed["state"]["result"]["replay"])
            self.assertTrue(self.call("config")["global_options"]["use_profile"])
            self.call("replay",session=sid)
            self.assertIsNone(runner.call_args.kwargs["profile"])
        gate = auth.LoginGate(self.url,None,None,options=options)
        gate.acquire()
        self.assertIsNone(gate.profile_dir)
        gate.release()

    def test_profile_rename_preserves_task_and_default_selection(self):
        key = self.call("profiles/create",name="选择测试",description="示例")["profile_id"]
        self.call("advanced",**{"global":True},advanced={"profile_id":key})
        sid = self.call("import",id=4)["session"]
        self.call("profiles/rename",profile_id=key,name="新名称")
        self.assertEqual(key,self.call("config")["global_options"]["profile_id"])
        state = self.call("state?session=" + sid)
        self.assertEqual("新名称", Path(state["result"]["profile_dir"]).name)
        self.assertEqual("新名称",auth.resolve_profile(state["advanced"],self.url).name)
        self.assertEqual("示例",next(p["description"] for p in self.call("profiles")["profiles"] if p["id"]==key))

    def test_ui(self):
        from playwright.sync_api import sync_playwright
        images = os.environ.get("STUDIO_TEST_IMAGES")
        with patch.object(auth, "PROFILE_ROOT", server.ROOT / "ui_profiles"), sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(server.CHROME_DIR / "chrome.exe"), headless=True)
            page = browser.new_page(viewport={"width":1240,"height":800})
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            try:
                page.goto(self.base)
                page.wait_for_function("document.querySelector('#import-task').disabled === false")
                if images:
                    page.screenshot(path=images + "/home.png")
                    page.set_viewport_size({"width":390,"height":740})
                    page.screenshot(path=images + "/narrow.png")
                    page.set_viewport_size({"width":1240,"height":800})
                for i in range(10):
                    self.call("profiles/create",name=f"分页{i:02d}")
                page.click("#toggle-profile-browser")
                page.wait_for_selector(".profile-row")
                self.assertEqual(10,page.locator(".profile-row").count())
                self.assertTrue(page.is_disabled("#profile-prev"))
                page.click("#profile-next")
                self.assertTrue(page.is_disabled("#profile-next"))
                self.assertEqual(1, page.locator(".profile-row").count())
                target = page.locator(".profile-row").filter(has_text="分页09")
                target.locator("input").check()
                page.click("#profile-prev")
                page.click("#profile-next")
                self.assertTrue(target.locator("input").is_checked())
                target.locator(".remove-profile").click()
                self.assertEqual("分页09", page.inner_text("#delete-profile-name"))
                self.assertIn("分页09", page.inner_text("#delete-profile-path"))
                page.click("#cancel-profile-delete")
                self.assertTrue(target.is_visible())
                target.locator(".remove-profile").click()
                page.click("#confirm-profile-delete")
                target.wait_for(state="detached")
                self.assertEqual(10, page.locator(".profile-row").count())
                self.assertTrue(page.is_disabled("#profile-prev") and page.is_disabled("#profile-next"))
                self.assertTrue(page.locator(".profile-row").first.locator("input").is_checked())
                self.assertTrue(page.locator(".profile-row").first.locator(".remove-profile").is_disabled())
                page.click("#create-profile")
                page.fill("#profile-name","网页测试")
                page.fill("#profile-description","浏览器测试说明")
                page.click("#save-profile")
                row = page.locator(".profile-row").filter(has_text="网页测试")
                row.wait_for()
                profile_id = row.locator("input").input_value()
                self.assertTrue(row.locator("input").is_checked())
                row.locator(".edit-profile").click()
                self.assertEqual("浏览器测试说明",page.input_value("#profile-description"))
                page.fill("#profile-description","测试工作台登录和表格填写")
                page.fill("#profile-name","个人测试")
                page.click("#save-profile")
                row = page.locator(".profile-row").filter(has_text="个人测试")
                row.wait_for()
                self.assertIn("测试工作台登录和表格填写",row.inner_text())
                self.assertEqual(profile_id,row.locator("input").input_value())
                self.assertTrue(row.locator("input").is_checked())
                if images:
                    page.screenshot(path=images + "/profiles.png")
                page.keyboard.press("Escape")
                page.click("#global-options")
                page.wait_for_selector("#advanced-dialog[open]")
                page.select_option("[name=profile_id]",profile_id)
                page.check("[name=auto_sync]")
                self.assertEqual("600",page.input_value("#repair-timeout"))
                page.fill("#repair-timeout","950")
                page.fill("#max-rounds","1")
                self.assertTrue(page.is_disabled("#fault-steps"))
                self.assertIn("不会启动",page.inner_text("#repair-note"))
                page.fill("#max-rounds","4")
                page.check("[name=allow_reexploration]")
                page.fill("#fault-count","0")
                self.assertTrue(page.is_disabled("#fault-steps"))
                page.fill("#fault-count","2")
                page.fill("#fault-steps","7")
                page.select_option("#exploration-policy","observe")
                page.click("#apply-options")
                page.wait_for_selector("#advanced-dialog",state="hidden")
                page.reload()
                page.click("#task-options")
                page.wait_for_selector("#advanced-dialog[open]")
                self.assertTrue(page.is_checked("[name=auto_sync]"))
                self.assertEqual("950",page.input_value("#repair-timeout"))
                self.assertEqual("7",page.input_value("#fault-steps"))
                self.assertEqual("observe",page.input_value("#exploration-policy"))
                page.fill("#repair-timeout","650")
                page.uncheck("[name=allow_reexploration]")
                self.assertTrue(page.is_disabled("#fault-count"))
                self.assertEqual(profile_id,page.input_value("[name=profile_id]"))
                page.uncheck("[name=use_profile]")
                self.assertTrue(page.is_disabled("[name=profile_id]"))
                page.uncheck("[name=auto_sync]")
                page.click("#apply-options")
                os.utime(self.tasks / "4.json",(1600000000,1600000000))
                page.click("#import-task")
                page.wait_for_selector(".library-row")
                for order, expected in [("id-desc",4),("id-asc",2),("modified-desc",2),("modified-asc",4)]:
                    page.select_option("#library-sort",order)
                    self.assertIn(f"#{expected}",page.locator(".library-row").first.inner_text())
                page.fill("#library-search","本地文章")
                page.click(".library-row")
                page.click("#import-confirm")
                page.wait_for_selector("#workflow-card")
                self.assertTrue(page.is_enabled("#sync"))
                self.assertFalse((self.tasks / "7.json").exists())
                if images:
                    page.screenshot(path=images + "/workflow.png")
                self.assertEqual("", page.inner_text("#chat-hint"))
                self.assertFalse(page.is_visible("#chat-input"))
                self.assertTrue(page.is_visible("#edit-message"))
                self.assertTrue(page.is_enabled("#edit-composer #upload-excel"))
                page.click("#workflow-expand")
                page.wait_for_selector("#workflow-large[open]")
                page.click('#workflow-large .wf-node[data-node-id="2"]')
                self.assertTrue(page.is_visible('#workflow-large .wf-selected[data-node-id="2"]'))
                if images:
                    page.screenshot(path=images + "/chart.png")
                viewport = page.locator("#workflow-viewport")
                bounds = viewport.bounding_box()
                x, y = bounds["x"] + 65, bounds["y"] + 95
                page.mouse.move(x,y)
                initial = page.inner_text("#workflow-zoom-value")
                page.mouse.wheel(0,-120)
                page.wait_for_function("initial => document.querySelector('#workflow-zoom-value').textContent !== initial",arg=initial)
                old = viewport.evaluate("el=>[el.scrollLeft,el.scrollTop]")
                page.mouse.down()
                page.mouse.move(x+42,y+50,steps=5)
                page.mouse.up()
                new = viewport.evaluate("el=>[el.scrollLeft,el.scrollTop]")
                self.assertAlmostEqual(42,old[0]-new[0],delta=2)
                self.assertAlmostEqual(50,old[1]-new[1],delta=2)
                page.keyboard.press("Escape")
                page.wait_for_selector("#workflow-large",state="hidden")
                page.wait_for_selector("#workflow-preview .wf-node")
                self.assertTrue(page.is_visible('#workflow-preview .wf-selected[data-node-id="2"]'))
                page.click("#workflow-expand")
                page.click("#workflow-expand")
                page.wait_for_selector("#workflow-large",state="hidden")
                page.click("#sync")
                page.wait_for_function("document.querySelector('#sync').textContent.includes('#7')")
                page.click("#new-task")
                self.assertTrue(page.is_visible("#greeting"))
                page.click("#previous-task")
                page.wait_for_selector("#workflow-card")
                self.assertTrue(page.is_disabled("#sync"))
            finally:
                browser.close()
                self.assertEqual([],errors)


if __name__ == "__main__":
    unittest.main(verbosity=2)
