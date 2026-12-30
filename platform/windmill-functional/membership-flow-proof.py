"""Runs only in the disposable membership guest: one signed document through the real flow."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import threading
import time
import urllib.error
import urllib.request

BUNDLE = Path(sys.argv[1])
API = "http://127.0.0.1:8000/api"
WORKSPACE = "/w/terrace"
WEBHOOK_SECRET, DOCUMENSO_TOKEN = "synthetic-webhook-secret", "synthetic-api-token"
MEMBER = {"name": "Example Member", "email": "member@example.invalid", "membership": "sophomore", "installments": 2}
# Same path and arguments as the Google Sheets step, which cannot run offline.
SHEETS = '''def main(records: list, spreadsheet_id: str, sheet_name: str, service_account_json: str):
    return {"records": records, "sheet": [spreadsheet_id, sheet_name]}
'''
token = None


def load(name):
    return json.loads((BUNDLE / f"{name}.json").read_text())


def call(method, path, body=None, headers=None):
    headers = {"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {}), **(headers or {})}
    request = urllib.request.Request(API + path, None if body is None else json.dumps(body).encode(), headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def ok(*args):
    status, text = call(*args)
    assert status in (200, 201), (args[:2], status, text[:500])
    return text


def finished(job):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        status, text = call("GET", f"{WORKSPACE}/jobs_u/completed/get/{job}")
        if status == 200:
            return json.loads(text)
        time.sleep(0.5)
    raise AssertionError(f"job did not finish: {call('GET', f'{WORKSPACE}/jobs_u/get/{job}')[1][:3000]}")


class Documenso(BaseHTTPRequestHandler):
    envelope, requests = load("documenso-envelope"), []

    def do_GET(self):
        allowed = (self.path == f"/api/v2/envelope/{self.envelope['id']}"
                   and self.headers["Authorization"] == f"Bearer {DOCUMENSO_TOKEN}")
        self.requests.append(allowed)
        self.send_response(200 if allowed else 401)
        self.end_headers()
        if allowed:
            self.wfile.write(json.dumps(self.envelope).encode())

    def log_message(self, *args):
        pass


documenso = HTTPServer(("127.0.0.1", 0), Documenso)
threading.Thread(target=documenso.serve_forever, daemon=True).start()
token = ok("POST", "/auth/login", {"email": "admin@windmill.dev", "password": "changeme"})
ok("POST", "/workspaces/create", {"id": "terrace", "name": "terrace"})
ok("POST", f"{WORKSPACE}/folders/create", {"name": "Membership"})
for name, value in (("documenso_api_key_auth", WEBHOOK_SECRET), ("documenso_api_token", DOCUMENSO_TOKEN),
                    ("documenso_url", f"http://127.0.0.1:{documenso.server_port}"),
                    ("membership_spreadsheet_id", "synthetic-roster"), ("gdrive_creds", "{}")):
    ok("POST", f"{WORKSPACE}/variables/create",
       {"path": f"f/Membership/{name}", "value": value, "is_secret": name != "documenso_url", "description": ""})
ok("POST", f"{WORKSPACE}/resources/create", load("resource"))
ok("POST", f"{WORKSPACE}/scripts/create", {"path": "f/Membership/merge_records_to_google_sheet", "summary": "", "description": "",
                                         "content": SHEETS, "language": "python3", "lock": "# py: 3.12\n"})
ok("POST", f"{WORKSPACE}/flows/create", load("flow"))
ok("POST", f"{WORKSPACE}/http_triggers/create", load("trigger"))

admin, token = token, None
webhook = load("documenso-webhook")
route = "/r/f/Membership/documenso"
deadline = time.monotonic() + 60
while call("POST", route, webhook, {"X-Documenso-Secret": "synthetic-wrong-secret"})[0] == 404:
    assert time.monotonic() < deadline, "the HTTP route never appeared"
    time.sleep(1)
status, text = call("POST", route, webhook, {"X-Documenso-Secret": "synthetic-wrong-secret"})
assert status == 401, (status, text[:300])
job = ok("POST", route, webhook, {"X-Documenso-Secret": WEBHOOK_SECRET}).strip('"')
token = admin
run = finished(job)
assert run["success"] is True, json.dumps({key: run.get(key) for key in ("result", "flow_status")})[:6000]
assert run["result"][0] == {"records": [MEMBER], "sheet": ["synthetic-roster", "Sophomores 2026"]}, run["result"]
assert Documenso.requests == [True]
# The payment email is unfinished: its step must be skipped, not merely fail.
[email] = [job for job in run["flow_status"]["modules"][1]["flow_jobs"]
           if '"skipped": true' in json.dumps(finished(job)["flow_status"])]
unfinished = {**webhook, "payload": {**webhook["payload"], "status": "PENDING"}}
token = None
job = ok("POST", route, unfinished, {"X-Documenso-Secret": WEBHOOK_SECRET}).strip('"')
token = admin
assert finished(job)["success"] is False and Documenso.requests == [True]
print("Membership flow: one signed document reached the roster step with its signed choices.")
