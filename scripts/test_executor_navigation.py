"""Exercise real task JSON through the CLI against a loopback-only HTTP fixture."""
from http.server import ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.parse import urlsplit, parse_qs

from test_playwright_form_input import FormHandler, form_task, run_executor, start_server, write_xlsx


class SearchHandler(FormHandler):
    def do_GET(self):
        parts = urlsplit(self.path)
        if parts.path == "/favicon.ico":
            return self._reply("", status=404)
        self.server.visits.append(self.path)
        # Record which page produced each submission, even with back/forward cache.
        current = parse_qs(parts.query).get("name", ["home"])[0]
        return self._reply(f"""<!doctype html><meta charset="utf-8">
            <title>Search</title><form action="/results">
            <input type="hidden" name="from" value="{current}">
            <input name="name" value="previous"><button id="submit">Search</button>
            </form>""")


class ExecutorNavigationTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), SearchHandler)
        self.server.visits = []
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.task = form_task(self.base + "/")
        self.task["inputParameters"] = []

    def execute(self):
        with tempfile.TemporaryDirectory(prefix="easyspider-navigation-") as root:
            code, log = run_executor(self.task, Path(root), "")
            self.assertEqual(code, 0, log[-1800:])
            self.assertIn("Browser backend: Playwright", log)
            self.assertNotIn("Traceback (most recent call last)", log)

    def test_issue_998_each_url_is_visited_once(self):
        self.task["links"] = self.base + "/one\r\n\n" + self.base + "/two\n" + self.base + "/three"
        self.task["graph"][0]["sequence"] = [1]
        self.execute()
        self.assertEqual(self.server.visits, ["/one", "/two", "/three"])

    def test_missing_links_uses_whole_url(self):
        self.task.pop("links")
        self.task["graph"][0]["sequence"] = [1]
        self.execute()
        self.assertEqual(self.server.visits, ["/"])

    def search(self, stay):
        loop = self.task["graph"][2]
        loop["sequence"] = [3, 5]
        loop["parameters"].update(textList="first\nsecond", historyWait=0.5)
        if stay:
            loop["parameters"]["stayOnPage"] = True
        self.execute()
        submissions = [parse_qs(urlsplit(path).query) for path in self.server.visits
                       if path.startswith("/results?")]
        self.assertEqual(submissions, [
            {"from": ["home"], "name": ["first"]},
            {"from": ["first" if stay else "home"], "name": ["second"]},
        ])

    def test_issue_1005_stay_on_search_results(self):
        self.search(True)

    def test_legacy_search_returns_to_start(self):
        self.search(False)


class ExcelRowTests(unittest.TestCase):
    def test_optional_middle_cell_does_not_shift_later_rows(self):
        server, thread = start_server()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/"
        rows = [("甲", "101"), ("乙", None), ("丙", "303")]
        with tempfile.TemporaryDirectory(prefix="easyspider-row-test-") as root:
            book = Path(root) / "input.xlsx"
            write_xlsx(book, url, rows)
            code, log = run_executor(form_task(url), Path(root), book)
            self.assertEqual(code, 0, log[-1800:])
            self.assertEqual(server.records, [{"name": n, "phone": p or ""} for n, p in rows])


if __name__ == "__main__":
    unittest.main(verbosity=2)
