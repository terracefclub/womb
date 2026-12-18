"""Local synthetic HTTP fixtures for the bounded website smoke load."""
import http.server
import json
import runpy
import subprocess
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

TOOL = Path(__file__).resolve().parents[2] / "tools/website-load-check"
CHECK = runpy.run_path(str(TOOL))


@contextmanager
def fixture(mode="ok"):
    markers = dict(CHECK["ROUTES"])
    barrier = threading.Barrier(2, timeout=2)
    stop = threading.Event()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if mode == "slow":
                stop.wait(1)
                return
            if mode == "concurrent":
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
            if mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "/")
                self.end_headers()
                return
            body = markers.get(self.path, b"missing") if mode != "wrong" else b"generic error"
            self.send_response(503 if mode == "error" else 200)
            self.send_header("Content-Type", "text/htmlever" if mode == "media" else "text/html")
            if mode == "duplicate":
                self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = False
        block_on_close = True

    server = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        yield server.server_port
    finally:
        stop.set()
        barrier.abort()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
        assert not thread.is_alive()


class WebsiteLoadCheck(unittest.TestCase):
    def test_success_and_concurrency(self):
        with fixture("concurrent") as port:
            result = CHECK["run"](port, 2, 2, 3, 10000)
        self.assertTrue(result["pass"])
        self.assertEqual(result["peak_concurrency"], 2)
        for route in result["routes"].values():
            self.assertEqual(route["ok"], 2)
            self.assertIsNotNone(route["p95_ms"])

    def test_status_redirect_and_wrong_content_fail(self):
        for mode, reason in (("redirect", "status"), ("error", "status"), ("wrong", "content"), ("media", "content"), ("duplicate", "protocol")):
            with self.subTest(mode=mode), fixture(mode) as port:
                result = CHECK["run"](port, 2, 1, 2, 10000)
                self.assertFalse(result["pass"])
                self.assertTrue(all(r["errors"] == {reason: 1} for r in result["routes"].values()))

    def test_timeout_is_bounded(self):
        with fixture("slow") as port:
            start = time.monotonic()
            result = CHECK["run"](port, 4, 1, 0.1, 10000)
            self.assertLess(time.monotonic() - start, 2)
            self.assertFalse(result["pass"])
            self.assertTrue(all(r["errors"] == {"timeout": 1} for r in result["routes"].values()))

    def test_missing_samples_budget_and_concurrency_fail(self):
        samples = [(path, ("ok", 5.0)) for path, _ in CHECK["ROUTES"]]
        summarize = CHECK["summarize"]
        self.assertTrue(summarize(samples, 1, 1, 1, 10)["pass"])
        self.assertFalse(summarize(samples[:-1], 1, 1, 1, 10)["pass"])
        self.assertFalse(summarize(samples, 1, 1, 1, 4)["pass"])
        near_budget = [(path, ("ok", 10.001)) for path, _ in CHECK["ROUTES"]]
        self.assertFalse(summarize(near_budget, 1, 1, 1, 10)["pass"])
        self.assertFalse(summarize(samples, 1, 1, 2, 10)["pass"])
        self.assertFalse(summarize(samples, 1, 4, 1, 10)["pass"])
        samples[0] = (samples[0][0], ("ok", float("nan")))
        self.assertFalse(summarize(samples, 1, 1, 1, 10)["pass"])

    def test_cli_masks_invalid_arguments(self):
        proc = subprocess.run([str(TOOL), "--synthetic", "--port", "private-value"],
                              capture_output=True, text=True, timeout=5)
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn("private-value", proc.stdout + proc.stderr)

    def test_cli_reports_only_aggregates(self):
        with fixture() as port:
            proc = subprocess.run([str(TOOL), "--synthetic", "--port", str(port),
                                   "--requests", "1", "--workers", "1"], capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        result = json.loads(proc.stdout)
        self.assertTrue(result["pass"])
        self.assertNotIn("127.0.0.1", proc.stdout)
        self.assertEqual(proc.stderr, "")


if __name__ == "__main__":
    unittest.main()
