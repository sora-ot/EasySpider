"""Isolated browser tests for AI evidence, compiled flows and native fallback lists."""
import ast
import copy
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ElectronJS/ai_studio'))
sandbox = tempfile.TemporaryDirectory(prefix='xpath-replay-')
test_environment = patch.dict(os.environ)
test_environment.start()
os.environ['EASYSPIDER_DATA_DIR'] = sandbox.name
os.environ['EASYSPIDER_STUDIO_DATA'] = str(Path(sandbox.name) / 'studio')
os.environ['AI_RPA_HEADLESS'] = '1'
import generic_agent as agent
import advanced_options
import task_library
from browser_backend import webdriver
from exploration_actions import execute_action, normalize_action
from exploration_memory import ExplorationMemory, inspect_xpath_in_snapshot
from generic_workflow import compile_generic_workflow
from generic_runtime import run_task
from project_paths import CHROME_DIR

def tearDownModule():
    test_environment.stop()
    sandbox.cleanup()


HTML = """<!doctype html><meta charset="utf-8">
<input id="q" name="search"><select id="choice"><option>A</option><option>B</option></select>
<button id="go" aria-label="Go" onclick="n.textContent=Number(n.textContent)+1">Go</button>
<button id="other" onclick="n.textContent=99">Go</button>
<h1 id="n">0</h1><div id="empty"></div><div id="wrong">wrong</div>
<ul><li><a class="title">Alpha</a><i>extra</i></li>
    <li><a class="title">Beta</a><i>extra</i><em>unique</em></li></ul>
<button id="hidden" style="display:none">Invisible</button>"""
MISSING = "//*[@id='gone']"
GO = "//button[@id='go']"
OTHER = "//button[@id='other']"
ALT = "//*[@aria-label='Go']"


