"""Compile and replay the pagination example sent to the model. No model key required."""
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ElectronJS" / "ai_studio"))
import generic_runtime
from advanced_options import enforce_native
from generic_agent import PLAN_SYSTEM, SYSTEM
from generic_workflow import compile_generic_workflow
from pagination_prompt import PAGINATION_EXAMPLE, PAGINATION_PLAN
from preflight.explorer import PLANNER


class Catalog(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if not self.path.startswith("/catalog/"):
            return self.send_error(404)
        page = int(self.path.split("/")[-1])
        self.server.visits.append(page)
        rows = "".join(f"<article><h2>{page}-{i}</h2></article>" for i in (1, 2))
        link = f'<a rel="next" href="/catalog/{page+1}">More</a>' if page < self.server.pages else ""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(f'<main>{rows}</main><nav><span aria-current="page">{page}</span>{link}</nav>'.encode())


class PaginationTest(unittest.TestCase):
    def test_plans_remain_descriptive(self):
        for prompt in (PLAN_SYSTEM, PLANNER):
            self.assertIn(PAGINATION_PLAN, prompt)
            self.assertNotIn(PAGINATION_EXAMPLE, prompt)
        self.assertIn(PAGINATION_EXAMPLE, SYSTEM)

    def test_native_example_stops_at_limit_or_last_page(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), Catalog) as site, tempfile.TemporaryDirectory() as tmp, \
                patch.object(generic_runtime, "BASE", Path(tmp)):
            url = f"http://127.0.0.1:{site.server_port}/catalog/1"
            steps = [dict(op="open", url=url), json.loads(PAGINATION_EXAMPLE)]
            enforce_native(steps)
            task = compile_generic_workflow(dict(task_name="目录", start_url=url, steps=steps))
            loops = [n["parameters"] for n in task["graph"] if n["option"] == 8]
            self.assertEqual([n["loopType"] for n in loops], [0, 1])
            self.assertEqual(loops[0]["exitCount"], 4)
            self.assertEqual(sum(n["option"] == 2 for n in task["graph"]), 1)
            threading.Thread(target=site.serve_forever, daemon=True).start()
            try:
                for total in (5, 2):
                    with self.subTest(available_pages=total):
                        site.pages, site.visits = total, []
                        result = generic_runtime.run_task(task, headless=True, timeout=75)
                        self.assertTrue(result["ok"], result["errors"][:2])
                        pages = list(range(1, min(4, total)+1))
                        self.assertEqual(site.visits, pages)
                        self.assertEqual(result["rows"], [{"名称":f"{p}-{i}"} for p in pages for i in (1, 2)])
            finally:
                site.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
