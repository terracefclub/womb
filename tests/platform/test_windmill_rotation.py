#!/usr/bin/env python3
"""tools/windmill-rotation.py against one made-up server standing in for Windmill, GitLab and Google."""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
import urllib.parse

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("rotation", ROOT / "tools/windmill-rotation.py")
rotation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rotation)

LEAKED = "L" * 64
EMAIL = "robot@synthetic.iam.gserviceaccount.com"


def private_key():
    return subprocess.run(["openssl", "genrsa", "2048"], capture_output=True, check=True).stdout.decode()


def google(key_id, pem):
    return json.dumps({"type": "service_account", "client_email": EMAIL, "private_key_id": key_id, "private_key": pem})


class State:
    def __init__(self, pem):
        self.key = LEAKED
        self.writes = []
        self.variables = {
            rotation.GOOGLE_VAR: google("old-id", pem),
            rotation.GITLAB_VAR: "https://oauth2:glpat-old-synthetic@gitlab.com/x.git",
            rotation.SMTP_VAR: json.dumps({"user": "a@example.org", "password": "old-mail-password"}),
            rotation.DOCUMENSO_VAR: "old-webhook-secret",
            rotation.SHEET_VAR: "sheet-1",
        }
        self.plain = {rotation.SHEET_VAR}
        self.tokens = {"glpat-old-synthetic": "2026-02-09T00:00:00Z"}
        self.google_ids = {"old-id"}
        self.repositories = [{"git_repo_resource_path": "$res:f/Membership/gitlab",
                              "settings": {"include_type": ["script", "key"]}}]
        self.authentication = "api_key"
        self.shared_types = []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, value=None):
        body = b"" if value is None else json.dumps(value).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_any(self):
        state = self.server.state
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = urllib.parse.urlsplit(self.path).path
        prefix = f"/api/w/{rotation.WORKSPACE}/"
        if path.startswith(prefix):
            if self.headers["Authorization"] != "Bearer admin-token":
                return self.reply(401)
            path = path[len(prefix):]
            if path == "workspaces/encryption_key":
                return self.reply(200, {"key": state.key})
            if path == "workspaces/get_settings":
                return self.reply(200, {"git_sync": {"repositories": state.repositories,
                                                "include_type": state.shared_types}})
            if path == "workspaces/delete_git_sync_repository":
                state.repositories = []
                return self.reply(200, {})
            if path == "variables/list":
                return self.reply(200, [{"path": p, "is_secret": p not in state.plain} for p in state.variables])
            if path == "resources/list":
                return self.reply(200, [{"path": "f/Membership/gitlab", "resource_type": "git_repository"}])
            if path.startswith("variables/get_value/"):
                return self.reply(200, state.variables[path.split("get_value/")[1]])
            if path.startswith("variables/get/"):
                return self.reply(200, {"is_secret": path.split("get/")[1] not in state.plain})
            if path.startswith("variables/update/"):
                name = path.split("update/")[1]
                state.writes.append(name)
                state.variables[name] = json.loads(raw)["value"]
                return self.reply(200, "ok")
            if path.startswith("http_triggers/get/"):
                return self.reply(200, {"authentication_method": state.authentication, "route_path": "hook"})
            if path.startswith("resources/get_value/"):
                return self.reply(200, {"api_key_header": "X-Secret"})
        if path == "/api/v4/personal_access_tokens/self":
            token = self.headers["PRIVATE-TOKEN"]
            if token not in state.tokens:
                return self.reply(401)
            if self.command == "DELETE":
                del state.tokens[token]
                return self.reply(204)
            return self.reply(200, {"active": True, "created_at": state.tokens[token]})
        if path == "/token":
            return self.reply(200, {"access_token": "synthetic-access"})
        if path.startswith("/sheets/"):
            return self.reply(200, {"spreadsheetId": "sheet-1"})
        if path.startswith("/certs/"):
            return self.reply(200, {key: "certificate" for key in state.google_ids})
        if path == f"/api/r/{rotation.WORKSPACE}/hook":
            return self.reply(401 if self.headers["X-Secret"] != state.variables[rotation.DOCUMENSO_VAR] else 200)
        return self.reply(404)

    do_GET = do_POST = do_DELETE = handle_any


class RotationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old_pem, cls.new_pem = private_key(), private_key()

    def setUp(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.state = self.state = State(self.old_pem)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        self.mail = []
        for name, value in {"WINDMILL": base, "GITLAB": base, "GOOGLE_TOKEN": f"{base}/token",
                            "SHEETS": f"{base}/sheets", "CERTS": f"{base}/certs",
                            "PUBLIC_KEY_SHA256": hashlib.sha256(LEAKED.encode()).hexdigest(),
                            "smtp_login": lambda user, password: self.mail.append(password)}.items():
            patcher = mock.patch.object(rotation, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        environment = mock.patch.dict(os.environ, {"WINDMILL_TOKEN": "admin-token"})
        environment.start()
        self.addCleanup(environment.stop)

    def run_tool(self, *argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = rotation.main(list(argv))
        text = output.getvalue()
        secrets = [LEAKED, "admin-token", "glpat-old-synthetic", "old-mail-password", "old-webhook-secret", "PRIVATE KEY",
                   "synthetic-access", "new-mail-password", *self.state.variables.values()]
        for secret in secrets:
            if secret != "sheet-1":
                self.assertNotIn(secret, text)
        return code, text

    def test_whole_procedure_passes(self):
        record = self.directory / "before.json"
        code, text = self.run_tool("status")
        self.assertEqual(code, 0, text)
        self.assertIn("STILL THE PUBLIC ONE", text)
        self.assertIn("publishes the key", text)
        self.assertEqual(self.run_tool("snapshot", str(record))[0], 0)
        self.assertEqual(record.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.run_tool("snapshot", str(record))[0], 1)

        self.assertEqual(self.run_tool("retire-git-sync")[0], 0)
        self.assertEqual((self.state.repositories, self.state.tokens), ([], {}))
        self.assertEqual(self.run_tool("retire-git-sync")[0], 0)
        new = self.directory / "new.json"
        new.write_text(google("new-id", self.new_pem))
        code, text = self.run_tool("set-google-key", str(new))
        self.assertEqual(code, 0, text)
        with mock.patch.object(rotation.getpass, "getpass", return_value="new-mail-password"):
            self.assertEqual(self.run_tool("set-smtp-password")[0], 0)
        with mock.patch.object(rotation.subprocess, "run", side_effect=OSError):
            self.assertEqual(self.run_tool("set-documenso-secret")[0], 0)

        code, text = self.run_tool("verify", str(record))
        self.assertEqual(code, 1, text)
        self.assertEqual([line for line in text.splitlines() if line.startswith("FAIL")],
                         ["FAIL the workspace key is not the public one - still the public key",
                          "FAIL the new Google key reads the spreadsheet and the old one is deleted - "
                          "the old key still exists in Google Cloud"])
        self.state.key = "N" * 64
        self.state.google_ids = {"new-id"}
        code, text = self.run_tool("verify", str(record))
        self.assertEqual(code, 0, text)
        self.assertNotIn("FAIL", text)

    def test_nothing_done_fails(self):
        record = self.directory / "before.json"
        self.run_tool("snapshot", str(record))
        self.state.authentication = "none"
        code, text = self.run_tool("verify", str(record))
        self.assertEqual(code, 1)
        passed = [line for line in text.splitlines() if line.startswith("PASS")]
        self.assertEqual(passed, ["PASS Windmill can still read every secret",
                                  "PASS the mail server accepts the stored password"])
        self.assertEqual(self.state.writes, [])

    def test_reads_a_base64_google_key_and_stores_plain_json(self):
        stored = self.state.variables[rotation.GOOGLE_VAR]
        self.state.variables[rotation.GOOGLE_VAR] = base64.b64encode(stored.encode()).decode()
        code, text = self.run_tool("status")
        self.assertEqual(code, 0, text)
        self.assertIn("is base64", text)
        new = self.directory / "new.json"
        new.write_text(google("new-id", self.new_pem))
        self.assertEqual(self.run_tool("set-google-key", str(new))[0], 0)
        self.assertEqual(self.state.variables[rotation.GOOGLE_VAR], new.read_text())

    def test_leaves_other_hosts_and_token_kinds_alone(self):
        for address in ("https://oauth2:glpat-x@github.example/x.git", "https://u:deploy-token@gitlab.com/x.git"):
            self.state.variables[rotation.GITLAB_VAR] = address
            code, text = self.run_tool("retire-git-sync")
            self.assertEqual(code, 1)
            self.assertIn("by hand", text)
            self.assertTrue(self.state.repositories)

    def test_a_shared_type_list_still_counts(self):
        self.state.repositories[0]["settings"] = {"include_type": []}
        self.state.shared_types = ["key"]
        self.assertIn("publishes the key", self.run_tool("status")[1])

    def test_refuses_to_write_a_variable_that_is_not_secret(self):
        self.state.plain.add(rotation.DOCUMENSO_VAR)
        code, text = self.run_tool("set-documenso-secret")
        self.assertEqual(code, 1)
        self.assertIn("not marked secret", text)
        self.assertEqual(self.state.writes, [])

    def test_refuses_another_accounts_google_key(self):
        other = self.directory / "other.json"
        other.write_text(google("x", self.new_pem).replace(EMAIL, "someone@else.example"))
        self.assertEqual(self.run_tool("set-google-key", str(other))[0], 1)
        self.assertEqual(self.state.writes, [])

    def test_bad_token_and_usage(self):
        with mock.patch.dict(os.environ, {"WINDMILL_TOKEN": "wrong"}):
            code, text = self.run_tool("status")
        self.assertEqual(code, 1)
        self.assertIn("HTTP 401", text)
        self.assertEqual(self.run_tool("verify")[0], 2)


if __name__ == "__main__":
    unittest.main()
