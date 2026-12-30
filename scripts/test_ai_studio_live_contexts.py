"""Opt-in, independent DeepSeek acceptance tests. Only local synthetic data and temporary profiles."""
import argparse
import json
from unittest.mock import patch
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys
import threading
from urllib.parse import urlsplit, parse_qs

import test_ai_studio_live_deepseek as runner
import test_frame_context as fixture


class Site(fixture.Handler):
    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path != "/news":
            return super().do_GET()
        page = int(parse_qs(parsed.query).get("page", [0])[0])
        if page == 0:
            html = """<h1>新闻搜索</h1><input id="ww" placeholder="关键词">
                <input type="button" id="s_btn_wr" value="搜索"
                onclick="if(document.querySelector('#ww').value==='合肥') location.href='?page=1'">"""
        else:
            self.server.visits.append(page)
            html = "".join(
                f'<div class="c-container" tpl="news-normal"><h3 class="news-title">'
                f'<a href="/item/{page}/{i}">合肥资讯 {page}-{i}</a></h3></div>'
                for i in range(1, self.server.counts[page-1]+1))
            html += f'<div id="page"><strong><span class="pc">{page}</span></strong>'
            if page < len(self.server.counts):
                html += f'<a href="?page={page+1}">下一页</a>'
            html += '</div>'
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode())


def fault_case(base):
    """Run the L3 evidence collector against a collapsed frame, without a patch tool."""
    from maintenance.fault_explorer import explore_fault
    from settings import resolve_model_config
    from llm import ask_json
    provider, key, model = resolve_model_config({"provider": "deepseek"})
    if not key:
        raise RuntimeError("Configure DEEPSEEK_API_KEY first")
    base.mkdir(parents=True, exist_ok=False)
    url = fixture.home + "/mixed"
    path = [dict(type="shadow", css="x-panel"), dict(type="frame", css="iframe[name=report]"),
            dict(xpath="//iframe[@name='data']"), dict(type="shadow", css="record-list"),
            dict(type="shadow", css="x-details")]
    wf = dict(task_name="在订单面板明细页采集区域名称", start_url=url, steps=[
        dict(op="open", url=url, step_id="start"),
        dict(op="extract", fields=[dict(name="区域", frame_path=path, xpath="//li/em")], step_id="area")])
    decisions = []

    def ask(prompt, data):
        reply = ask_json(provider, key, model, prompt, data)
        decisions.append(reply.get("action", "summary"))
        print(decisions[-1], flush=True)
        return reply

    diag = dict(root_step_id="area", summary="区域采集为空。请查明是否缺了展开步骤，并验证区域文字是否出现。")
    # Force omission in the overview to exercise inspect_frame under a tight budget.
    with patch("preflight.semantic.TREE_BUDGET", 800):
        obs, page = explore_fault(wf, diag, dict(frame_path=path), {}, ask=ask, check=lambda:None,
                                  headless=True, profile=None, policy="low_risk", steps=7)
    ok = ("展开详情" not in obs["initial_tree"] and not obs.get("blocked_action")
          and decisions[0] == "inspect_frame" and decisions[-2:] == ["finish","summary"]
          and decisions.count("click") == 1 and page["snapshot_path"] == path
          and all(s in page["raw_html"] for s in ("北区","南区")) and "旁支" not in page["raw_html"])
    result = dict(model=model, actions=decisions, observations=obs, passed=ok)
    (base/"status.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    if not ok:
        raise SystemExit(1)


def has_pagination_loop(steps):
    def walk(items):
        for step in items:
            yield step
            yield from walk(step.get("steps", []))
            for branch in step.get("branches", []):
                yield from walk(branch.get("steps", []))

    for node in walk(steps):
        if node["op"] == "loop":
            actions = {item["op"] for item in walk(node["steps"])}
            if "click" in actions and actions.intersection({"extract", "extract_rows"}):
                return True
    return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=["news", "news_loop", "last", "mixed", "fault"])
    parser.add_argument("--live", required=True, action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pages", type=int, default=3, help="Page limit for news and news_loop")
    args, extra = parser.parse_known_args()
    if args.pages < 1 or (args.pages != 3 and args.case not in ("news", "news_loop")):
        parser.error("Use --pages with a positive page limit for news or news_loop")
    # Importing the fixture has already loaded the runtime with its own temporary root.
    import generic_runtime
    generic_runtime.BASE = args.out.resolve()
    servers = [ThreadingHTTPServer(("127.0.0.1",0), Site) for _ in range(2)]
    fixture.home, fixture.cross = [f"http://127.0.0.1:{s.server_port}" for s in servers]
    server = servers[0]
    server.visits = []
    server.counts = [3,3,2] if args.case == "last" else [10]*(args.pages+1)
    for s in servers:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    if args.case == "mixed":
        task = (fixture.home + "/mixed", "保持主页面不变，在嵌套的订单面板里找到明细页，点击一次展开详情。"
                "按原顺序逐行采集每个区域名称，并在每行重复读取展开按钮旁的实际点击次数。列名：区域、次数。")
    else:
        task = (fixture.home + "/news", f"搜索合肥，采集搜索结果前{args.pages}页全部新闻，每条新闻一行。列名：新闻标题、新闻链接。")
    if args.case == "news_loop":
        task = (task[0], task[1] + "必须用一个可重复执行的翻页循环处理各页，不要逐页展开成重复流程。")
    runner.TASKS[args.case] = task
    original_check = runner.check_task

    def before(task, url):
        original_check(task, url)
        if args.case == "news_loop" and not has_pagination_loop(task["v2Workflow"]["steps"]):
            raise ValueError("Missing a loop that contains both extraction and navigation")
        server.visits.clear()

    def expected(case, rows):
        if case == "mixed":
            return rows == [{"区域": name, "次数":"1"} for name in ("北区","南区")]
        titles = [(f"合肥资讯 {p}-{i}", f"/item/{p}/{i}")
                  for p, count in enumerate(server.counts[:args.pages], 1) for i in range(1, count+1)]
        actual = [(r.get("新闻标题"), r.get("新闻链接")) for r in rows]
        titles = [(name, fixture.home+path) for name, path in titles]
        print("Independent result", server.visits, len(actual), actual == titles, flush=True)
        return actual == titles and server.visits == list(range(1, args.pages+1))

    runner.check_task, runner.expected_rows = before, expected
    sys.argv = [sys.argv[0], args.case, "--live", "--out", str(args.out), *extra]
    try:
        if args.case == "fault":
            fault_case(args.out)
        else:
            runner.main()
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()
        fixture.tearDownModule()


if __name__ == "__main__":
    main()
