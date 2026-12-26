"""tools/windmill-import-plan.py on a synthetic workspace export. Run: python3 -B tests/platform/test_windmill_import_plan.py -v"""
import gzip
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest

TOOL = Path(__file__).resolve().parents[2] / "tools/windmill-import-plan.py"
SECRET = "synthetic-secret-value-never-to-be-copied"
CODE = 'def main(token):\n    return {"Authorization": f"Bearer {token}"}\n'
EXPORT = {
    "f/Members/folder.meta.json": {"owners": ["u/someone"]},
    "f/Members/record.script.json": {"summary": "Record", "schema": {"type": "object", "properties": {"password": {"type": "string", "default": SECRET}}}, "lock": "requests==2", "kind": "script"},
    "f/Members/record.py": "def main():\n    return 1\n",
    "f/Members/notify.script.json": {"summary": "Notify", "kind": "script"},
    "f/Members/notify.bun.ts": "export async function main() {}\n",
    "f/Members/completed.flow.json": {"summary": "Completed", "value": {"modules": [{"value": {"input_transforms": {
        "sheet": {"type": "static", "value": "$var:f/Members/sheet"}, "account": {"type": "static", "value": "$res:f/Members/absent"}, "api_key": {"type": "static", "value": SECRET}, "auth": {"type": "static", "value": {"title": SECRET}}, "token": {"type": "javascript", "expr": "flow_input.token"}}, "type": "rawscript", "concurrency_key": "members", "content": CODE}},
        {"value": {"type": "branchone", "default": [{"value": {"type": "rawscript", "content": CODE, "concurrency_key": "members"}}], "branches": [{"expr": "results.token == 'x'", "modules": []}]}},
        {"value": {"input_transforms": {"content": {"type": "static", "value": f"Bearer {SECRET}"}}}}]}},
    "f/Members/sheet.variable.json": {"value": "sheet-id", "is_secret": False},
    "f/Members/old_token.variable.json": {"value": SECRET, "is_secret": False},
    "f/Members/password.variable.json": {"value": SECRET, "is_secret": True},
    "f/Members/mail.resource.json": {"resource_type": "smtp", "value": {"host": "mail.invalid", "password": SECRET, "token": "$var:f/Members/password", "url": f"https://a:{SECRET}@mail.invalid/"}},
    "f/Members/daily.schedule.json": {"schedule": "0 0 9 * * *", "timezone": "UTC", "script_path": "f/Members/record", "is_flow": False, "enabled": True, "args": {"count": 3, "auth": {"user": SECRET}}, "no_flow_overlap": True},
    "f/Members/hook.http_trigger.json": {"route_path": "hook", "mode": "enabled"},
    "u/someone/draft.script.json": {"summary": "Draft"},
    "u/someone/draft.py": "def main(): pass\n",
    "users/someone@example.org.user.json": {"role": "admin"},
    "settings.json": {"name": "Hosted"},
}


