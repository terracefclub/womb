"""Run both roster scripts through the locked Google packages: a real service-account key signs, stand-ins answer."""
import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from google.auth import jwt

from stand_ins import serve

SCRIPTS = Path(__file__).resolve().parents[2] / "windmill/f/Membership"
MEMBER = {"name": "Example Member", "email": "member@example.invalid", "membership": "standard", "installments": 2}
HEADERS = ["unrelated", *MEMBER]
send = requests.adapters.HTTPAdapter.send


def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class GoogleSignInTests(unittest.TestCase):
    def setUp(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public = key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.claims, self.writes = [], []
        self.port = serve(self, self.google)
        self.account = {
            "type": "service_account", "project_id": "synthetic", "private_key_id": "synthetic", "client_id": "1",
            "client_email": "roster@synthetic.iam.gserviceaccount.com", "token_uri": f"http://127.0.0.1:{self.port}/token",
            "private_key": key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()).decode()}
        adapter = patch.object(requests.adapters.HTTPAdapter, "send", lambda *args, **kwargs: self.send(*args, **kwargs))
        adapter.start()
        self.addCleanup(adapter.stop)

    def send(self, adapter, request, **kwargs):
        # gspread's address for Sheets is fixed, so its requests go to the stand-in here. No other host is allowed.
        local = f"http://127.0.0.1:{self.port}/"
        request.url = request.url.replace("https://sheets.googleapis.com/", local)
        self.assertTrue(request.url.startswith(local))
        return send(adapter, request, **kwargs)

    def google(self, method, path, headers, body):
        if path == "/token":
            form = parse_qs(body.decode())
            self.claims.append(jwt.decode(form["assertion"][0], certs=self.public,
                                          audience="https://oauth2.googleapis.com/token"))
            return 200, {"access_token": "synthetic-access", "expires_in": 3600, "token_type": "Bearer"}
        if headers["Authorization"] != "Bearer synthetic-access":
            return 401, {"error": {"code": 401, "message": "unauthenticated"}}
        path = unquote(urlsplit(path).path).removeprefix("/v4/spreadsheets/synthetic-roster")
        if method == "POST":
            self.writes.append((path, json.loads(body)))
            return 200, {"replies": [{}, {}]}
        if path.startswith("/values/"):
            return 200, {"range": "Roster!A1:E1", "majorDimension": "ROWS", "values": [HEADERS]}
        return 200, {"properties": {"title": "Fixture"}, "sheets": [{"properties": {
            "sheetId": 0, "title": "Roster", "index": 0, "gridProperties": {"rowCount": 20, "columnCount": 10}}}]}

    def test_replay_safe_script_signs_in_and_writes(self):
        # Windmill passes the key as text, the form a variable has.
        result = load("record_completed_membership").main(87, MEMBER, "synthetic-roster", "Roster", json.dumps(self.account))
        self.assertEqual(result, {"status": "recorded"})
        [(path, body)] = self.writes
        self.assertEqual((path, len(body["requests"])), (":batchUpdate", 2))
        self.assertEqual([claim["iss"] for claim in self.claims], [self.account["client_email"]])

    def test_original_script_converts_its_old_credentials_signs_in_and_writes(self):
        result = load("merge_records_to_google_sheet").main([MEMBER], "synthetic-roster", "Roster", self.account)
        self.assertEqual(result["rows_added"], 1)
        [(path, body)] = self.writes
        self.assertTrue(path.endswith(":append"))
        self.assertEqual(body["values"], [["", *map(str, MEMBER.values())]])
        self.assertEqual([claim["iss"] for claim in self.claims], [self.account["client_email"]])


if __name__ == "__main__":
    unittest.main()
