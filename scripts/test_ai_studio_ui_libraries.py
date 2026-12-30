"""Opt-in DeepSeek tests against real Vue/Element UI and React/Ant Design in a local origin.

Use a temporary prefix with npm install --ignore-scripts --prefix <prefix>
vue@2.7.16 element-ui@2.15.14 react@18.3.1 react-dom@18.3.1 dayjs@1.11.13 antd@5.27.6
Pass <prefix>/node_modules as --modules. No connection to a user account or production server.
"""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import sys
import threading
from urllib.parse import urlsplit

import test_ai_studio_live_deepseek as runner

CASES = {
    "form": "在演示表单的部门下拉框中选择研发二组，开启初始关闭的加急开关，在备注框填写 UI-42。点击预览，读取弹窗内回显的实际部门、加急状态和备注，输出一行。列名：部门、加急、备注。禁止改写界面、直接写状态或硬编码输出。",
    "pages": "按顺序采集列表的第1、2、3页全部数据，每页只采集一次，每条一行，末页也要采集。翻页时数据异步更新，要等新数据出现，不要读取表头。列名：编号、金额。不要请求接口或直接读取框架内部变量。",
    "calendar": "在地区级联选择器中逐级选择华东、安徽、合肥，再通过日期控件将日期设为2030年2月16日。只读回页面上已选结果区域显示的完整地区和日期，一行，列名：地区、日期。禁止直接写状态或改写界面。",
    "search": "在可搜索的仓库下拉框中查找并选择仓库083，读取页面下方结果区实际显示的仓库和库位码，输出一行。列名：仓库、库位码。不要读取框架内部变量或直接写状态。",
}
EXPECTED = {
    "form": [["研发二组", "是", "UI-42"]],
    "pages": [[f"R{i:02d}", str(100+i*7)] for i in range(1, 9)],
    "calendar": [["华东/安徽/合肥", "2030-02-16"]],
    "search": [["仓库083", "K-217"]],
}
COLUMNS = {"form": ["部门", "加急", "备注"], "pages": ["编号", "金额"],
           "calendar": ["地区", "日期"], "search": ["仓库", "库位码"]}
ASSETS = {
    "element": ["vue/dist/vue.min.js", "element-ui/lib/index.js", "element-ui/lib/theme-chalk/index.css"],
    "ant": ["react/umd/react.production.min.js", "react-dom/umd/react-dom.production.min.js",
            "dayjs/dayjs.min.js", "antd/dist/antd.min.js"],
}
FIXTURE = Path(__file__).with_name("ui_library_fixture.js")


def serve(lib, case, modules, out):
    assets = {"/"+name: modules/name for name in ASSETS[lib]}
    tags = "".join(f'<script src="{url}"></script>' if url.endswith(".js") else
                   f'<link rel="stylesheet" href="{url}">' for url in assets)
    if lib == "element":
        for ext in ("woff", "ttf"):
            font = f"element-ui/lib/theme-chalk/fonts/element-icons.{ext}"
            assets["/"+font] = modules/font
    for asset in assets.values():
        if not asset.is_file():
            raise FileNotFoundError(asset)
    assets["/app.js"] = FIXTURE
    page = f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
    <title>控件演示</title>{tags}
    <style>body{{margin:36px;font:16px sans-serif}}main{{width:720px}}section{{margin:18px 0}}
    label{{display:block;margin:8px 0}}output{{display:block;margin:10px 0}}</style>
    </head><body><div id="app"></div><script src="/app.js" data-library="{lib}" data-case="{case}"></script></body></html>"""
    lock = threading.Lock()
    events = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/":
                data, mime = page.encode(), "text/html; charset=utf-8"
            elif path in assets:
                data = assets[path].read_bytes()
                mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
            else:
                return self.send_error(404)
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            if self.path != "/audit" or not 1 <= int(self.headers.get("Content-Length", 0)) <= 1024:
                return self.send_error(400)
            event = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            with lock:
                events.append(event)
                (out/"ui-events.json").write_text(json.dumps(events, ensure_ascii=False), encoding="utf8")
            self.send_response(204)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, events


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", choices=ASSETS)
    parser.add_argument("scenario", choices=CASES)
    parser.add_argument("--modules", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--live", action="store_true", required=True)
    args, extras = parser.parse_known_args()
    lib, case, out = args.library, args.scenario, args.out.resolve()
    server, events = serve(lib, case, args.modules, out)
    url = f"http://127.0.0.1:{server.server_port}/"
    name = lib + "_" + case
    runner.TASKS[name] = (url, CASES[case])
    checks = []
    start_event = 0
    original_check = runner.check_task

    def before_replay(task, url):
        nonlocal start_event
        original_check(task, url)
        start_event = len(events)

    def verify(_, rows):
        values = [[str(v).strip() for v in r.values()] for r in rows]
        recorded = events[start_event:]
        latest = [e for e in recorded if e["doc"] == recorded[-1]["doc"]]
        states = [e["state"] for e in latest]
        correct = values == EXPECTED[case] and all(list(row) == COLUMNS[case] for row in rows)
        ui_ok = states == [1, 2, 3] if case == "pages" else bool(states) and states[-1] == EXPECTED[case][0]
        checks.append(dict(output_correct=correct, ui_correct=ui_ok, actual_states=states))
        (out/"independent-checks.json").write_text(json.dumps(checks, ensure_ascii=False, indent=2), encoding="utf8")
        return correct and ui_ok

    runner.check_task = before_replay
    runner.expected_rows = verify
    sys.argv = [sys.argv[0], name, "--live", "--out", str(out), *extras]
    try:
        runner.main()
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
