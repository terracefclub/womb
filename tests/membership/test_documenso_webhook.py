"""Send a realistic Documenso 2.21.1 webhook through the membership flow's first steps."""
import copy
import importlib.util
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
FLOW = HERE.parents[1] / "windmill/f/Membership/documenso_document_completed.flow"
WEBHOOK = json.loads((HERE / "fixtures/documenso-webhook.json").read_text())
ENVELOPE = json.loads((HERE / "fixtures/documenso-envelope.json").read_text())
TOKEN = "synthetic-api-token"
MEMBER = {"name": "Example Member", "email": "member@example.invalid", "membership": "sophomore", "installments": 2}


def load(name):
    spec = importlib.util.spec_from_file_location(name, FLOW / f"{name}.inline_script.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


preprocessor = load("preprocessor").preprocessor
choices = load("read_signed_choices")


class Documenso(BaseHTTPRequestHandler):
    def do_GET(self):
        allowed = self.headers["Authorization"] == f"Bearer {TOKEN}"
        found = self.path == f"/api/v2/envelope/{ENVELOPE['id']}"
        self.server.paths.append(self.path)
        self.send_response(self.server.redirect or (200 if allowed and found else 401))
        self.send_header("Location", "/elsewhere")
        self.end_headers()
        if allowed and found:
            self.wfile.write(json.dumps(self.server.envelope).encode())

    def log_message(self, *args):
        pass


class WebhookTests(unittest.TestCase):
    def setUp(self):
        self.webhook, self.server = copy.deepcopy(WEBHOOK), HTTPServer(("127.0.0.1", 0), Documenso)
        self.server.envelope, self.server.paths, self.server.redirect = copy.deepcopy(ENVELOPE), [], None
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def signed(self):
        return preprocessor({"kind": "http", "body": self.webhook, "raw_string": json.dumps(self.webhook)})

    def member(self, token=TOKEN):
        return choices.main(**self.signed(), documenso_url=f"http://127.0.0.1:{self.server.server_port}",
                            documenso_token=token)

    def test_signed_document_becomes_the_member_that_signed_it(self):
        self.assertEqual(self.signed(), {"envelope_id": ENVELOPE["id"]})
        self.assertEqual(self.member(), MEMBER)

    def test_identity_comes_from_documenso_and_not_from_the_webhook(self):
        for person in self.webhook["payload"]["recipients"] + self.webhook["payload"]["Recipient"]:
            person.update(name="Someone Else", email="else@example.invalid")
        self.assertEqual(self.member(), MEMBER)

    def test_other_events_are_refused(self):
        for change in (
            lambda: self.webhook.update(event="DOCUMENT_SIGNED"),
            lambda: self.webhook["payload"].update(status="PENDING"),
            lambda: self.webhook.update(payload=copy.deepcopy(WEBHOOK)),
        ):
            self.webhook = copy.deepcopy(WEBHOOK)
            change()
            with self.assertRaises(ValueError) as error:
                self.signed()
            self.assertNotIn("example.invalid", str(error.exception))

    def test_missing_second_or_unsigned_signer_is_refused(self):
        viewer, signer = ENVELOPE["recipients"]
        for people in ([], [viewer], [signer, signer], [{**signer, "signingStatus": "NOT_SIGNED"}]):
            self.server.envelope["recipients"] = people
            with self.assertRaisesRegex(ValueError, "exactly one signer") as error:
                self.member()
            self.assertNotIn("example.invalid", str(error.exception))

    def test_missing_ambiguous_or_unknown_choices_are_refused(self):
        _, membership, installments, _ = ENVELOPE["fields"]
        for fields in (
            [], [membership], [membership, membership, installments],
            [{**membership, "inserted": False, "customText": ""}, installments],
            [{**membership, "customText": "honorary"}, installments],
            [{**membership, "recipientId": 50}, installments],
            [{**membership, "fieldMeta": None}, installments],
        ):
            self.server.envelope["fields"] = fields
            with self.subTest(fields=len(fields)), self.assertRaisesRegex(ValueError, "dropdown"):
                self.member()

    def test_unfinished_document_wrong_token_and_redirect_are_refused(self):
        self.server.envelope["status"] = "PENDING"
        with self.assertRaisesRegex(ValueError, "completed"):
            self.member()
        with self.assertRaisesRegex(RuntimeError, "^Could not read the document") as error:
            self.member(token="synthetic-wrong-token")
        self.assertTrue(error.exception.__suppress_context__)
        self.server.redirect, self.server.paths[:] = 302, []
        with self.assertRaises(RuntimeError):
            self.member()
        self.assertEqual(len(self.server.paths), 1)

    def test_token_is_never_sent_to_a_changed_path_or_over_plain_http(self):
        signed = self.signed()
        for change in ({"envelope_id": "../team"}, {"documenso_url": "http://documents.example.invalid"},
                       {"documenso_url": "http://127.0.0.1.example.invalid"},
                       {"documenso_url": "http://127.0.0.1:80@example.invalid"}):
            values = {**signed, "documenso_url": f"http://127.0.0.1:{self.server.server_port}",
                      "documenso_token": TOKEN, **change}
            with self.subTest(change=change), self.assertRaises(ValueError):
                choices.main(**values)
        self.assertEqual(self.server.paths, [])