class Site(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(getattr(self.server, "html", HTML).encode())


class FallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = ThreadingHTTPServer(('127.0.0.1', 0), Site)
        cls.url = f'http://127.0.0.1:{cls.site.server_port}/'
        threading.Thread(target=cls.site.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.site.shutdown()
        cls.site.server_close()

    def task(self, *steps):
        return compile_generic_workflow(dict(task_name="检查定位", start_url=self.url,
                                             steps=[dict(op="open", url=self.url), *steps]))

    def test_inspection(self):
        opts = webdriver.ChromeOptions()
        opts.binary_location = str(CHROME_DIR / 'chrome.exe')
        opts.add_argument('--headless=new')
        with webdriver.Chrome(options=opts) as driver:
            driver.get(self.url)
            cases = [
                (GO, [], [ALT, OTHER, "//button"]),
                (".//a", ["//li"], ["./a[@class='title']", "./i", "./b"]),
                ("//li", [], ["//ul/li", "//i", "//li[1]"]),
            ]
            for path, scopes, backups in cases:
                action = normalize_action(dict(action="inspect_xpath", xpath=path, fallback_xpaths=backups))
                if scopes:
                    action["scope_xpaths"] = scopes
                live = execute_action(driver, action)
                snap = inspect_xpath_in_snapshot({"html": HTML}, path, 1, scopes, fallback_xpaths=backups)
                for result in (live, snap):
                    a, b, c = result['fallback_results']
                    self.assertTrue(a['equivalent'] and a['same_order'] and a['elements'])
                    self.assertTrue(b['same_count'])
                    self.assertFalse(b['same_elements'] or b['equivalent'] or c['same_count'])
                self.assertEqual(live['count'], snap['count'])
            simple = execute_action(driver, {'action':'inspect_xpath','xpath':GO})
            self.assertNotIn('fallback_results', simple)
            broken = execute_action(driver, dict(action='inspect_xpath', xpath=GO,
                                                 fallback_xpaths=['//[', ALT]))
            self.assertIn('error', broken['fallback_results'][0])
            self.assertTrue(broken['fallback_results'][1]['equivalent'])
            self.assertEqual(driver.execute_script("return n.textContent"), "0")
            driver.execute_script("document.getElementById('go').removeAttribute('id')")
            action = dict(action='click', xpath=GO, fallback_xpaths=[ALT, OTHER])
            advanced_options.resolve_action(driver, action, advanced_options.defaults())
            self.assertEqual(action["xpath"], ALT)
            execute_action(driver, action)
            self.assertEqual(driver.execute_script("return n.textContent"), "1")
            hidden = dict(action='click', xpath="//button[@id='hidden']", fallback_xpaths=[OTHER])
            advanced_options.resolve_action(driver, hidden, advanced_options.defaults())
            self.assertEqual(hidden["xpath"], "//button[@id='hidden']")

    def test_generation_keeps_only_equivalent(self):
        answers = iter([
            dict(action="inspect_xpath", xpath=GO, fallback_xpaths=[ALT, OTHER]),
            dict(action="inspect_xpath", xpath="//h1"),
            dict(action="finish", workflow=dict(task_name="按钮", steps=[
                dict(op="open", url=self.url), dict(op="click", xpath=GO, fallback_xpaths=[ALT, OTHER]),
                dict(op="extract", fields=[dict(name="clicks", xpath="//h1")])]))
        ])
        plan = dict(task_name="按钮", start_url=self.url, fields=["clicks"], steps=["点击"])
        with patch.object(agent, 'ask_json', side_effect=lambda *args: next(answers)) as model:
            result = agent.explore('点击', plan, 'custom', 'dummy', 'model', lambda _: None,
                                   advanced={'strict_verified': True, 'max_actions': 3})
        prompt = model.call_args.args[3]
        for text in ("fallback_xpaths", "inspect_xpath", "aria-label", "normalize-space", "equivalent"):
            self.assertIn(text, prompt)
        task = result['task']
        self.assertEqual(task['v2Workflow']['steps'][1]['fallback_xpaths'], [ALT])
        node = next(n for n in task['graph'] if n['option']==2)
        self.assertEqual(node['parameters']['fallbackXPaths'], [ALT])
        self.assertEqual(node['parameters']['allXPaths'], [])
        imported = task_library.convert(task)[0]
        self.assertEqual(imported['graph'], task['graph'])
        # Change the served DOM after generation, keeping the task byte-for-byte unchanged.
        with patch.object(self.site, 'html', HTML.replace('id="go"', 'id="go-v2"'), create=True):
            replay = run_task(imported, headless=True, diagnostic=True, timeout=60)
        self.assertTrue(replay['ok'], str(replay.get('errors'))[:550])
        self.assertEqual(replay['rows'], [{'clicks': '1'}])
        self.assertTrue(any(e.get('locator_index') == 1 for e in replay['events']))

    def test_no_unverified_or_cross_page_backups(self):
        m = ExplorationMemory(start_url=self.url)
        spec = dict(start_url=self.url, steps=[dict(op='click', xpath=GO, fallback_xpaths=[OTHER])])
        m.evaluate_external_workflow(spec, fallback_limit=2)
        self.assertNotIn('fallback_xpaths', spec['steps'][0])
        action = dict(action="inspect_xpath", xpath=GO, fallback_xpaths=[ALT, OTHER])
        m.record_turn(turn=1, raw_decision=action, normalized_action=action, ok=True, url=self.url,
                      result=inspect_xpath_in_snapshot({"html": HTML}, GO, 1, fallback_xpaths=[ALT, OTHER]))
        for url, expected in [(self.url, [ALT]), (self.url+"next", [])]:
            click = dict(action='click', xpath=GO, fallback_xpaths=[OTHER, ALT])
            m.filter_action_paths(click, url)
            self.assertEqual(click.get('fallback_xpaths', []), expected)
            spec = dict(start_url=url, steps=[dict(op='click', xpath=GO, fallback_xpaths=[ALT, OTHER])])
            m.evaluate_external_workflow(spec, fallback_limit=2)
            self.assertEqual(spec["steps"][0].get("fallback_xpaths", []), expected)
        with self.assertRaises(ValueError):
            self.task(dict(op='click',xpath=GO,fallback_xpaths=[ALT]*4))
        with self.assertRaises(ValueError):
            self.task(dict(op='click',xpath=GO,fallback_xpaths=['//[']))
        self.assertEqual(2, advanced_options.defaults()['fallback_count'])

    def test_scope_and_complete_results(self):
        path, backup = './/a', './a'
        m = ExplorationMemory(start_url=self.url)
        for limit, expected in [(1, False), (5, True)]:
            check = inspect_xpath_in_snapshot({"html": HTML}, path, 1, ["//li"],
                                              max_scopes=limit, fallback_xpaths=[backup])
            self.assertEqual(check['fallback_results'][0]['equivalent'], expected)
        action = dict(action="inspect_xpath", xpath=path, scope_xpath="//li", fallback_xpaths=[backup])
        m.record_turn(turn=1, raw_decision=action, normalized_action=action, ok=True, url=self.url, result=check)
        for scope in ["//li", "//ul"]:
            field = dict(name='test', xpath=path, fallback_xpaths=[backup])
            spec = dict(steps=[dict(op="loop", xpath=scope, steps=[dict(op='extract', fields=[field])])])
            m.evaluate_external_workflow(spec, fallback_limit=2)
            self.assertEqual("fallback_xpaths" in field, scope == "//li")
        check = inspect_xpath_in_snapshot({"html": "<div>"+"<p>A</p>"*9+"<i>A</i></div>"}, "//p", 1,
                                          fallback_xpaths=["//p[position()<9] | //i"])
        self.assertTrue(check["fallback_results"][0]["same_count"])
        self.assertFalse(check["fallback_results"][0]["equivalent"])
        check = inspect_xpath_in_snapshot({"html": HTML}, MISSING, 1, fallback_xpaths=["//missing"])
        self.assertFalse(check["fallback_results"][0]["equivalent"])

    def test_edit_and_repair(self):
        from maintenance.editing import apply_plan
        from workflow_repair import score_candidates
        task = self.task(dict(op="click", step_id="target", xpath=MISSING, fallback_xpaths=[OTHER]))
        wf = task["v2Workflow"]
        change = dict(xpath=GO, fallback_xpaths=[ALT, OTHER])
        mod = dict(id="M1", operation="update", start_step_id="target", end_step_id="target", fields=change)
        candidate = dict(id="p1", ops=[dict(op="update", step_id="target", fields=change)])
        for limit in [0, 2]:
            edited = apply_plan(task, dict(modifications=[copy.deepcopy(mod)]), None,
                                fallback_limit=limit, snapshot={"html": HTML, "url": self.url})
            ranked = score_candidates(wf, {"root_step_id":"target"}, [candidate], HTML, [], fallback_limit=limit)
            self.assertTrue(ranked[0]["admitted"], ranked[0]["reject_reason"])
            for result in (edited["candidate_task"], ranked[0]["compiled_task"]):
                self.assertEqual(result["v2Workflow"]["steps"][1].get("fallback_xpaths", []), [ALT] if limit else [])
        other_page = apply_plan(task, dict(modifications=[copy.deepcopy(mod)]), None,
                                snapshot={"html": HTML, "url": self.url + "other"})
        self.assertNotIn("fallback_xpaths", other_page["candidate_task"]["v2Workflow"]["steps"][1])
        stale = dict(mod, fields=dict(xpath=GO))
        edited = apply_plan(task, dict(modifications=[stale]), None)
        self.assertNotIn("fallback_xpaths", edited["candidate_task"]["v2Workflow"]["steps"][1])
        self.assertEqual(wf["steps"][1]["fallback_xpaths"], [OTHER])

    def test_live_edit(self):
        from maintenance.editing import apply_plan
        task = self.task(dict(op="hover", xpath=MISSING, fallback_xpaths=[GO]),
                         dict(op="hover", step_id="target", xpath=OTHER))
        mod = dict(id="M1", operation="replace", start_step_id="target", end_step_id="target",
                   goal="移动到第一个按钮", requires_exploration=True)
        def ask(system, payload):
            self.assertIn("fallback_xpaths", system)
            return dict(replacement_steps=[dict(op="hover", xpath=GO, fallback_xpaths=[OTHER, ALT])])
        result = apply_plan(task, dict(modifications=[mod]), ask, headless=True)
        self.assertEqual(result["candidate_task"]["v2Workflow"]["steps"][-1]["fallback_xpaths"], [ALT])

    def test_condition_and_native_override(self):
        task = self.task(dict(op='click', xpath=MISSING, fallback_xpaths=[OTHER]),
                         dict(op="loop", kind="xpath", xpath="//li", steps=[
                             dict(op="condition", branches=[
                                 dict(type="element", xpath=".//missing", fallback_xpaths=[".//em"],
                                      steps=[dict(op="extract", fields=[dict(name="title", xpath=".//a"),
                                                                       dict(name="clicks", xpath="//h1")])])
                             ])]))
        # Emulate an edit made to the exported native graph, leaving bridge data untouched.
        next(n for n in task['graph'] if n['option']==2)['parameters']['fallbackXPaths'] = [GO]
        result = run_task(task, headless=True, diagnostic=True, timeout=60)
        self.assertTrue(result['ok'], str(result['errors'])[:550])
        self.assertEqual(result['rows'], [dict(title='Beta', clicks='1')])

    def test_click_exception_does_not_retry(self):
        # Import the actual methods without running the executor's CLI initialization.
        from lxml import etree
        from browser_backend import By
        path = ROOT / 'ExecuteStage/easyspider_executestage.py'
        tree = ast.parse(path.read_text(encoding='utf-8'))
        names = {'_choose_xpath', '_one_xpath', '_locate', '_pointer_target', 'clickElement'}
        methods = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in names]
        action = MagicMock()
        action.click.return_value.perform.side_effect = RuntimeError("page navigated after click")
        ns = dict(By=By, etree=etree, ActionChains=lambda browser: action, TimeoutException=TimeoutError, NoSuchElementException=LookupError,
                  replace_field_values=lambda p, *args: p, time=MagicMock())
        exec(compile(ast.Module(body=methods, type_ignores=[]), str(path), 'exec'), ns)
        worker = type('Worker', (), {key: ns[key] for key in names if key.startswith('_')})()
        worker.shutdown_event = MagicMock()
        worker.shutdown_event.is_set.return_value = False
        worker.event, worker.scrollDown, worker.print_and_log = MagicMock(), MagicMock(), MagicMock()
        worker.history, worker.outputParameters = {}, {}
        worker.browser = MagicMock()
        worker.browser.find_elements.return_value = [object(), object()]
        worker._expand_backup = lambda raw: raw
        task = self.task(dict(op="click", xpath=GO, fallback_xpaths=[OTHER]))
        params = next(n for n in task["graph"] if n["option"] == 2)["parameters"]
        ns['clickElement'](worker, params)
        worker.browser.find_elements.assert_called_once_with(By.XPATH, GO, iframe=False)
        action.click.assert_called_once()
        action.click.return_value.perform.assert_called_once()
        self.assertFalse(any('click(' in str(call) for call in worker.browser.execute_script.call_args_list))
        worker.browser.find_elements.return_value = []
        ns["clickElement"](worker, params)
        action.click.assert_called_once()
        self.assertEqual(worker.scrollDown.call_count, 2)
        lookup = MagicMock(return_value=[])
        self.assertEqual(ns['_choose_xpath'](GO, [ALT, OTHER], lookup), (GO, []))
        self.assertEqual([call.args[0] for call in lookup.call_args_list], [GO, ALT, OTHER])
        lookup = MagicMock(side_effect=RuntimeError("frame closed"))
        with self.assertRaises(RuntimeError):
            ns['_choose_xpath'](GO, [ALT], lookup)
        lookup.assert_called_once_with(GO)

    def test_actual_replay(self):
        task = self.task(
            dict(op='input', xpath=MISSING, fallback_xpaths=['//input'], value='test',
                 native_options={'waitElement':MISSING,'waitElementFallbackXPaths':['//input'],'waitElementTime':2}),
            dict(op='select', xpath=MISSING, fallback_xpaths=['//select'], by='text', value='B'),
            dict(op='hover', xpath=MISSING, fallback_xpaths=[GO]),
            dict(op='click', xpath=MISSING, fallback_xpaths=['//missing', GO, OTHER]),
            dict(op='click', xpath=GO, fallback_xpaths=[OTHER]),
            dict(op='wait', xpath=MISSING, fallback_xpaths=['//h1'],timeout=2),
            dict(op='extract', fields=[
                dict(name='clicks', xpath=MISSING, fallback_xpaths=['//h1']),
                dict(name='input', xpath=MISSING, fallback_xpaths=['//input'],attribute='value'),
                dict(name='empty',xpath="//div[@id='empty']",fallback_xpaths=["//div[@id='wrong']"]),
            ]),
            dict(op='assert', code="return document.querySelector('select').value === 'B'"))
        result = run_task(task, headless=True, timeout=60, diagnostic=True)
        self.assertTrue(result['ok'], str(result.get('errors'))[:550])
        self.assertEqual(result['rows'], [{'clicks':'2', 'input':'test', 'empty':''}])
        self.assertTrue(any(e.get('locator_index') == 2 for e in result['events']))

    def test_loop(self):
        task = self.task(dict(op="loop",kind='xpath',xpath=MISSING,fallback_xpaths=['//li','//i'],
                              steps=[dict(op='extract',fields=[
                                  dict(name='title',xpath='.//b',fallback_xpaths=['.//a','.//i'])])]))
        result = run_task(task, headless=True, timeout=60, diagnostic=True)
        self.assertTrue(result['ok'], str(result['errors'])[:540])
        self.assertEqual([r['title'] for r in result['rows']], ['Alpha','Beta'])

    def test_fast_fixed_and_roundtrip(self):
        task = self.task(dict(op='loop',kind='fixed_elements',paths=[MISSING,'//li[2]'],
                              path_fallback_xpaths=[['//li[1]'],['//li[1]']], steps=[
                                  dict(op='extract', fields=[dict(name='title', xpath='.//b',
                                       relative=True, fallback_xpaths=['.//a','.//i'])],native_options={})]))
        task.pop('v2Workflow')
        fields = next(n for n in task['graph'] if n['option']==3)['parameters']['params']
        fields[0]['beforeJS'] = ''
        imported = task_library.convert(task)[0]
        self.assertEqual(imported['v2Workflow']['steps'][1]['path_fallback_xpaths'][0], ['//li[1]'])
        result = run_task(task, headless=True, timeout=60)
        self.assertTrue(result['ok'], str(result['errors'])[:540])
        self.assertEqual([r['title'] for r in result['rows']], ['Alpha','Beta'])

    def test_editor(self):
        from playwright.sync_api import sync_playwright
        grid = ROOT / 'ElectronJS/src/taskGrid'
        with sync_playwright() as pw:
            b = pw.chromium.launch(executable_path=str(CHROME_DIR / 'chrome.exe'), headless=True)
            page = b.new_page(viewport={'width':360,'height':520})
            page.set_default_timeout(3500)
            for language in ('zh-CN','en'):
                page.goto('about:blank')
                page.set_content(f'<html lang="{language}"><div id="app"><xpath-fallbacks :owner="p"></xpath-fallbacks></div></html>')
                page.add_script_tag(path=str(grid/'vue.js'))
                page.add_script_tag(path=str(grid/'xpath-locator.js'))
                page.add_style_tag(path=str(grid/'xpath-locator.css'))
                page.evaluate("window.vm = new Vue({el:'#app',data:{p:{xpath:'//old',allXPaths:['//reference']}}});void 0")
                page.click('summary')
                for path in ('//first','//second'):
                    page.click('.xp-add')
                    page.locator('.xp-item textarea').last.fill(path)
                page.locator('.xp-item').last.locator('button').nth(0).click()
                page.locator('.xp-item').first.locator('button').nth(2).click()
                page.locator('.xp-remove').last.click()
                self.assertEqual(page.evaluate('vm.p'),dict(xpath='//second',fallbackXPaths=['//old'],allXPaths=['//reference']))
                page.click('.xp-add')
                self.assertEqual(page.evaluate('vm.p.fallbackXPaths'), ['//old'])
                page.locator('.xp-item textarea').last.blur()
                self.assertEqual(page.locator('.xp-item').count(), 1)
            b.close()

    def test_full_designer(self):
        from playwright.sync_api import sync_playwright
        grid = ROOT / 'ElectronJS/src/taskGrid'
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=str(CHROME_DIR / 'chrome.exe'), headless=True)
            for page_name in ("FlowChart_CN.html", "FlowChart.html"):
                page = browser.new_page()
                page.set_default_timeout(5000)
                page.add_init_script("window.WebSocket=class{send(){} close(){}}")
                page.goto((grid / page_name).as_uri() + '?id=-1&wsport=9999')
                page.evaluate("""() => {
                    const node = {...root,index:1,option:8,title:"Loop", parameters:{...root.parameters,
                        loopType:2, pathList:"//old1\\n//old2",pathListFallbackXPaths:[["//a"],["//b"]]}};
                    nodeList.push(node);
                    Object.assign(app,{nodeType:8,loopType:2,nowNode:node});
                    app.index.nowNodeIndex=1;
                }""")
                page.evaluate("app.updatePathList('//old2\\n//old1')")
                self.assertEqual(page.evaluate("app.nowNode.parameters.pathListFallbackXPaths"), [["//b"],["//a"]])
                row = page.locator("details.xp-alternatives").first
                row.locator('summary').click()
                row.locator('.xp-item button').nth(2).click()
                self.assertEqual(page.evaluate("app.nowNode.parameters.pathList"), "//b\n//old1")
                page.evaluate("app.updatePathList('//old1')")
                self.assertEqual(page.evaluate("app.nowNode.parameters.pathListFallbackXPaths"), [["//a"]])
                page.close()
            browser.close()

if __name__ == '__main__':
    unittest.main(verbosity=2)
