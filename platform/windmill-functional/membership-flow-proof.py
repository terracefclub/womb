"""Runs only in the disposable membership guest: one signed document, delivered three times, through the real flow."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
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
# Google's address is fixed in gspread, so the script's requests go to the stand-in below instead.
SHEETS_SHIM = '''

import requests
from google.auth.credentials import AnonymousCredentials


class StandIn(requests.Session):
    def send(self, request, **kwargs):
        assert request.url.startswith("https://sheets.googleapis.com/")
        request.url = request.url.replace("https://sheets.googleapis.com", "http://127.0.0.1:%d")
        return super().send(request, **kwargs)


gspread.service_account_from_dict = lambda *args, **kwargs: gspread.Client(AnonymousCredentials(), session=StandIn())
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


class Sheets(BaseHTTPRequestHandler):
    """One tab whose metadata IDs are unique, as Google documents them."""
    headers_row, rows, markers, writes = ["unrelated", *MEMBER], [], {}, []

    def reply(self, status, value):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(value).encode())

    def do_GET(self):
        path = self.path.split("?")[0].removeprefix("/v4/spreadsheets/synthetic-roster")
        if path == "":
            self.reply(200, {"properties": {"title": "Fixture"}, "sheets": [{"properties": {
                "sheetId": 0, "title": "Sophomores 2026", "index": 0, "gridProperties": {"rowCount": 20, "columnCount": 10}}}]})
        elif path.startswith("/values/"):
            self.reply(200, {"range": "A1:E1", "majorDimension": "ROWS", "values": [self.headers_row]})
        else:
            marker = self.markers.get(path.removeprefix("/developerMetadata/"))
            self.reply(200 if marker else 404, marker or {"error": {"code": 404, "message": "absent"}})

    def do_POST(self):
        marker, row = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["requests"]
        marker = marker["createDeveloperMetadata"]["developerMetadata"]
        self.writes.append(marker["metadataId"])
        if str(marker["metadataId"]) in self.markers:
            return self.reply(400, {"error": {"code": 400, "message": "duplicate metadata id"}})
        self.markers[str(marker["metadataId"])] = marker
        self.rows.extend(row["appendCells"]["rows"])
        self.reply(200, {"replies": [{}, {}]})

    def log_message(self, *args):
        pass


def stored():
    """How many places in Windmill's database hold the member's address."""
    query = "SELECT (SELECT count(*) FROM v2_job WHERE args::text LIKE '%example.invalid%')" \
            " + (SELECT count(*) FROM v2_job_completed WHERE result::text LIKE '%example.invalid%')" \
            " + (SELECT count(*) FROM job_logs WHERE logs LIKE '%example.invalid%')"
    return int(subprocess.run(["psql", "-XAtq", "-h", "127.0.0.1", "-U", "windmill", "-c", query],
                              check=True, capture_output=True, text=True).stdout)


documenso, sheets = HTTPServer(("127.0.0.1", 0), Documenso), HTTPServer(("127.0.0.1", 0), Sheets)
for server in (documenso, sheets):
    threading.Thread(target=server.serve_forever, daemon=True).start()
token = ok("POST", "/auth/login", {"email": "admin@windmill.dev", "password": "changeme"})
ok("POST", "/workspaces/create", {"id": "terrace", "name": "terrace"})
ok("POST", f"{WORKSPACE}/folders/create", {"name": "Membership"})
for name, value in (("documenso_api_key_auth", WEBHOOK_SECRET), ("documenso_api_token", DOCUMENSO_TOKEN),
                    ("documenso_url", f"http://127.0.0.1:{documenso.server_port}"),
                    ("membership_spreadsheet_id", "synthetic-roster"), ("gdrive_creds", "{}")):
    ok("POST", f"{WORKSPACE}/variables/create",
       {"path": f"f/Membership/{name}", "value": value, "is_secret": name != "documenso_url", "description": ""})
ok("POST", f"{WORKSPACE}/resources/create", load("resource"))
script = load("script")
ok("POST", f"{WORKSPACE}/scripts/create", {**script, "content": script["content"] + SHEETS_SHIM % sheets.server_port})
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


def deliver(body, times=1):
    global token
    token = None
    jobs = [ok("POST", route, body, {"X-Documenso-Secret": WEBHOOK_SECRET}).strip('"') for _ in range(times)]
    token = admin
    return [finished(job) for job in jobs]


# Two deliveries at once, then a later one: every run succeeds and there is one row.
for run in deliver(webhook, 2) + deliver(webhook):
    assert run["success"] is True, json.dumps({key: run.get(key) for key in ("result", "flow_status")})[:6000]
    assert run["result"][0] == {"status": "recorded"}, run["result"]
values = [{"numberValue" if name == "installments" else "stringValue": value} for name, value in MEMBER.items()]
assert Sheets.rows == [{"values": [{}, *({"userEnteredValue": value} for value in values)]}], Sheets.rows
assert Sheets.writes == [87] * 3 and Documenso.requests == [True] * 3
# The payment email is unfinished: its step must be skipped, not merely fail.
[email] = [job for job in run["flow_status"]["modules"][1]["flow_jobs"]
           if '"skipped": true' in json.dumps(finished(job)["flow_status"])]
unfinished = {**webhook, "payload": {**webhook["payload"], "status": "PENDING"}}
[run] = deliver(unfinished)
assert run["success"] is False and Documenso.requests == [True] * 3
# Runs keep what they handled, failed or not, until Windmill's retention period ends.
assert stored() > 0
ok("POST", "/settings/global/retention_period_secs", {"value": 1})
deadline = time.monotonic() + 240
while stored():
    assert time.monotonic() < deadline, f"{stored()} records still hold the member's address"
    time.sleep(5)
print("Membership flow: three deliveries of one signed document made one roster row, and retention removed the runs' data.")
