"""The outside world of the promotion test's Windmill jobs. Every run is written down here,
where no restore of a database reaches it, so a job that ran twice shows twice."""
import http.server
from pathlib import Path

RUNS = Path('/root/job-runs')
# A job that waits for this file keeps the worker busy until the test lets it go.
RELEASE = Path('/run/promotion-test-release')


class Jobs(http.server.BaseHTTPRequestHandler):
    def answer(self, status):
        self.send_response(status)
        self.end_headers()

    def do_GET(self):
        self.answer(200 if RELEASE.exists() else 404)

    def do_POST(self):
        with RUNS.open('a') as runs:
            runs.write(self.path[1:] + '\n')
        self.answer(200)

    def log_message(self, *_):
        pass


http.server.ThreadingHTTPServer(('127.0.0.1', 18950), Jobs).serve_forever()
