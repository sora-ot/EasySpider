"""Run with the EasySpider Python environment. Uses disposable data and local pages."""
import json
import os
from pathlib import Path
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
            self.wfile.write(b"<html><body><h1>Studio sample</h1></body></html>")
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
        with build_opener(ProxyHandler({})).open(req, timeout=15) as response:
            return json.load(response)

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

    def test_replay_import(self):
        task = self.call("import", id=4)["state"]["result"]["task"]
        result = server.run_task(task, headless=True, timeout=60)
        self.assertTrue(result["ok"], str(result.get("errors"))[:300])
        self.assertEqual("Studio sample", result["rows"][0]["title"])

    def test_ui(self):
        from playwright.sync_api import sync_playwright
        images = os.environ.get("STUDIO_TEST_IMAGES")
        with sync_playwright() as pw:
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
                page.click("#global-options")
                page.check("[name=auto_sync]")
                page.click("#apply-options")
                page.wait_for_selector("#advanced-dialog",state="hidden")
                page.reload()
                page.click("#task-options")
                self.assertTrue(page.is_checked("[name=auto_sync]"))
                page.uncheck("[name=auto_sync]")
                page.click("#apply-options")
                page.click("#edit-existing")
                page.fill("#library-search","本地文章")
                page.click(".library-row")
                page.click("#import-confirm")
                page.wait_for_selector("#workflow-card")
                self.assertIn("手动同步",page.inner_text("#options-label"))
                if images:
                    page.screenshot(path=images + "/workflow.png")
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
