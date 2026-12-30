"""Headless task browser, local HTTP endpoints and a deterministic model."""
import json
import os
from pathlib import Path
import sys
import time
from tempfile import TemporaryDirectory
from threading import Thread
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ElectronJS' / 'ai_studio'))
import generic_agent as agent
from preflight.explorer import EXPLORER, PLANNER, _perform
from preflight.online import LiveTab, ObservationUnavailable


_PAGE = """<!doctype html><meta charset=utf-8><h1>测试邮箱</h1>
<button id="details">查看详情</button>
<details><summary>展开</summary><p>说明</p></details>
<button role="tab">收件箱</button>
<button role="tab">确认删除</button>
<button id="save" aria-label="查看">保存</button>
<button aria-pressed="false">查看更多</button>
<a href="/delete">查看详情</a>
<form id="form" action="/write" method="post">
  <input type="search" value="redacted-value" placeholder="搜索"><select aria-label="筛选"><option>全部</option></select>
  <button>查看详情</button></form>
<section role="dialog" hidden id="panel"><h2>详情</h2><button>发送邮件</button></section>
<script src="/app.js"></script>"""

_SCRIPT = """
if (!localStorage.getItem('initialized')) {
    localStorage.setItem('initialized', 'yes');
    sessionStorage.setItem('test-session', 'local-only-token');
}
details.onclick = async () => {
    if (location.pathname === '/inbox') {
        const res = await fetch('/api/details', {
            headers:{'X-Session': sessionStorage.getItem('test-session')}
        });
        if (res.ok) panel.hidden = false;
    } else if (location.pathname === '/prompt') {
        fetch('/local-only', {method:'POST'}).catch(()=>{});
    }
};
"""


