"""The production host's composed application inputs and the approved-people secret behind them."""
import base64
import importlib.util
import json
import stat
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

PRODUCTION = Path(__file__).resolve().parents[2] / "platform" / "production"


def load(name, path):
    loader = SourceFileLoader(name, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    sys.dont_write_bytecode = True
    loader.exec_module(module)
    return module


inputs = load("application_inputs", PRODUCTION / "applications" / "inputs.py")
secrets = load("terrace_secrets", PRODUCTION / "terrace-secrets")

SETTINGS = {"issuer": "https://id.t.invalid/realms/terrace", "windmill": "https://automation.t.invalid", "vaultwarden": "https://vault.t.invalid"}
PEOPLE = [
    {"email": "one@t.invalid", "name": "Person One", "documents": "admin", "automation": "admin", "vault": True},
    {"email": "two@t.invalid", "name": "Person Two", "documents": "user", "automation": "none", "vault": False},
]
CERTIFICATE = b"\x30\x82\x01\x2c" + bytes(300)


class Compose(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / "settings.json").write_text(json.dumps(SETTINGS))
        (self.root / "out").mkdir()
        self.names = [name for name, entry in secrets.inventory().items() if entry["feature"] == "applications"]
        for name in self.names:
            path = self.root / "secrets" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name.replace("/", "-").ljust(64, "0"))
        (self.root / "secrets/applications/people").write_text(json.dumps(PEOPLE))
        (self.root / "secrets/applications/documenso/signing-certificate").write_text(base64.b64encode(CERTIFICATE).decode())

    def run_main(self):
        inputs.main(self.root / "settings.json", self.root / "secrets", self.root / "out")

    def read(self, name):
        return json.loads((self.root / "out" / name).read_text())

    def test_each_application_gets_its_own_people_and_every_secret_is_used(self):
        self.run_main()
        documenso, windmill, vaultwarden = (self.read(name) for name in ("documenso/secrets.json", "windmill/bootstrap.json", "vaultwarden/input.json"))
        self.assertEqual([(user["email"], user["role"]) for user in documenso["approvedUsers"]], [("one@t.invalid", "ADMIN"), ("two@t.invalid", "USER")])
        self.assertEqual(windmill["approvedUsers"], [{"email": "one@t.invalid", "name": "Person One", "role": "admin"}])
        self.assertEqual(vaultwarden["approvedEmails"], ["one@t.invalid"])
        self.assertEqual((self.root / "out/documenso/signing.p12").read_bytes(), CERTIFICATE)
        written = "".join(path.read_text() for path in (self.root / "out").rglob("*") if path.is_file() and path.suffix != ".p12")
        for name in self.names:
            if name not in ("applications/people", "applications/documenso/signing-certificate"):
                self.assertIn(name.replace("/", "-").ljust(64, "0"), written, name)

    def test_files_are_private_and_a_second_run_replaces_them(self):
        self.run_main()
        self.run_main()
        for path in (self.root / "out").rglob("*"):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o700 if path.is_dir() else 0o400, path)

    def test_a_missing_or_malformed_secret_is_named_without_any_value(self):
        (self.root / "secrets/applications/people").write_text('[{"email": "private@t.invalid"}]')
        with self.assertRaises(SystemExit) as stopped:
            self.run_main()
        self.assertNotIn("private", str(stopped.exception))
        (self.root / "secrets/applications/people").unlink()
        with self.assertRaisesRegex(SystemExit, "applications/people is not delivered"):
            self.run_main()
        self.assertEqual(list((self.root / "out").iterdir()), [])


class Formats(unittest.TestCase):
    def accepts(self, people):
        return secrets.approved_people(json.dumps(people))

    def test_approved_people(self):
        self.assertTrue(self.accepts(PEOPLE))
        for change in ({"email": "One@t.invalid"}, {"email": "one"}, {"email": ".one@t.invalid"}, {"name": "ab"}, {"name": " Person"}, {"name": "a\nbc"},
                       {"documents": "ADMIN"}, {"automation": "user"}, {"vault": "yes"}, {"extra": 1}, {"automation": "operator"}):
            with self.subTest(change=change):
                self.assertFalse(self.accepts([{**PEOPLE[0], **change}, PEOPLE[1]]))
        self.assertFalse(self.accepts([PEOPLE[0], PEOPLE[0]]))
        self.assertFalse(self.accepts([{**PEOPLE[0], "vault": False}, PEOPLE[1]]))
        self.assertFalse(self.accepts([{**PEOPLE[0], "email": f"p{n}@t.invalid"} for n in range(11)]))
        self.assertFalse(secrets.approved_people("{"))

    def test_signing_certificate(self):
        self.assertTrue(secrets.pkcs12(base64.b64encode(CERTIFICATE).decode()))
        for value in ("", "not base64!", base64.b64encode(CERTIFICATE + b"x").decode(), base64.b64encode(b"\x30\x02ab").decode()):
            self.assertFalse(secrets.pkcs12(value))

    def test_a_host_without_the_feature_gets_none_of_them(self):
        entries = secrets.inventory()
        self.assertFalse([name for name in secrets.expected(entries, "app", ["acme-tls"]) if entries[name]["feature"] == "applications"])
        self.assertIn("applications/people", secrets.expected(entries, "app", ["applications"]))


if __name__ == "__main__":
    unittest.main()