class ImportPlan(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def run_tool(self, files, links=()):
        archive = self.directory / "export.tar"
        with tarfile.open(archive, "w") as tar:
            for name, value in files.items():
                data = (value if isinstance(value, str) else json.dumps(value)).encode()
                member = tarfile.TarInfo(name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
            for name in links:
                member = tarfile.TarInfo(name)
                member.type, member.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tar.addfile(member)
        return subprocess.run([sys.executable, "-I", "-B", str(TOOL), str(archive), str(self.directory / "plan")], capture_output=True, text=True, timeout=60)

    def test_everything_planned_in_order_without_a_secret(self):
        result = self.run_tool(EXPORT)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        written = "".join(path.read_text() for path in (self.directory / "plan").iterdir())
        self.assertNotIn(SECRET, written + result.stdout)
        calls = json.loads((self.directory / "plan/import.json").read_text())
        self.assertEqual([call["route"].split("/", 3)[3] for call in calls],
                         ["folders/create", "variables/create", "variables/create", "variables/create", "resources/create", "scripts/create", "scripts/create", "flows/create", "schedules/create"])
        by_path = {call["body"].get("path"): call["body"] for call in calls}
        self.assertEqual(by_path["f/Members/record"]["content"], EXPORT["f/Members/record.py"])
        self.assertEqual((by_path["f/Members/record"]["language"], by_path["f/Members/record"]["lock"]), ("python3", "requests==2"))
        self.assertEqual(by_path["f/Members/mail"]["value"], {"host": "mail.invalid", "password": "", "token": "$var:f/Members/password", "url": ""})
        step = by_path["f/Members/completed"]["value"]["modules"][0]["value"]
        self.assertEqual((step["content"], step["concurrency_key"]), (CODE, "members"))
        branch = by_path["f/Members/completed"]["value"]["modules"][1]["value"]
        self.assertEqual(branch, EXPORT["f/Members/completed.flow.json"]["value"]["modules"][1]["value"])
        self.assertEqual(by_path["f/Members/completed"]["value"]["modules"][0]["value"]["input_transforms"]["token"]["expr"], "flow_input.token")
        self.assertIs(by_path["f/Members/daily"]["enabled"], False)
        self.assertEqual(by_path["f/Members/daily"]["args"], {"count": 3, "auth": ""})
        self.assertEqual(by_path["f/Members/sheet"]["value"], "sheet-id")

    def test_the_report_names_what_a_person_must_do(self):
        self.run_tool(EXPORT)
        report = json.loads((self.directory / "plan/report.json").read_text())
        self.assertEqual(sorted(report["secretsToEnter"]), [
            "f/Members/completed.modules.value.input_transforms.api_key.value", "f/Members/completed.modules.value.input_transforms.auth.value",
            "f/Members/completed.modules.value.input_transforms.content.value", "f/Members/daily.auth", "f/Members/mail.password", "f/Members/mail.url",
            "f/Members/old_token", "f/Members/password", "f/Members/record.properties.password.default"])
        self.assertEqual(report["settingsToRepeat"], ["f/Members/daily: no_flow_overlap"])
        self.assertEqual(report["languagesToTest"], ["f/Members/notify (bun)"])
        self.assertEqual(report["schedulesSwitchedOff"], ["f/Members/daily"])
        self.assertEqual(report["missingReferences"], ["$res:f/Members/absent"])
        self.assertEqual(report["leftOut"], ["f/Members/hook.http_trigger.json", "settings.json", "u/someone/draft (personal: its owner copies it into a folder first)", "users/someone@example.org.user.json"])

    def test_credentials_are_found_by_name_and_by_shape(self):
        for value in [{"headers": [{"name": "Authorization", "value": SECRET}]}, {"pwd": SECRET}, {"webhook_url": SECRET}, {"tokens": {SECRET: "x"}}, {"credentials": {"title": SECRET}},
                      {"url": f"https://{SECRET}@host.invalid/x"}, {"url": f"postgres://u:a/{SECRET}@host.invalid/db"}, {"line": f"Bearer {SECRET}"}, {"note": f"-----BEGIN PRIVATE KEY-----{SECRET}"}]:
            with self.subTest(list(value)[0]), tempfile.TemporaryDirectory() as temporary:
                self.directory = Path(temporary)
                result = self.run_tool({"f/Members/a.resource.json": {"resource_type": "x", "value": value}, "kind.resource-type.json": {"schema": {"properties": {"password": {"default": SECRET}, "content": {"type": "string", "default": f"Bearer {SECRET}"}}}},
                                        "f/Members/unknown.script.json": {"description": "x"}, "f/Members/unknown.xyz": "x"})
                self.assertEqual(result.returncode, 0, result.stderr)
                plan, report = (json.loads((self.directory / "plan" / name).read_text()) for name in ["import.json", "report.json"])
                self.assertNotIn(SECRET, json.dumps([plan, report]))
                self.assertEqual(len(report["secretsToEnter"]), 3)
                self.assertEqual(report["leftOut"], ["f/Members/unknown (no single source file in a known language)", "f/Members/unknown.xyz"])
                self.assertEqual((self.directory / "plan/import.json").stat().st_mode & 0o777, 0o600)

    def test_an_incomplete_compressed_or_repeated_archive_is_refused(self):
        self.run_tool(EXPORT)
        archive, whole = self.directory / "export.tar", (self.directory / "export.tar").read_bytes()
        for data, message in [(whole[:1024], "no end marker"), (gzip.compress(whole), "no end marker"), (whole.rstrip(b"\0") + b"\0" * (-len(whole.rstrip(b"\0")) % 512) + whole, "repeated name"),
                              (whole[:1024] + bytes(1024) + whole[1024:], "damaged")]:
            archive.write_bytes(data)
            result = subprocess.run([sys.executable, "-I", "-B", str(TOOL), str(archive), str(self.directory / "other")], capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 1)
            self.assertIn(message, result.stderr)
        self.assertEqual(self.run_tool(EXPORT).returncode, 1)  # an existing plan is never overwritten

    def test_refusals_write_nothing_and_quote_nothing(self):
        for files, links, message in [
            ({**EXPORT, "encryption_key.json": {"key": SECRET}}, [], "without include_key"),
            ({"../evil.script.json": "{}"}, [], "leaves it"),
            (EXPORT, ["f/Members/link.py"], "link"),
            ({"f/Members/broken.flow.json": SECRET}, [], "not a readable workspace export"),
            ({"/f/Members/a.py": "x"}, [], "leaves it"),
            ({"f/Members/large.py": "x" * (4 * 1024 * 1024 + 1)}, [], "larger than"),
        ]:
            result = self.run_tool(files, links)
            self.assertEqual(result.returncode, 1, message)
            self.assertIn(message, result.stderr)
            self.assertNotIn(SECRET, result.stderr + result.stdout)
            self.assertFalse((self.directory / "plan").exists())


if __name__ == "__main__":
    unittest.main()