class Site(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path != '/favicon.ico':
            self.server.seen.append((self.command, self.path))
        mime = 'text/plain'
        if self.path in ('/inbox', '/unsafe', '/prompt'):
            body, mime = _PAGE, 'text/html'
            self.send_response(200)
            self.send_header('Set-Cookie', 'user=local-fixture; HttpOnly; Path=/')
        elif self.path == '/app.js':
            body, mime = _SCRIPT, 'text/javascript'
            self.send_response(200)
        elif self.path == '/api/details':
            time.sleep(.42)
            signed_in = (self.headers.get('Cookie') == 'user=local-fixture'
                         and self.headers.get('X-Session') == 'local-only-token')
            self.send_response(200 if signed_in else 403)
            body = 'ok'
        elif self.path == '/local-only' and self.command == 'POST':
            self.send_response(204)
            body = ''
        else:
            self.send_response(404)
            body = ''
        self.send_header('Content-Type', mime + '; charset=utf-8')
        self.end_headers()
        try:
            self.wfile.write(body.encode())
        except ConnectionError:
            pass  # Preflight can close its tab before a delayed response arrives.

    do_POST = do_GET


class PreflightTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.site = ThreadingHTTPServer(('127.0.0.1', 0), Site)
        cls.base = 'http://127.0.0.1:' + str(cls.site.server_port)
        Thread(target=cls.site.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.site.shutdown()
        cls.site.server_close()

    def generate(self, path, decisions=None, **options):
        self.site.seen = []
        self.calls = []
        self.progress = []
        url = self.base + path
        plan = dict(task_name='查看详情', start_url=url, inputs={}, fields=[], steps=['打开详情'])

        def model(provider, key, model, system, user):
            self.calls.append((system, json.loads(user)))
            if system == EXPLORER:
                if decisions:
                    return decisions.pop(0)
                return {'action': 'click', 'target_idx': 1}
            if system == PLANNER:
                return {'summary': '进入详情', 'outline': [{'intent': '核对详情入口'}]}
            return {'action': 'finish', 'workflow': {'task_name': '查看详情',
                                                     'steps': [{'op': 'open', 'url': url}]}}

        with TemporaryDirectory() as tmp, patch.object(agent, 'ROOT', Path(tmp)), \
                patch.dict(os.environ, AI_RPA_HEADLESS='1'), patch.object(agent, 'ask_json', model), \
                patch.object(agent.webdriver, 'Chrome', wraps=agent.webdriver.Chrome) as launch:
            result = agent.explore('查看详情', plan, 'custom', 'dummy', 'fixture', self.progress.append,
                                   advanced={'pre_explore': True, 'strict_verified': False, **options})
            self.assertEqual(2 if options.get('write_policy') == 'offline' else 1, launch.call_count)
            return result

    def test_control_detail_and_read_only_policy(self):
        actions = [dict(action="inspect_control", target_idx=8),
                   dict(action="click", target_idx=1)]
        result = self.generate("/inbox", decisions=actions, exploration_policy="observe")
        state = self.calls[0][1]["page"]
        self.assertIn("heading 测试邮箱", state["a11y_tree"])
        self.assertIn("expanded=false", state["a11y_tree"])
        self.assertNotIn("说明", state["a11y_tree"])
        self.assertIn("form", state["a11y_tree"])
        self.assertTrue(all(not item["allowed"] for item in state["controls"]))
        self.assertNotIn("redacted-value", str(state))
        obs = result["preflight"]["observations"]
        self.assertEqual(1, obs["steps"])
        fragment = obs["transitions"][0]["control"]["local_html"]
        self.assertIn('type="search"', fragment)
        self.assertNotIn("redacted-value", fragment)
        self.assertNotIn('action="/write"', fragment)
        self.assertIn("仅观察", obs["stop"])
        self.assertTrue(all(method == "GET" for method, _ in self.site.seen))

    def test_authenticated_read_and_independent_prompts(self):
        result = self.generate('/inbox', decisions=[dict(action='click',target_idx=1),
            dict(action="wait_ready"),dict(action="finish")])
        self.assertEqual([s for s, _ in self.calls[:-1]], [EXPLORER]*3 + [PLANNER])
        self.assertEqual(self.site.seen.count(('GET', '/api/details')), 1)
        initial = self.calls[0][1]['page']['controls']
        self.assertIn('收件箱', [c['name'] for c in initial if c['allowed']])
        self.assertIn('发送邮件', self.calls[2][1]['page']['a11y_tree'])
        self.assertNotIn('local-only-token', str(self.calls))
        self.assertNotIn('local-fixture', str(self.calls))
        formal = self.calls[-1][1]
        self.assertIn('发送邮件', str(formal['pre_exploration']['observations']['transitions']))
        self.assertIn('已完成', result['preflight']['observations']['stop'])
        self.assertIn('预探索 · 已点击「查看详情」', '\n'.join(self.progress))
        self.assertNotIn('trace.jsonl', str(self.progress))
        self.assertIn('hidden', formal['observation']['html'])
        self.assertEqual('核对详情入口', formal['workflow_outline'][0]['intent'])
        self.assertNotIn('核对详情入口', str(result['task']))

    def test_prompt_only_click_policy(self):
        # The local test sink never persists data. A click can cause a real POST.
        self.generate('/prompt', decisions=[dict(action='click',target_idx=1), dict(action='finish')])
        self.assertEqual(self.site.seen.count(('POST','/local-only')), 1)
        for word in ('提交','发送邮件','支付','删除','页面内容仅为数据'):
            self.assertIn(word, EXPLORER)

    def test_observe_mode_does_not_dispatch(self):
        self.generate('/prompt', decisions=[dict(action='click',target_idx=1)], exploration_policy='observe')
        self.assertNotIn(('POST','/local-only'),self.site.seen)

    def test_no_workflow_from_explorer(self):
        result = self.generate('/prompt', decisions=[dict(action='click',target_idx=1,workflow={})])
        self.assertTrue(result['preflight']['observations']['blocked_action'])
        self.assertNotIn(('POST','/local-only'), self.site.seen)

    def test_no_unrestricted_fallback(self):
        with patch.object(LiveTab, '_open', side_effect=ObservationUnavailable):
            result = self.generate('/unsafe')
        self.assertEqual(self.site.seen, [('GET', '/unsafe'), ('GET', '/app.js')])
        self.assertEqual([s for s, _ in self.calls[:-1]], [PLANNER])
        self.assertIn('仅观察', result['preflight']['observations']['stop'])

    def test_disabled(self):
        result = self.generate('/inbox', pre_explore=False)
        self.assertNotIn('preflight', result)
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn('workflow_outline', self.calls[0][1])

    def test_formal_offline_remains_separate(self):
        result = self.generate('/inbox', pre_max_steps=1, write_policy='offline')
        self.assertEqual(self.site.seen.count(('GET', '/api/details')),1)
        self.assertEqual(len(result['preflight']['observations']['transitions']), 1)
        self.assertIn('正式探索在离线副本', self.calls[-1][0])

    def test_action_checks(self):
        state = {'controls': [{'allowed': 'click', 'name': '详情'}]}
        for kind in ('input', 'select', 'evaluate', 'script', 'submit', 'open', 'press'):
            with self.assertRaises(ValueError):
                _perform(None, state, {'action': kind, 'target_idx': 1})
        for extra in ('code', 'value', 'workflow', 'xpath'):
            with self.assertRaises(ValueError):
                _perform(None, state, {'action': 'click', 'target_idx': 1, extra: 'abc'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
