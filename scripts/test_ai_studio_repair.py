"""Scheme C with deterministic model responses, real Chromium and an isolated native runner."""
import copy
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ElectronJS/ai_studio"))
sandbox = tempfile.TemporaryDirectory(prefix="studio-repair-")
environment = patch.dict(os.environ, EASYSPIDER_DATA_DIR=sandbox.name,
                         EASYSPIDER_STUDIO_DATA=str(Path(sandbox.name) / "studio"), AI_RPA_HEADLESS="1")
environment.start()
import advanced_options
import llm
import settings
from generic_runtime import run_task
from generic_workflow import compile_generic_workflow
from maintenance import hybrid
from maintenance.fault_explorer import SUMMARY, summarize
from preflight.explorer import FAULT_EXPLORER
from workflow_repair import public_repair_summary, run_configured_repair


def tearDownModule():
    environment.stop()
    sandbox.cleanup()


HTML = """<!doctype html><meta charset="utf-8">
<main><h1>电子书目录</h1>
<section aria-label="书目"><button id="show" aria-expanded="false">展开详情</button>
<div id="old"></div><div id="next"></div><div id="third"></div></section></main>
<script>
document.getElementById('show').onclick = function() {
 if(location.pathname === '/unsafe') {
   fetch('/api/write', {method:'POST'}).catch(()=>{});
   return;
 }
 if(location.pathname === '/challenge') {
   document.body.innerHTML='<input type="password">';
   return;
 }
 if(location.pathname === '/vanish') this.remove();
 else this.setAttribute('aria-expanded','true');
 document.getElementById('next').innerHTML='<span data-testid="author">李华</span>';
}
</script>"""
BUTTON = "//button[@id='show']"
AUTHOR = "//span[@data-testid='author']"


