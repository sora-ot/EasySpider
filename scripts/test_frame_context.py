"""Repeatable Studio / native frame tests. Two local origins, no API or public sites."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ElectronJS/ai_studio"))
sandbox = tempfile.TemporaryDirectory(prefix="frame-test-")
env = patch.dict(os.environ, EASYSPIDER_DATA_DIR=sandbox.name, AI_RPA_HEADLESS="1",
                 EASYSPIDER_STUDIO_DATA=str(Path(sandbox.name) / "studio"))
env.start()
from browser_backend import webdriver, FrameError, in_document, normalize_path
from exploration_actions import execute_action, normalize_action
from exploration_memory import ExplorationMemory
from frame_observation import FrameObservation
from full_dom import capture_with_prune
from generic_workflow import compile_generic_workflow
from generic_runtime import run_task
from project_paths import CHROME_DIR
import task_library


def tearDownModule():
    env.stop()
    sandbox.cleanup()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/delayed-child":
            threading.Event().wait(2.5)
        pages = {
            "/mixed": f"""<h1>主页面</h1><button>展开</button><x-panel id="panel" data-testid="box"></x-panel>
                <script>document.querySelector('x-panel').attachShadow({{mode:'open'}}).innerHTML=
                '<h2>订单面板</h2><iframe title="明细页" name="report" src="{cross}/orders"></iframe>'</script>
                <iframe name="other" src="/left"></iframe>""",
            "/orders": f"""<h1>外层订单</h1><button>展开</button><iframe name="data" src="{home}/records"></iframe>""",
            "/records": """<h2>明细</h2><button>旁支</button><record-list id="records"></record-list>
                <script>
                  const r=document.querySelector('record-list').attachShadow({mode:'open'});
                  r.innerHTML='<x-details id="list"></x-details>';
                  const s=r.firstChild.attachShadow({mode:'open'});
                  s.innerHTML='<button id="show">展开详情</button><b id="times">0</b><div id="rows"></div>';
                  s.querySelector('button').onclick=()=>{
                    s.querySelector('b').textContent++;
                    s.querySelector('div').innerHTML='<ul><li><em>北区</em></li><li><em>南区</em></li></ul>';
                  }
                </script>""",
            "/slow": f'<h1>Parent</h1><iframe id="late" src="{cross}/delayed-child"></iframe>',
            "/delayed-child": "<h1>Ready</h1>",
            "/": f"""<h1>Main</h1><input id="age">
                <iframe id="same" name="right" title="Right" src="{cross}/right"></iframe>
                <iframe id="same" name="left" title="Left" src="/left"></iframe>
                <iframe id="login" src="/login"></iframe>""",
            "/left": "<h1>Left</h1><input id='age'>",
            "/login": "<p>Restricted</p>",
            "/right": f"""<h1>Right</h1><iframe id="inner" title="Details" src="{home}/detail"></iframe>""",
            "/classic": f"""<frameset cols="50%,50%"><frame name="third" src="/left">
                <frame name="sixth" src="{cross}/right"></frameset>""",
            "/detail": """<title>Item</title><h1>0</h1><input id="age">
                <select><option>A</option><option>B</option></select>
                <button onclick="document.querySelector('h1').textContent++">go</button>
                <ul><li><b>Alpha</b></li><li><b>Beta</b></li></ul>""",
        }
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(pages.get(self.path, "").encode())


LEFT = [{"xpath": "//iframe[@name='left']"}]
RIGHT = [{"xpath": "//iframe[@id='old']", "fallback_xpaths": ["//iframe[@name='right']", "//iframe[@name='left']"]}]
INNER = RIGHT + [{"xpath": "//iframe[@id='oldInner']", "fallback_xpaths": ["//iframe[@title='Details']"]}]


class Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global home, cross
        cls.servers = [ThreadingHTTPServer(("127.0.0.1", 0), Handler) for _ in range(2)]
        home, cross = [f"http://127.0.0.1:{srv.server_port}" for srv in cls.servers]
        for srv in cls.servers:
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        opts = webdriver.ChromeOptions()
        opts.binary_location = os.environ.get("AI_RPA_CHROME_BINARY", str(CHROME_DIR / "chrome.exe"))
        opts.add_argument("--headless=new")
        cls.driver = webdriver.Chrome(options=opts)

    @classmethod
    def tearDownClass(cls):
        cls.driver.quit()
        for srv in cls.servers:
            srv.shutdown()
            srv.server_close()

    def task(self, *steps):
        return compile_generic_workflow(dict(task_name="frames", start_url=home + "/",
            steps=[dict(op="open", url=home + "/"), *steps]))

    def test_observe_and_bind(self):
        d = self.driver
        d.get(home + "/")
        frames = FrameObservation(d, None)
        raw, obs = frames.capture(capture_with_prune(d))
        items = {f["host"].get("title"): f for f in obs["frames"]}
        inner = items["Details"]
        self.assertEqual(inner["parent_id"], items["Right"]["frame_id"])
        self.assertEqual(inner["depth"], 2)
        self.assertEqual(inner["frame_path"][0]["origin"], cross)
        self.assertNotIn("@id='same'", str(inner["frame_path"]))
        self.assertIn("Alpha", inner["html"])
        self.assertNotIn("Restricted", str(raw))
        self.assertEqual(items[None]["status"], "restricted")
        with self.assertRaises(FrameError):
            with frames.enter(items[None]["frame_id"]):
                self.fail()
        fid = inner["frame_id"]
        action = normalize_action(dict(action="inspect_xpath", frame_id=fid, xpath="//li",
                                       fallback_xpaths=["//ul/li", "//h1"]))
        with frames.enter(fid):
            result = execute_action(d, action)
            self.assertIn("Beta", frames.inspect(fid)["html"])
        self.assertEqual(result["count"], 2)
        memory = ExplorationMemory(start_url=home + "/")
        memory.register_snapshot(1, raw)
        self.assertEqual(memory.inspect_snapshot_xpath(1, "//li", frame_id=fid)["count"], 2)
        step = dict(op="loop", frame_id=fid, xpath="//li", steps=[])
        frames.bind([step])
        self.assertEqual(step["frame_path"], inner["frame_path"])
        with self.assertRaises(ValueError):
            frames.bind(dict(frame_id="F999"))
        d.execute_script("let f=document.querySelector('[name=right]'); f.replaceWith(f.cloneNode())")
        with self.assertRaisesRegex(FrameError, "FRAME_CONTEXT_CHANGED"):
            with frames.enter(fid, timeout=3):
                self.fail()
        self.assertEqual(d.execute_script("return location.origin"), home)

    def test_classic_and_budget(self):
        d = self.driver
        d.get(home + "/classic")
        frames = FrameObservation(d, None, budget=60)
        raw, obs = frames.capture(capture_with_prune(d))
        item = next(i for i in obs["frames"] if i.get("depth") == 2)
        self.assertEqual(item["omitted"], "budget")
        self.assertIn("//frame[", item["frame_path"][0]["xpath"])
        with frames.enter(item["frame_id"]):
            self.assertTrue(frames.inspect(item["frame_id"])["truncated"])

    def test_late_restore_and_fail_closed(self):
        d = self.driver
        d.get(home + "/")
        d.execute_script("""setTimeout(()=>{let f=document.createElement('iframe'); f.id='late';
                          f.src='/detail'; document.body.append(f)}, 350)""")
        with in_document(d, [dict(xpath="//iframe[@id='late']", origin=home)]):
            self.assertEqual(d.execute_script("return document.title"), "Item")
            with in_document(d, RIGHT):
                self.assertEqual(d.execute_script("return location.origin"), cross)
            self.assertEqual(d.execute_script("return document.title"), "Item")
        for xpath, kind in [("//iframe", "FRAME_AMBIGUOUS"), ("//h1", "FRAME_CONTEXT_CHANGED"),
                            ("//iframe[@name='left']", "FRAME_CONTEXT_CHANGED")]:
            with self.assertRaisesRegex(FrameError, kind):
                with in_document(d, [dict(xpath=xpath, origin=cross, fallback_xpaths=["//iframe[@name='right']"])]):
                    self.fail()
        self.assertEqual(d.execute_script("return location.origin"), home)
        for bad in ("x", [""], [{"xpath":"//x", "fallback_xpaths": "abc"}], ["//*["], ["//x"]*33):
            with self.assertRaises(ValueError):
                normalize_path(bad)

    def test_zero_match(self):
        memory = ExplorationMemory(start_url=home + "/")
        doc = dict(frame_id="F1", frame_path=LEFT, document_version=1, sha256="old")
        memory.register_snapshot(1, dict(url=home + "/", frames=[doc]))
        memory.record_turn(turn=1, url=home + "/", raw_decision={},
            normalized_action=dict(action="inspect_xpath", frame_id="F1", xpath="//button"),
            ok=True, result={"count": 0})
        spec = dict(start_url=home + "/", steps=[dict(op="click", xpath="//button", frame_path=LEFT)])
        with self.assertRaisesRegex(ValueError, "verified_failed"):
            memory.evaluate_external_workflow(spec)
        applied, _ = memory.apply_draft_patch(dict(op="insert", step=spec["steps"][0]))
        self.assertEqual(applied, 1)
        with self.assertRaisesRegex(ValueError, "verified_failed"):
            memory.build_workflow_from_draft(dict(task_name="click", start_url=home+"/"))
        memory.evaluate_external_workflow(dict(steps=[dict(op="click", xpath="//button", frame_path=RIGHT)]))
        memory.register_snapshot(2, dict(url=home + "/", frames=[dict(doc, document_version=2)]))
        memory.evaluate_external_workflow(spec)

    def test_generation_rejects_miss_then_binds(self):
        import generic_agent
        plan = dict(task_name="Nested", start_url=home + "/", fields=["label"], steps=["Read heading"])
        calls = []
        def model(provider, key, model, system, user):
            ctx = json.loads(user)
            calls.append(ctx)
            frame = next(f for f in ctx["observation"]["frames"] if f.get("depth") == 2)
            fid = frame["frame_id"]
            xp = "//h1"
            if len(calls) == 1:
                return dict(action="inspect_frame", frame_id=fid)
            if len(calls) == 2:
                return dict(action="inspect_xpath", frame_id=fid, xpath="//missing")
            if len(calls) == 4:
                self.assertIn("verified_failed", ctx["last_error"])
                return dict(action="inspect_xpath", frame_id=fid, xpath=xp,
                            fallback_xpaths=["//body/h1", "//li"])
            return dict(action="finish", workflow=dict(task_name="Nested", start_url=home+"/", steps=[
                dict(op="open", url=home+"/"),
                dict(op="extract", fields=[dict(name="label", frame_id=fid,
                     xpath="//missing" if len(calls) == 3 else xp, fallback_xpaths=["//li","//body/h1"])])]))
        with patch.object(generic_agent, "ask_json", side_effect=model):
            result = generic_agent.explore("read heading", plan, "custom", "dummy", "model", lambda _: None,
                                           advanced={"max_actions":5})
        field = result["task"]["v2Workflow"]["steps"][-1]["fields"][0]
        self.assertEqual(len(calls), 5)
        self.assertEqual(field["fallback_xpaths"], ["//body/h1"])
        self.assertNotIn("frame_id", field)
        self.assertEqual(len(field["frame_path"]), 2)

    def test_live_edit(self):
        from maintenance.editing import apply_plan
        task = self.task(dict(op="wait", frame_path=RIGHT, xpath="//h1", timeout=3),
                         dict(op="hover", step_id="target", xpath="//input"))
        change = dict(id="M1", operation="replace", start_step_id="target", end_step_id="target",
                      goal="Hover on detail button", requires_exploration=True)
        def suggest(system, payload):
            view = json.loads(payload)["observation"]
            fid = next(f["frame_id"] for f in view["frames"] if f.get("depth") == 2)
            return dict(replacement_steps=[dict(op="hover", frame_id=fid, xpath="//button",
                fallback_xpaths=["//button[.='go']", "//input"])])
        result = apply_plan(task, dict(modifications=[change]), suggest, headless=True)
        step = result["candidate_task"]["v2Workflow"]["steps"][-1]
        self.assertEqual(len(step["frame_path"]), 2)
        self.assertEqual(step["fallback_xpaths"], ["//button[.='go']"])

    def test_document_scoped_repair(self):
        from workflow_repair import score_candidates
        task = self.task(dict(op="click", xpath="//old", step_id="target", frame_path=INNER))
        update = dict(xpath="//button", fallback_xpaths=["//button[@id='go']", "//a"])
        candidate = dict(id="fix", ops=[dict(op="update", step_id="target", fields=update)])
        for path in (INNER, LEFT, []):
            result = score_candidates(task["v2Workflow"], dict(root_step_id="target"), [candidate],
                                      "<button id='go'>Go</button>", [], snapshot_path=path)[0]
            self.assertTrue(result["admitted"], result["reject_reason"])
            self.assertEqual(result["s_snapshot"], 1 if path == INNER else .75)
            step = result["patched_workflow"]["steps"][1]
            self.assertEqual(step.get("fallback_xpaths", []), ["//button[@id='go']"] if path == INNER else [])

    def test_host_repair_and_javascript_gate(self):
        from workflow_repair import score_candidates
        task = self.task(dict(op="loop", kind="xpath", xpath="//li", step_id="target",
                              frame_path=["//iframe[@id='old']"], steps=[
                                  dict(op="extract", fields=[dict(name="text", xpath=".")])]))
        page = '<iframe id="list" name="list"></iframe><iframe id="other"></iframe>'
        change = dict(frame_path=[dict(xpath="//iframe[@id='list']",
                          fallback_xpaths=["//iframe[@name='list']", "//iframe[@id='other']"])])
        broken = dict(**change, op="extract_rows", columns=["text"],
                      code="return Array.from(document.links).map(o => {'text':o.text});")
        patches = [dict(id=name, ops=[dict(op="update", step_id="target", fields=update)])
                   for name, update in (("invalid", broken), ("minimal", change))]
        ranked = score_candidates(task["v2Workflow"], dict(root_step_id="target"), patches, page, ["text"])
        self.assertEqual(ranked[0]["id"], "minimal")
        self.assertTrue(ranked[0]["admitted"], ranked[0]["reject_reason"])
        path = ranked[0]["patched_workflow"]["steps"][1]["frame_path"]
        self.assertEqual(path[0]["fallback_xpaths"], ["//iframe[@name='list']"])
        self.assertFalse(ranked[1]["admitted"])
        self.assertIn("SyntaxError", ranked[1]["reject_reason"])

    def test_single_document_view(self):
        from preflight.semantic import view
        from maintenance.fault_explorer import restore_prefix
        d = self.driver
        d.get(home + "/")
        d.execute_script("""document.querySelector('input').value="DoNotRead";
                         document.body.insertAdjacentHTML('beforeend','<input type=button value=Expand>')""")
        state = view(d, interactive=False, policy="observe")
        self.assertIn("iframe Right", state["a11y_tree"])
        self.assertIn("Expand", state["a11y_tree"])
        self.assertNotIn("DoNotRead", str(state))
        wf = self.task(dict(op="click", xpath="//button", frame_path=INNER),
                       dict(op="click", step_id="target", xpath="//input"))["v2Workflow"]
        class Restricted:
            stop = ""
        with self.assertRaisesRegex(ValueError, "框架"):
            restore_prefix(Restricted(), wf, "target", {}, "low_risk", lambda: None)

    def mixed(self):
        d = self.driver
        d.get(home + "/mixed")
        frames = FrameObservation(d, "safe_clean")
        raw, obs = frames.capture(capture_with_prune(d))
        inner = next(f for f in obs["frames"] if f["host"].get("id") == "list")
        self.assertEqual(inner["status"], "ready", str(obs["frames"])[:1700])
        self.assertIn("展开详情", inner["html"])
        self.assertEqual([p.get("type", "frame") for p in inner["frame_path"]],
                         ["shadow","frame","frame","shadow","shadow"])
        return frames, inner

    def test_shadow_path(self):
        frames, inner = self.mixed()
        d, fid = self.driver, inner["frame_id"]
        with frames.enter(fid):
            self.assertEqual(d.execute_script("""
                const xp = x => document.evaluate(x,document,null,9,null).singleNodeValue;
                return [xp('//*').id, xp('//button/text()').nodeValue, xp('//button/@id').value,
                        document.evaluate('//*',document,null,7,null).snapshotLength];
            """), ["show", "展开详情", "show", 3])
            result = execute_action(d, normalize_action(dict(action="inspect_xpath", frame_id=fid,
                xpath="//button", fallback_xpaths=["//*[@id='show']"])))
            self.assertTrue(result["fallback_results"][0]["equivalent"])
            self.assertEqual(d.execute_script(
                "return Array.from(document.getElementsByTagName('button'),b=>b.textContent)"), ["展开详情"])
            execute_action(d, normalize_action(dict(action="click", frame_id=fid, xpath="//button")))
            self.assertEqual(d.execute_script("return document.querySelector('b').textContent"), "1")
            self.assertIn("北区", frames.inspect(fid)["html"])
        self.assertEqual(d.execute_script("return document.querySelector('h1').textContent"), "主页面")
        step = dict(op="click", frame_id=fid, xpath="//button")
        frames.bind(step)
        path = step["frame_path"]
        self.assertEqual(normalize_path(normalize_path(path, native=True)), path)
        path[0].update(css="x-panel[obsolete]", fallback_css=["x-panel"])
        with in_document(d, path):
            self.assertEqual(d.frame_resolution[0]["locator_index"], 1)
        with self.assertRaisesRegex(FrameError, "FRAME_AMBIGUOUS"):
            with in_document(d, [dict(type="shadow", css="body *", fallback_css=["x-panel"])]):
                self.fail()
        with frames.enter(inner["parent_id"]):
            d.execute_script("document.querySelector('x-details').replaceWith(document.createElement('x-details'));"
                             "document.querySelector('x-details').id='list';"
                             "document.querySelector('x-details').attachShadow({mode:'open'})")
        with self.assertRaisesRegex(FrameError, "FRAME_CONTEXT_CHANGED"):
            with frames.enter(fid):
                self.fail()

    def test_shadow_native(self):
        frames, inner = self.mixed()
        fid = inner["frame_id"]
        steps = [dict(op="open", url=home+"/mixed"),
                 dict(op="click", frame_id=fid, xpath="//missing", fallback_xpaths=["//button"]),
                 dict(op="wait", frame_id=fid, xpath="//li"),
                 dict(op="loop", frame_id=fid, kind="xpath", xpath="//li", steps=[
                     dict(op="extract", fields=[dict(name="area", xpath=".//em"),
                          dict(name="calls", xpath="//b"), dict(name="main", xpath="//h1", frame_id="MAIN")])])]
        frames.bind(steps)
        task = compile_generic_workflow(dict(start_url=home+"/mixed", task_name="Shadow", steps=steps))
        restored, _ = task_library.convert(task)
        self.assertEqual(restored["graph"], task["graph"])
        out = run_task(task, diagnostic=True, headless=True)
        self.assertTrue(out["ok"], str(out["errors"])[:800])
        self.assertEqual(out["rows"], [dict(area=v, calls="1", main="主页面") for v in ("北区", "南区")])
        self.assertEqual([e.get("matched") for e in out["events"] if e["op"]=="step_probe"], [1,2])

    def test_recursive_budget_and_controls(self):
        from preflight.online import LiveTab
        from preflight.semantic import observe_tree, inspect_control
        from preflight.explorer import _perform, explore_tab
        self.driver.get(home+"/mixed")
        with LiveTab(self.driver) as tab:
            state = observe_tree(tab)
            self.assertIn("展开详情", state["a11y_tree"])
            self.assertEqual([f["depth"] for f in state["frames"]], [0,1,1,2])
            data = next(f for f in state["frames"] if f["name"]=="data")
            full = state["controls"]
            self.assertEqual([c["idx"] for c in full], list(range(1,len(full)+1)))
            target = next(c for c in full if c["name"]=="展开详情")
            self.assertEqual(target["frame_id"], data["frame_id"])
            self.assertIn('id="show"',inspect_control(tab, target)["local_html"])
            with patch("preflight.semantic.TREE_BUDGET", 800):
                def decide(prompt, payload):
                    page=payload["page"]
                    if not payload["history"]:
                        self.assertNotIn("展开详情", page["a11y_tree"])
                        self.assertEqual(page["frames"][-1]["omitted"], "budget")
                        return dict(action="inspect_frame",frame_id=data["frame_id"])
                    if len(payload["history"])==1:
                        return dict(action="click", target_idx=next(c["idx"] for c in page["controls"]
                                                                  if c["name"]=="展开详情"))
                    self.assertIn("北区", page["a11y_tree"])
                    return dict(action="finish")
                result = explore_tab(tab, {}, decide, 4, lambda _:None)
            self.assertEqual(result["steps"], 2)
            with self.assertRaisesRegex(ValueError, "当前观察轮次"):
                inspect_control(tab, target)
            original = FrameObservation(self.driver, "safe_clean")
            _, observed = original.capture(capture_with_prune(self.driver))
            original_inner = next(f for f in observed["frames"] if f["host"].get("id") == "list")
            self.assertNotIn("北区", original_inner["html"])
            self.assertIn('id="times">0', original_inner["html"])
            limited = observe_tree(tab, policy="observe")
            self.assertFalse(any(c["allowed"] for c in limited["controls"]))
            with self.assertRaises(ValueError):
                _perform(tab, limited, dict(action="click", target_idx=1), "observe")
            target = next(c for c in limited["controls"] if c["name"]=="展开详情")
            tab.document(data["frame_id"]).execute_script("location.reload()")
            tab.wait_for_changes(True)
            with self.assertRaises(ValueError):
                inspect_control(tab, target)

    def test_covered_frame_does_not_receive_click(self):
        from preflight.online import LiveTab
        from preflight.semantic import observe_tree
        from preflight.explorer import _perform
        self.driver.get(home+"/mixed")
        with LiveTab(self.driver) as tab:
            tab.execute_script("""
                const cover = document.body.appendChild(document.createElement("div"));
                cover.style.cssText="position:fixed;inset:0;background:white;z-index:30000";
            """)
            state = observe_tree(tab)
            target = next(c for c in state["controls"] if c["name"] == "展开详情")
            with self.assertRaisesRegex(ValueError, "遮挡"):
                _perform(tab, state, dict(action="click", target_idx=target["idx"]))
            self.assertNotIn("北区",observe_tree(tab)["a11y_tree"])

    def test_paginate_long_frame_and_reject_stale_controls(self):
        from preflight.online import LiveTab
        from preflight.semantic import observe_tree, inspect_control
        from preflight.explorer import _perform
        self.driver.get(home+"/mixed")
        with LiveTab(self.driver) as tab:
            fid = next(f["frame_id"] for f in tab.inventory() if f["name"] == "data")
            tab.document(fid).execute_script("""
                document.body.innerHTML = Array.from({length:20},(_,i)=>
                    '<button id="btn'+i+'">商品 '+i+'</button>').join('');
            """)
            seen, offset = [], 0
            for _ in range(20):
                state = observe_tree(tab, focus=fid, budget=850, offset=offset)
                controls = state["controls"]
                self.assertEqual(controls[0]["idx"], 1)
                self.assertEqual(controls[0]["local_idx"], len(seen)+1)
                self.assertIn(f'id="btn{len(seen)}"', inspect_control(tab,controls[0])["local_html"])
                seen.extend(c["name"] for c in controls)
                current = next(f for f in state["frames"] if f["frame_id"] == fid)
                if "next_offset" not in current:
                    break
                offset = current["next_offset"]
                _perform(tab, state, dict(action="inspect_frame",frame_id=fid,offset=offset))
                with self.assertRaises(ValueError):
                    _perform(tab, state, dict(action="inspect_frame",frame_id=fid,offset=offset+1))
            self.assertEqual(seen, [f"商品 {i}" for i in range(20)])

    def test_shadow_fault_interactive(self):
        from maintenance.fault_explorer import explore_fault
        _, inner = self.mixed()
        path = inner["frame_path"]
        wf = dict(start_url=home+"/mixed", steps=[
            dict(op="open", step_id="s1", url=home+"/mixed"),
            dict(op="extract", step_id="s2", fields=[dict(name="area", xpath="//li", frame_path=path)])])

        def ask(prompt, content):
            payload = json.loads(content)
            if "page" not in payload:
                return dict(summary="展开后看到区域", evidence_ids=["E3"])
            page = payload["page"]
            turn = len(payload["history"])
            if turn == 0:
                self.assertNotIn("展开详情",page["a11y_tree"])
                return dict(action="inspect_frame",frame_id=payload["goal"]["observed_frame_id"])
            target = next(c for c in page["controls"] if c["name"]=="展开详情")
            if turn in (1,2):
                return dict(action="inspect_control" if turn==1 else "click",target_idx=target["idx"])
            self.assertIn("北区", page["a11y_tree"])
            return dict(action="finish")

        with patch("preflight.semantic.TREE_BUDGET", 800):
            obs,snapshot=explore_fault(wf, dict(root_step_id="s2",summary="missing"),dict(frame_path=path),
                {},ask=ask,check=lambda:None,headless=True,profile=None,policy="low_risk",steps=4)
        self.assertEqual([t["action"] for t in obs["transitions"]],["inspect_frame","inspect_control","click"])
        self.assertEqual(snapshot["snapshot_path"],path)
        self.assertIn('id="times">1', snapshot["raw_html"])
        self.assertIn("南区", snapshot["raw_html"])
        self.assertNotIn("旁支",snapshot["raw_html"])

    def test_shadow_repair_end_to_end(self):
        # Empty first-round proposals force the second-round evidence path.
        # All DOM and output checks, including initial failure and final replay, are real.
        from workflow_repair import run_configured_repair
        _, inner = self.mixed()
        path = inner["frame_path"]
        url = home + "/mixed"
        wf = dict(task_name="首个区域", start_url=url, steps=[
            dict(op="open", url=url),
            dict(op="extract", fields=[dict(name="area", xpath="(//li/em)[1]", frame_path=path)])])
        task = compile_generic_workflow(wf)
        run = run_task(task, diagnostic=True, headless=True)
        self.assertEqual(run["failure_snapshot"]["snapshot_path"], path)
        self.assertIn("展开详情", run["failure_snapshot"]["raw_html"])
        self.assertNotIn("旁支", run["failure_snapshot"]["raw_html"])

        def ask(prompt, content):
            data = json.loads(content)
            if "page" in data:
                if not data["history"]:
                    return dict(action="inspect_frame",frame_id=data["goal"]["observed_frame_id"])
                if len(data["history"]) == 1:
                    idx = next(c["idx"] for c in data["page"]["controls"] if c["name"] == "展开详情")
                    return dict(action="click", target_idx=idx)
                return dict(action="finish")
            if "observations" in data:
                return dict(summary="需先展开区域", evidence_ids=["E2"])
            if "diagnosis" not in data:
                return dict(root_step_id="s2",summary="无首条区域",suggested_level=3)
            if "explored_dom" not in data:
                return dict(candidates=[])
            self.assertIn("北区", data["explored_dom"])
            self.assertNotIn("北区", data["failure_dom"])
            step = dict(op="click", frame_path=path, xpath="//button[@id='show']")
            op = dict(op="insert_before", step_id="s2", step=step)
            return dict(candidates=[dict(id="expand",ops=[op],rationale="先展开详情")])

        with patch("preflight.semantic.TREE_BUDGET", 800):
            report = run_configured_repair(task, run, ask_fn=ask, runner=run_task, headless=True,
                                           max_rounds=2, expected_fields=["area"])
        self.assertTrue(report["repaired"], str(report["rounds"][-1])[:1600])
        self.assertEqual(report["exploration_count"], 1)
        self.assertEqual(report["final_manifest"]["rows"], [{"area":"北区"}])

    def test_shadow_fault_prefix(self):
        from maintenance.fault_explorer import explore_fault
        _, inner = self.mixed()
        path = inner["frame_path"]
        wf = dict(start_url=home+"/mixed", steps=[
            dict(op="open", step_id="s1", url=home+"/mixed"),
            dict(op="click", step_id="s2", frame_path=path, xpath="//button[@id='show']"),
            dict(op="wait", step_id="s3", frame_path=path, xpath="//em"),
            dict(op="extract", step_id="s4", fields=[dict(name="area", xpath="//missing", frame_path=path)])])
        def ask(prompt, content):
            info=json.loads(content)
            if "page" in info:
                self.assertIn("北区", info["page"]["a11y_tree"])
                return dict(action="finish")
            return dict(summary="已观察明细")
        obs,snapshot=explore_fault(wf, dict(root_step_id="s4",summary="missing"), dict(frame_path=path),
            {},ask=ask,check=lambda:None,headless=True,profile=None,policy="low_risk",steps=2)
        self.assertEqual(obs["prefix"],["s1","s2","s3"])
        self.assertEqual(snapshot["snapshot_path"],path)
        self.assertIn("南区",snapshot["raw_html"])
        self.assertNotIn("旁支",snapshot["raw_html"])

    def test_invalid_and_stale(self):
        with self.assertRaisesRegex(ValueError, "不能穿透"):
            self.task(dict(op="click",xpath="//iframe[@id='one']//button"))
        self.task(dict(op="click", xpath="//iframe[@title='//iframe//text']"))
        d = self.driver
        d.get(home + "/")
        frames = FrameObservation(d, None)
        _, obs = frames.capture(capture_with_prune(d))
        info = next(i for i in obs["frames"] if i["host"].get("name") == "left")
        fid = info["frame_id"]
        d.execute_script("document.querySelector('[name=left]').src='/detail'")
        with in_document(d, [dict(xpath="//iframe[@name='left']", origin=home)]):
            for _ in range(40):
                if d.execute_script("return document.title") == "Item":
                    break
                threading.Event().wait(.05)
        with self.assertRaisesRegex(FrameError, "FRAME_CONTEXT_CHANGED"):
            with frames.enter(fid):
                self.fail()
        self.assertTrue(d.execute_script("return window===top"))

    def test_navigation_timeout_preserves_child(self):
        path = [dict(xpath="//iframe[@id='late']", origin=cross)]
        task = compile_generic_workflow(dict(task_name="slow frame", start_url=home+"/slow", steps=[
            dict(op="open", url=home+"/slow", max_wait=1),
            dict(op="wait", frame_path=path, xpath="//h1", timeout=6),
            dict(op="extract", fields=[dict(name="child", xpath="//h1", frame_path=path)])]))
        result = run_task(task, headless=True, diagnostic=True, timeout=60)
        self.assertTrue(result["ok"], str(result["errors"])[:400])
        self.assertEqual(result["rows"], [{"child":"Ready"}])
        log = (Path(result["output_dir"]) / "executor.log").read_text(encoding="utf8", errors="replace")
        self.assertIn("Time out after set seconds when loading page", log)

    def test_native_mixed(self):
        task = self.task(
            dict(op="input", frame_path=INNER, xpath="//input", value="31"),
            dict(op="select", frame_path=INNER, xpath="//select", by="text", value="B"),
            dict(op="hover", frame_path=INNER, xpath="//button"),
            dict(op="click", frame_path=INNER, xpath="//absent", fallback_xpaths=["//button", "//input"]),
            dict(op="wait", frame_path=INNER, xpath="//h1", timeout=3),
            dict(op="assert", frame_path=INNER, code="return document.querySelector('select').value==='B'"),
            dict(op="extract", fields=[
                dict(name="main", xpath="//h1"), dict(name="left", xpath="//h1", frame_path=LEFT),
                dict(name="right", xpath="//h1", frame_path=RIGHT),
                dict(name="clicks", xpath="//missing", fallback_xpaths=["//h1"], frame_path=INNER),
                dict(name="age", xpath="//input", attribute="value", frame_path=INNER),
                dict(name="untouched", xpath="//input", attribute="value", frame_path=LEFT),
            ]))
        result = run_task(task, headless=True, diagnostic=True, timeout=80)
        self.assertTrue(result["ok"], str(result["errors"])[:800])
        self.assertEqual(result["rows"], [dict(main="Main", left="Left", right="Right", clicks="1",
                                               age="31", untouched="")])
        probes = [e for e in result["events"] if e["op"]=="step_probe"]
        self.assertGreaterEqual(len(probes), 4)
        self.assertTrue(all(e["matched"] == 1 and e["frame_path"] == INNER for e in probes))
        self.assertEqual(task_library.convert(task)[0]["graph"], task["graph"])
        # An original native graph has no custom Python wait/assert bridges.
        native = self.task(task["v2Workflow"]["steps"][-1])
        del native["v2Workflow"]
        imported = task_library.convert(native)[0]
        self.assertEqual(imported["v2Workflow"]["steps"][-1]["fields"][-1]["frame_path"], LEFT)

    def test_native_loop(self):
        task = self.task(dict(op="loop", kind="xpath", frame_path=INNER, xpath="//ul", steps=[
            dict(op="loop", kind="xpath", xpath="./absent", fallback_xpaths=["./li"], steps=[
                dict(op="extract", fields=[dict(name="item", xpath=".//b"),
                                           dict(name="outer", xpath="//h1", frame_path=RIGHT)])])]))
        result = run_task(task, headless=True, diagnostic=True, timeout=70)
        self.assertTrue(result["ok"], str(result["errors"])[:800])
        self.assertEqual(result["rows"], [dict(item="Alpha",outer="Right"),dict(item="Beta",outer="Right")])
        with self.assertRaisesRegex(ValueError, "跨框架"):
            self.task(dict(op="loop", kind="xpath", frame_path=INNER, xpath="//li", steps=[
                dict(op="extract", fields=[dict(name="item", xpath=".//b", frame_path=RIGHT)])]))

    def test_native_missing(self):
        task = self.task(dict(op="click", step_id="missing", frame_path=RIGHT+["//iframe[@id='gone']"],
                              xpath="//button"))
        result = run_task(task, headless=True, diagnostic=True, timeout=70)
        self.assertFalse(result["ok"])
        failure = result["failure_snapshot"]
        self.assertEqual((failure["failure_type"], failure["failed_level"]), ("FRAME_NOT_FOUND", 2))
        self.assertEqual(failure["frame_resolution"][0]["locator_index"], 1)
        self.assertEqual(failure["main_url"], home + "/")
        self.assertIn(">Right<", failure["raw_html"])
        self.assertEqual(failure["snapshot_path"], RIGHT)
        from workflow_repair import build_symbolic_trace
        trace = build_symbolic_trace(task, result)
        self.assertEqual(trace["first_failed_step_id"], "missing")
        self.assertEqual(trace["snapshot_path"], RIGHT)
        from maintenance.fault_explorer import explore_fault
        decisions = iter([dict(action="finish"), dict(summary="frame evidence")])
        obs, page = explore_fault(task["v2Workflow"], dict(root_step_id="missing", summary="test"), trace,
                                  result, ask=lambda *_: next(decisions), check=lambda: None,
                                  headless=True, profile=None, policy="observe", steps=2)
        self.assertEqual(obs["steps"], 0)
        self.assertIn("Alpha", obs["initial_tree"])
        self.assertEqual(page["snapshot_path"], RIGHT)
        self.assertIn("Right", page["raw_html"])
        self.assertTrue(obs["unverified"])

    def test_child_snapshot(self):
        task = self.task(dict(op="extract", step_id="bad_field", fields=[
            dict(name="val", xpath="//missing", frame_path=INNER)]))
        run = run_task(task, headless=True, diagnostic=True, timeout=70)
        snap = run["failure_snapshot"]
        self.assertEqual(snap["step_id"], "bad_field")
        self.assertEqual(snap["failure_type"], "ELEMENT_NOT_FOUND")
        self.assertEqual(snap["snapshot_path"], INNER)
        self.assertEqual(snap["url"], home+"/detail")
        self.assertIn("Alpha", snap["raw_html"])
        self.assertIn("frames", run["last_snapshot"])

    def test_branch_and_script(self):
        task = self.task(dict(op="condition", branches=[
            dict(type="element", xpath="//absent", frame_path=INNER,
                 fallback_xpaths=["//button"], steps=[
                     dict(op="extract_rows", frame_path=RIGHT, columns=["label"],
                          code="return [{label:document.querySelector('h1').textContent}]")]),
            dict(type="default", steps=[dict(op="assert", code="return false;")])]))
        run = run_task(task, headless=True, diagnostic=True, timeout=70)
        self.assertTrue(run["ok"], str(run["errors"])[:500])
        self.assertEqual(run["rows"], [{"label":"Right"}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
