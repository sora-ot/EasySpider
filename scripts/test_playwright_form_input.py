"""End-to-end contract for Excel-driven form filling in the Playwright executor.

This test never submits data to a public site.  A local HTTP fixture records
the values received by a JavaScript form, while the actual source executor
(``ExecuteStage/easyspider_executestage.py``) drives the bundled Chrome.
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from openpyxl import Workbook


ROOT = Path(__file__).resolve().parents[1]
EXECUTOR = ROOT / "ExecuteStage" / "easyspider_executestage.py"
CHROME = ROOT / "ElectronJS" / "chrome_win64" / "chrome.exe"


def base_parameters(**extra):
    value = {
        "history": 1, "tabIndex": 0, "useLoop": False, "xpath": "",
        "iframe": False, "wait": 0, "waitType": 0,
        "beforeJS": "", "beforeJSWaitTime": 0,
        "afterJS": "", "afterJSWaitTime": 0,
        "waitElement": "", "waitElementTime": 10,
        "waitElementIframeIndex": 0,
    }
    value.update(extra)
    return value


def node(index, parent, option, title, sequence, parameters, *, in_loop=False, node_type=0):
    return {
        "id": index, "index": index, "parentId": parent,
        "type": node_type, "option": option, "title": title,
        "sequence": sequence, "isInLoop": in_loop,
        "position": 0, "parameters": parameters,
    }


def form_task(url):
    graph = [
        node(0, 0, 0, "root", [1, 2], base_parameters(), node_type=-1),
        node(1, 0, 1, "打开本地表单", [], base_parameters(
            url=url, links=url, maxWaitTime=15,
            scrollType=0, scrollCount=1, scrollWaitTime=1)),
        node(2, 0, 8, "逐行填写表单", [3, 4, 5], base_parameters(
            loopType=3, pathList="", textList="__FROM_EXCEL__", code="",
            waitTime=0, exitCount=0, historyWait=0,
            breakMode=0, breakCode="", breakCodeWaitTime=0,
            scrollType=0, scrollCount=1, scrollWaitTime=1,
            skipCount=0, allXPaths=""), node_type=1),
        node(3, 2, 4, "填写姓名", [], base_parameters(
            useLoop=True, xpath="//input[@name='name']", iframe=False,
            wait=0.05, value="", index=1), in_loop=True),
        node(4, 2, 4, "填写电话", [], base_parameters(
            useLoop=True, xpath="//input[@name='phone']", iframe=False,
            wait=0.05, value="", index=2), in_loop=True),
        node(5, 2, 2, "提交表单", [], base_parameters(
            xpath="//button[@id='submit']", wait=0.2,
            scrollType=0, scrollCount=1, scrollWaitTime=1,
            clickWay=0, maxWaitTime=10, params=[], allXPaths=[]), in_loop=True),
    ]
    return {
        "id": 1, "name": "Playwright Excel form input test",
        "url": url, "links": url, "version": "0.6.5",
        "create_time": "2026-11-16T00:00:00+08:00",
        "desc": "local test", "containJudge": False,
        "inputParameters": [
            {"id": 0, "name": "urlList_0", "nodeId": 1,
             "nodeName": "打开本地表单", "value": url,
             "desc": "起始网址", "type": "text", "exampleValue": url},
            {"id": 1, "name": "loopText_1", "nodeId": 2,
             "nodeName": "逐行填写表单", "value": "__FROM_EXCEL__",
             "desc": "Excel每行一组数据", "type": "text",
             "exampleValue": "张三~13800000000"},
        ],
        "outputParameters": [], "graph": graph,
        "outputFormat": "csv", "saveName": "form_input_test",
        "saveThreshold": 10, "quitWaitTime": 0,
        "removeDuplicate": 0, "cloudflare": 0, "environment": 0,
        "browser": "chrome", "inputExcel": "",
    }


class FormHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _reply(self, body, content_type="text/html; charset=utf-8", status=200):
        raw = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/":
            return self._reply("""<!doctype html><meta charset='utf-8'>
              <title>Local Form Fixture</title>
              <form id='form'>
                <input name='name' autocomplete='off'>
                <input name='phone' autocomplete='off'>
                <button id='submit' type='button'>提交</button>
              </form><output id='status'></output>
              <script>
                document.getElementById('submit').onclick=async()=>{
                  const nameField=document.querySelector('input[name="name"]');
                  const phoneField=document.querySelector('input[name="phone"]');
                  const statusField=document.getElementById('status');
                  const body=new URLSearchParams({name:nameField.value, phone:phoneField.value});
                  const response=await fetch('/submit',{method:'POST',body});
                  statusField.textContent=await response.text();
                  nameField.value=''; phoneField.value='';
                };
              </script>""")
        if self.path == "/records":
            return self._reply(json.dumps(self.server.records, ensure_ascii=False), "application/json")
        return self._reply("Not found", status=404)

    def do_POST(self):
        if self.path != "/submit":
            return self._reply("Not found", status=404)
        length = int(self.headers.get("Content-Length", "0"))
        form = parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
        self.server.records.append({
            "name": form.get("name", [""])[0],
            "phone": form.get("phone", [""])[0],
        })
        return self._reply("accepted", "text/plain; charset=utf-8")


def start_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FormHandler)
    server.records = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def write_xlsx(path, url, rows):
    workbook = Workbook()
    sheet = workbook.active
    # Repeated headers are intentional. The executor merges each row into
    # one loop value such as ``张三~13800000000``.
    sheet.append(["urlList_0", "loopText_1", "loopText_1"])
    for index, (name, phone) in enumerate(rows):
        # Keep one start URL. Blank cells in later URL rows are ignored by the
        # executor's parameter loader, while the two repeated loop headers
        # remain aligned as row-wise name/phone pairs.
        sheet.append([url if index == 0 else None, name, phone])
    workbook.save(path)


def write_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["loopText_1", "loopText_1"])
        writer.writerows(rows)


def run_executor(task, sandbox, xlsx):
    instances = sandbox / "execution_instances"
    instances.mkdir(parents=True, exist_ok=True)
    task = json.loads(json.dumps(task, ensure_ascii=False))
    task["inputExcel"] = str(xlsx)
    task["id"] = 1
    (instances / "1.json").write_text(json.dumps(task, ensure_ascii=False), encoding="utf-8")
    (sandbox / "config.json").write_text(json.dumps({
        "webserver_address": "http://127.0.0.1", "webserver_port": 8074,
        "user_data_folder": "./user_data", "debug": False,
        "mysql_config_path": "./mysql_config.json",
        "absolute_user_data_folder": str(sandbox / "profile"),
    }, ensure_ascii=False), encoding="utf-8")
    log_path = sandbox / "executor.log"
    env = {**os.environ, "PYTHONIOENCODING": "utf-8",
           "EASYSPIDER_DATA_DIR": str(sandbox),
           "EASYSPIDER_CHROME_BINARY": str(CHROME)}
    command = [sys.executable, "-X", "utf8", str(EXECUTOR),
               "--ids", "[1]", "--read_type", "local", "--headless", "1",
               "--keyboard", "0", "--user_data", "0"]
    with log_path.open("wb") as stream:
        process = subprocess.Popen(command, cwd=sandbox, env=env,
                                   stdout=stream, stderr=subprocess.STDOUT)
        try:
            process.wait(timeout=120)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
            raise AssertionError(f"executor timeout: {log_path}")
    log = log_path.read_text(encoding="utf-8", errors="replace")
    return process.returncode, log


def main():
    if not EXECUTOR.is_file() or not CHROME.is_file():
        raise AssertionError(f"missing source executor or Chrome: {EXECUTOR}, {CHROME}")
    # Leave the middle phone cell blank. Every Excel input column must keep its
    # row position so 王五's phone cannot be paired with 李四 or dropped.
    rows = [("张三", "13800000000"), ("李四", None),
            ("王五", "13000000000")]
    server, thread = start_server()
    root = Path(tempfile.mkdtemp(prefix="easyspider-playwright-form-"))
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        task = form_task(base + "/")
        xlsx = root / "input.xlsx"
        write_xlsx(xlsx, base + "/", rows)
        returncode, log = run_executor(task, root / "xlsx-run", xlsx)
        # The executor can report a completed task while a page-side fetch is
        # still finishing; wait briefly for the fixture's request thread.
        deadline = time.monotonic() + 5
        while len(server.records) < len(rows) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert returncode == 0, log[-5000:]
        assert "Browser backend: Playwright" in log, "migration backend not confirmed"
        expected_records = [{"name": name, "phone": phone or ""} for name, phone in rows]
        assert server.records == expected_records, (
            server.records, log[-8000:])
        assert "已从Excel读取输入参数" in log or "Already read input parameters" in log, log[-5000:]

        # CSV is intentionally a separate compatibility check. The current
        # loader uses openpyxl.load_workbook and therefore accepts XLSX only.
        csv_path = root / "input.csv"
        write_csv(csv_path, rows)
        csv_error = None
        try:
            from openpyxl import load_workbook
            load_workbook(csv_path)
        except Exception as exc:
            csv_error = f"{type(exc).__name__}: {exc}"
        assert csv_error, "CSV unexpectedly accepted by the XLSX loader"
        report = {
            "passed": True, "backend": "Playwright", "rows_submitted": len(server.records),
            "records": server.records, "xlsx": str(xlsx), "csv_direct_input": "unsupported",
            "csv_loader_error": csv_error,
            "executor_log": str(root / "xlsx-run" / "executor.log"),
            "scope": "local form fixture; no public-site submission",
        }
        report_path = ROOT / "Docs" / "PLAYWRIGHT_FORM_INPUT_TEST_2026-11-16.md"
        report_path.write_text("# Playwright 迁移后表单填写测试\n\n"
            "结果：**通过**。\n\n"
            f"- 执行器：`{EXECUTOR}`\n- 浏览器后端：`Playwright`\n"
            f"- Excel 行数：{len(rows)}；服务端收到：{len(server.records)} 行\n"
            f"- 收到数据：`{json.dumps(server.records, ensure_ascii=False)}`\n"
            "- XLSX 输入参数读取、中文值、循环、两字段填写和 JavaScript 表单提交均通过。\n"
            f"- CSV 直接作为 `inputExcel`：不支持；底层 `openpyxl.load_workbook` 报 `{csv_error}`。\n"
            "- 测试未向公共网站提交数据。\n", encoding="utf-8")
        print(json.dumps({**report, "report": str(report_path)}, ensure_ascii=False, indent=2))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