class Site(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.seen.append((self.command, self.path))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(HTML.encode())

    do_POST = do_GET


def candidate(path, sid="s2", expand=False):
    ops = [dict(op="update", step_id=sid, fields=dict(fields=[dict(name="作者", xpath=path)]))]
    if expand:
        ops.insert(0, dict(op="insert_before", step_id=sid, step=dict(op="click", xpath=BUTTON)))
    return dict(id=path, ops=ops, rationale="恢复作者列")


def answer(*patches):
    return dict(candidates=list(patches))


def diagnosis(sid="s2"):
    return dict(root_step_id=sid, summary="缺少作者", suggested_level=3, requires_exploration=True,
                evidence_xpath=BUTTON, modifications=[dict(operation="delete", start_step_id=sid)])


def failed(url, sid="s2"):
    return dict(ok=True, rows=[{"作者": ""}], errors=[], events=[],
                failure_snapshot=dict(raw_html=HTML, pruned_html=HTML, url=url, step_id=sid))


def passed():
    return dict(ok=True, rows=[{"作者": "李华"}], errors=[], events=[])


def task(url):
    return compile_generic_workflow(dict(task_name="采集作者", start_url=url, steps=[
        dict(op="open", url=url), dict(op="extract", fields=[dict(name="作者", xpath="//missing")])]))


class RepairTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        cls.url = "http://127.0.0.1:" + str(cls.site.server_port) + "/"
        threading.Thread(target=cls.site.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.site.shutdown()
        cls.site.server_close()

    def setUp(self):
        self.site.seen = []
        self.task = task(self.url)
        self.initial = failed(self.url)
        self.calls = []

    def model(self, *outputs):
        stream = iter(outputs)
        def ask(system, user):
            self.calls.append((system, json.loads(user)))
            result = next(stream, None)
            self.assertIsNotNone(result, system[:100])
            return result
        return ask

    def repair(self, ask, runner=None, **kwargs):
        return run_configured_repair(self.task, self.initial, ask_fn=ask, runner=runner,
                                     expected_fields=["作者"], **kwargs)

    def test_native_fix_after_real_empty_column(self):
        original = copy.deepcopy(self.task)
        report = self.repair(self.model(diagnosis(), answer(candidate("//div[@id='old']")), diagnosis(),
            dict(action="inspect_control", target_idx=1), dict(action="click", target_idx=1), dict(action="finish"),
            dict(summary="展开后有作者", evidence_ids=["E2"]), answer(candidate(AUTHOR, expand=True))), run_task)
        self.assertEqual(self.task, original)
        self.assertTrue(report["repaired"], str(public_repair_summary(report))[:2300])
        self.assertEqual(report["final_manifest"]["rows"], [{"作者":"李华"}])
        self.assertEqual((report["rounds_used"], report["replay_attempts"], report["exploration_count"],
                          report["exploration_steps"], report["model_calls"]), (2, 2, 1, 2, 8))
        self.assertNotIn("exploration", report["rounds"][0])
        self.assertEqual([s for s, _ in self.calls[3:7]], [FAULT_EXPLORER]*3 + [SUMMARY])
        page = self.calls[3][1]["page"]
        self.assertIn("region 书目", page["a11y_tree"])
        self.assertIn('expanded=false', page["a11y_tree"])
        self.assertNotIn("workflow", self.calls[3][1])
        self.assertIn('id="show"', self.calls[4][1]["history"][0]["control"]["local_html"])
        self.assertIn("expanded=true", self.calls[5][1]["page"]["a11y_tree"])
        self.assertIn("李华", self.calls[-1][1]["explored_dom"])
        self.assertEqual(self.calls[-1][1]["fault_exploration"]["summary"], "展开后有作者")
        public = public_repair_summary(report)
        self.assertNotIn("local_html", json.dumps(public))
        self.assertEqual(public["rounds"][1]["exploration"]["prefix"], ["s1"])

    def test_disabled_single_round_and_zero_limit(self):
        for config in [dict(max_rounds=1), dict(allow_reexploration=False), dict(max_reexplorations=0)]:
            with self.subTest(config=config):
                report = self.repair(self.model(diagnosis(), answer(), answer()), **config)
                self.assertFalse(report["repaired"])
                self.assertEqual(report["exploration_count"], 0)
        self.assertFalse(self.site.seen)

    def test_rejected_patches_trigger_next_round_observation(self):
        report = self.repair(self.model(diagnosis(), answer(), answer(candidate("//gone")), diagnosis(),
            dict(action="inspect_control", target_idx=1), dict(summary="只读检查", evidence_ids=["E1"]),
            answer(candidate("//h1"))), lambda *a, **kw: passed(), reexplore_steps=1, exploration_policy="observe")
        self.assertTrue(report["repaired"], report.get("stop_reason"))
        self.assertEqual(report["replay_attempts"], 1)
        self.assertEqual(report["exploration_steps"], 1)
        self.assertEqual(self.calls[4][1]["page"]["controls"][0]["allowed"], "")
        self.assertIn("步数上限", report["rounds"][1]["exploration"]["stop"])

    def test_new_login_challenge_preserves_partial_trace_and_stops(self):
        self.task = task(self.url + "challenge")
        self.initial = failed(self.url + "challenge")
        report = self.repair(self.model(diagnosis(), answer(), answer(), diagnosis(),
                                        dict(action="click", target_idx=1)))
        self.assertIn("登录", report["stop_reason"])
        self.assertEqual(report["replay_attempts"], 0)
        self.assertEqual(report["exploration_steps"], 1)
        self.assertEqual(report["rounds"][1]["exploration"]["transitions"][0]["action"], "click")
        self.assertNotIn("local_html", json.dumps(public_repair_summary(report)))

    def test_observe_only_and_untrusted_protocol(self):
        for choice in [dict(action="click", target_idx=1),
                       dict(action="click", target_idx=1, workflow={"steps": []})]:
            with self.subTest(choice=choice):
                self.task = task(self.url + "unsafe")
                self.initial = failed(self.url + "unsafe")
                report = self.repair(self.model(diagnosis(), answer(), answer(), diagnosis(),
                    choice, dict(summary="不能继续")), exploration_policy="observe")
                self.assertFalse(report["repaired"])
                self.assertEqual(report["replay_attempts"], 0)
                self.assertIn("探索" if "workflow" in choice else "仅观察", report["stop_reason"])
                self.assertEqual(report["exploration_steps"], 0)
        self.assertTrue(all(method == "GET" for method, _ in self.site.seen))

    def test_reuse_same_fault_and_at_most_one_candidate(self):
        reports = iter([failed(self.url+"#a"), failed(self.url+"#b"), passed()])
        report = self.repair(self.model(diagnosis(), answer(),
            answer(candidate("//div[@id='old']"), candidate("//h1")), diagnosis(), dict(action="finish"),
            dict(summary="复核页面"), answer(candidate("//div[@id='next']")), diagnosis(),
            answer(candidate("//div[@id='third']"))), lambda *a, **kw: next(reports))
        self.assertTrue(report["repaired"], report.get("stop_reason"))
        self.assertEqual(report["exploration_count"], 1)
        self.assertEqual(report["rounds"][2]["reused_exploration"], 2)
        self.assertEqual([len(r["attempts"]) for r in report["rounds"]], [1, 1, 1])

    def test_distinct_failure_gets_local_attempt_first(self):
        workflow = self.task["v2Workflow"]
        workflow["steps"].append(dict(op="extract", step_id="s3", fields=[dict(name="作者", xpath="//missing")]))
        self.task = compile_generic_workflow(workflow)
        downstream = failed(self.url, "s3")
        downstream.update(rows=[], ok=False, errors=["s3 failed"],
                          events=[dict(step_id="s3", op="step_probe", ok=False, error="missing")])
        reports = iter([downstream, passed()])
        report = self.repair(self.model(diagnosis(), answer(candidate("//h1")), diagnosis("s3"),
                            answer(candidate("//div[@id='old']", "s3"))), lambda *a, **kw: next(reports))
        self.assertTrue(report["repaired"], report.get("stop_reason"))
        self.assertEqual(report["exploration_count"], 0)
        self.assertEqual(report["repaired_workflow"]["steps"][1]["fields"][0]["xpath"], "//h1")
        self.assertEqual(self.calls[2][1]["symbolic_trace"]["first_failed_step_id"], "s3")

    def test_trigger_disappears_after_click(self):
        self.task = task(self.url + "vanish")
        self.initial = failed(self.url + "vanish")
        report = self.repair(self.model(diagnosis(), answer(), answer(), diagnosis(),
            dict(action="click", target_idx=1), dict(action="finish"),
            dict(summary="按钮消失", evidence_ids=["E1"]), answer(candidate(AUTHOR, expand=True))),
            lambda *a, **kw: passed())
        self.assertTrue(report["repaired"], report.get("stop_reason"))
        checks = report["rounds"][1]["candidates"][0]["snapshot_checks"]
        self.assertTrue(any("pre-interaction" in check.get("note", "") for check in checks))

    def test_guarded_prefix_and_nested_branch_sample(self):
        from maintenance.fault_explorer import explore_fault
        target = "s3.1.b0.1"
        wf = dict(start_url=self.url, steps=[
            dict(op="open", step_id="s1", url=self.url),
            dict(op="click", step_id="s2", xpath="//missing", fallback_xpaths=[BUTTON]),
            dict(op="loop", step_id="s3", kind="xpath", xpath="//section/div", steps=[
                dict(op="condition", step_id="s3.1", branches=[
                    dict(type="element", xpath=".//span", steps=[
                        dict(step_id=target, op="extract", fields=[dict(name="作者", xpath=".//span")])])])])])
        events = [dict(step_id=target, op="step_probe", ok=ok) for ok in (True, False)]
        args = dict(ask=self.model(dict(action="finish"), dict(summary="样本可见")), check=lambda: None,
                    headless=True, profile=None, steps=1)
        obs, snapshot = explore_fault(wf, diagnosis(target), {}, dict(events=events), policy="low_risk", **args)
        self.assertEqual(obs["prefix"], ["s1","s2","s3","s3.1"])
        self.assertEqual(obs["samples"], {"s3": 2})
        self.assertEqual(obs["steps"], 0)
        self.assertIn("李华", snapshot["pruned_html"])
        with self.assertRaisesRegex(ValueError, "探索权限"):
            explore_fault(wf, diagnosis(target), {}, dict(events=events), policy="observe", **args)

    def test_limited_diagnostic_and_no_change_on_failure(self):
        self.initial = dict(ok=False, errors=["HTTP 503"], rows=[])
        report = self.repair(self.model(), lambda *a, **kw: self.initial)
        self.assertEqual(report["replay_attempts"], 1)
        self.assertFalse(report["repaired"])
        self.assertEqual(report["repaired_task"], self.task)
        self.assertEqual(report["model_calls"], 0)

    def test_user_confirmation_required(self):
        self.initial["errors"] = ["提交结果不明"]
        report = self.repair(self.model())
        self.assertIn("人工", report["stop_reason"])
        self.assertEqual(report["model_calls"], 0)

    def test_deadline_discards_late_success(self):
        clock = [0.]
        def slow(workflow, **kwargs):
            self.assertEqual(kwargs["timeout"], 920)
            clock[0] += 921
            return passed()
        with patch.object(hybrid.time, "monotonic", side_effect=lambda: clock[0]):
            report = self.repair(self.model(diagnosis(), answer(candidate("//h1"))), slow, timeout=920)
        self.assertIn("总时间", report["stop_reason"])
        self.assertFalse(report["repaired"])
        self.assertEqual(report["repaired_task"], self.task)

    def test_timeout_in_model_never_starts_replay(self):
        clock = [0.]
        def slow(system, user):
            clock[0] += 65
            return diagnosis()
        with patch.object(hybrid.time, "monotonic", side_effect=lambda: clock[0]):
            report = self.repair(slow, timeout=60)
        self.assertIn("总时间", report["stop_reason"])
        self.assertEqual(report["replay_attempts"], 0)
        self.assertEqual(report["model_calls"], 1)

    def test_limits_and_context_cleanup(self):
        opts = settings.maintenance_options({})
        self.assertEqual((opts["timeout"], opts["max_actions"], opts["max_explorations"]), (600, 12, 2))
        self.assertEqual(settings.repair_max_rounds({}), 3)
        for option in [dict(repair_timeout=59), dict(repair_timeout=3601), dict(reexplore_steps=0),
                       dict(max_reexplorations=6), dict(exploration_policy="write"), dict(max_rounds=True)]:
            with self.assertRaises(ValueError):
                advanced_options.validated(option)
        with llm.model_deadline(lambda: 3):
            self.assertEqual(llm._bounded(180), 3)
        self.assertEqual(llm._bounded(180), 180)

    def test_invalid_summary_does_not_create_instructions(self):
        for bad in [dict(workflow={}, summary="伪造"), dict(summary="伪造", evidence_ids=["E9"])]:
            result = summarize({}, dict(transitions=[]), self.model(bad))
            self.assertIn("未通过", result["summary"])
            self.assertNotIn("workflow", result)


if __name__ == "__main__":
    unittest.main(verbosity=2)
