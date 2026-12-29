"""tools/windmill-import-plan.py on a synthetic workspace export. Run: python3 -B tests/platform/test_windmill_import_plan.py -v"""
import base64
import gzip
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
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


# Made up and joined here, so that a secret scanner does not take this file for a leak. No such value was ever issued.
RANDOM = "q7Rz2Lk9" + "Vx4Tn8Bw3Hs6Yd1Mc5"
HEXADECIMAL = "9f3a1c7e5b2d8f60" + "4a6c8e1b3d5f7092"
CREDENTIALS = {
    "sheet.py": [f'client = connect("{RANDOM}")', f'API_KEY = "{HEXADECIMAL}"', 'password = "correct horse battery"', "login(password='sunshine')", 'headers = {"X-Api-Key": "abcdef123"}',
                 "# the password is hunter2222", "# token: moonlight", 'url = "postgres://club:sunshine@db.invalid/club"', 'send({"Authorization": "Bearer abc123def456"})',
                 'KEY = """-----BEGIN PRIVATE KEY-----', 'bot = "xoxb-' + '12345678-abcdefgh"', 'secret: str = "moonlight-serenade"', 'password = "SunshineSecret!"', "DB_PASSWORD: sunshine99", 'if password == "hunter22x":',
                 f"x @ https://{RANDOM}@packages.invalid/x"],
    "mail.sh": ["export PGPASSWORD=sunshine", "curl -u " + "club:sunshine" + " https://a.invalid", "mysql --password=sunshine", "API_TOKEN=abc123def psql", f"echo {RANDOM}+/=="],
}
PHRASE = "sun" + "shine1234"


def wrapped(text):
    return base64.b64encode(text.encode()).decode()


SERIALIZED = f's:9:"smtp_pass";s:{len(PHRASE)}:"{PHRASE}";'
APPLICATION = "abcd EF3H ijkl " + "MN0P qrst UV7X"
WORDPRESS = {
    "wp.php": ["define('AUTH_KEY', 'k#9 {Qz!pL2]vB@7~mW|x}Rt4');", "define('NONCE_SALT', 'moonlight-serenade');", f'define( "MAILCHIMP_KEY", "{PHRASE}" );',
               f"a:1:{{{SERIALIZED}}}", 'a:1:{' + SERIALIZED.replace('"', '\\"') + '}', f's:14:"stripe_api_key";s:{len(PHRASE)}:"{PHRASE}";',
               's:9:"smtp_pass";s:9:"ab' + '\\"Zq9!xx";', 's:9:"smtp_pass";s:9:"ab' + '\\\\Zq9!xx";', f's:12:\\"\\0*\\0smtp_pass\\";s:{len(PHRASE)}:\\"{PHRASE}\\";',
               "define('DB_PASSWORD', 'qz!7p');", "define('DB_PASSWORD', 'ab\\'cdefgh');", "define('AUTH_SALT',            'moonlight-serenade');",
               "define('STRIPE_KEY', 'ab12cd7');", """define('STRIPE_KEY', 'ab"cd1234efgh');""", 's:10:"stripe_key";s:7:"ab12cd7";', 's:10:"stripe_key";s:13:"ab"cd1234efgh";'],
    "wrapped.py": [f"cfg = '{wrapped('password=' + PHRASE)}'", f"o = '{wrapped(SERIALIZED)}'", f"o = '{wrapped(wrapped('password=' + PHRASE))}'",
                   f"password = base64_decode('{wrapped(PHRASE)}')", f'api_key = base64.b64decode(b"{wrapped(PHRASE)}")'],
    "keys.py": [f"auth = ('editor', '{APPLICATION}')", f"# {APPLICATION}", f"mail pass {APPLICATION}", f"Your code {APPLICATION}", "k = 'rk_" + "live_51H8aBcDeFgH'", "k = '" + "0123456789abcdef" * 2 + "-us21'",
                "k = 'SG." + "abcdefghij" * 2 + "." + "klmnopqrst" * 2 + "'"],
}
ORDINARY = {
    "wordpress.php": ["define('DB_NAME', 'wordpress_members');", "define('DB_HOST', 'localhost');", "define('WP_DEBUG', false);", "define('DB_PASSWORD', getenv('DB_PASSWORD'));",
                      's:8:"blogname";s:12:"Terrace club";', 's:11:"show_on_key";s:0:"";', "the club will meet here soon this year", "this list 2026 will help them find more",
                      f"greeting = '{wrapped('club members')}'", 's:8:"meta_key";s:5:"price";', 's:8:"sort_key";s:4:"date";', 's:7:"compass";s:5:"north";',
                      's:14:"password_reset";s:7:"enabled";', "define('CACHE_KEY', 'club_posts');",
                      "define('BYPASS_CACHE', 'true');", 's:13:"show_password";s:4:"true";', 's:18:"password_protected";s:5:"false";'],
    "plain.py": ['token = wmill.get_variable("f/Members/password")', 'def main(token: str, password: str = ""):', 'password = os.environ["HOSTED_API_TOKEN"]', 'headers = {"Authorization": f"Bearer {token}"}',
                 "from googleapiclient.discovery import build", 'service = build("sheets", "v4", credentials=credentials)', 'raise ValueError("the token is missing")', "# The password is stored in Vaultwarden.",
                 'url = f"https://{user}:{password}@mail.invalid/"', 'TOKEN_FIELD = "refresh_token"', 'getUserAccountFromMemberList2026(some_long_identifier_name_2)', 'open("/var/lib/terrace/members/2026/list.csv")',
                 '"""Basic authentication for club members."""', "print('=' * 40)", "scopes = ['https://www.googleapis.com/auth/spreadsheets.readonly']"],
    "plain.sh": ['PGPASSWORD="$PASSWORD" psql', 'TOKEN=$(cat token)', 'curl -H "Authorization: Bearer $TOKEN" https://a.invalid', 'curl --user "$USER:$PASSWORD" https://a.invalid', "set -euo pipefail"],
    "plain.ts": ['import { serve } from "https://deno.land/std@0.224.0/http/server.ts"', "export async function main(token: string, apiKey: string) {", 'const token: string = await wmill.getVariable("f/Members/token")', "headers: { Authorization: `Bearer ${token}` },"],
}


def tool():
    spec = importlib.util.spec_from_file_location("windmill_import_plan", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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

    def test_wordpress_option_and_post_meta_rows_are_emptied_by_their_name(self):
        rows = [{"meta_key": "_mailchimp_api_key", "meta_value": PHRASE}, {"option_name": "smtp_password", "option_value": PHRASE},
                {"option_name": "wp_mail_smtp", "option_value": f"a:1:{{{SERIALIZED}}}"}, {"blob": wrapped("password=" + PHRASE)}, {"note": APPLICATION},
                {"meta_key": "_thumbnail_id", "meta_value": "12"}, {"option_name": "blogname", "option_value": "Terrace club"}]
        result = self.run_tool({"f/Members/a.resource.json": {"resource_type": "x", "value": {"rows": rows}}})
        self.assertEqual(result.returncode, 0, result.stderr)
        planned = json.loads((self.directory / "plan/import.json").read_text())[1]["body"]["value"]["rows"]
        self.assertEqual(planned, [{"meta_key": "_mailchimp_api_key", "meta_value": ""}, {"option_name": "smtp_password", "option_value": ""},
                                   {"option_name": "wp_mail_smtp", "option_value": ""}, {"blob": ""}, {"note": ""}, *rows[5:]])

    def test_credentials_in_code_and_sentences_are_told_from_ordinary_lines(self):
        scan = tool().scan
        for files, wanted in [(CREDENTIALS, True), (WORDPRESS, True), (ORDINARY, False)]:
            for name, lines in files.items():
                for line in lines:
                    with self.subTest(line):
                        self.assertEqual(bool(scan(line, name.endswith(".sh"))), wanted, scan(line, name.endswith(".sh")))

    def test_an_item_with_a_credential_in_its_code_waits_for_a_person(self):
        secret = "moonlight-serenade-77"
        flow = {"value": {"modules": [{"value": {"type": "rawscript", "language": "bash", "content": f"set -e\nPGPASSWORD={secret} psql"}},
                                      {"value": {"type": "forloopflow", "iterator": {"type": "javascript", "expr": f"login({{password: '{secret}'}})"}, "modules": []}}]}}
        export = {"f/Members/sync.script.json": {"summary": f"The password is {secret}"}, "f/Members/sync.py": f'import x\npassword = "{secret}"\n', "f/Members/bill.flow.json": flow,
                  "f/Members/locked.script.json": {"lock": f"x @ https://club:{secret}@packages.invalid/x\ny==1 --hash=sha256:{HEXADECIMAL * 2}"}, "f/Members/locked.py": "def main(): pass\n",
                  "f/Members/fine.script.json": {"lock": f"y==1 --hash=sha256:{HEXADECIMAL * 2}"}, "f/Members/fine.py": "def main(): pass\n",
                  "f/Members/sheet.variable.json": {"value": RANDOM, "is_secret": False}, "f/Members/note.resource.json": {"resource_type": "x", "value": {"line": f"the token is {secret}", RANDOM: 1}}}
        result = self.run_tool(export)
        self.assertEqual(result.returncode, 0, result.stderr)
        plan, report = (json.loads((self.directory / "plan" / name).read_text()) for name in ["import.json", "report.json"])
        for value in [secret, RANDOM]:
            self.assertNotIn(value, json.dumps([plan, report]) + result.stdout)
        self.assertEqual([call["body"]["path"] for call in plan if "/scripts/" in call["route"] or "/flows/" in call["route"]], ["f/Members/fine"])
        self.assertEqual(report["codeToRead"], [
            "f/Members/bill.modules.value.content:2 (value given to a credential's name)", "f/Members/bill.modules.value.iterator.expr:1 (value given to a credential's name)",
            "f/Members/locked.lock:1 (address with a password)", "f/Members/sync.py:2 (value given to a credential's name)"])
        self.assertEqual(sorted(report["secretsToEnter"]), ["f/Members/note (a field's name)", "f/Members/sheet", "f/Members/sync.summary"])
        # A person read the script and the sheet's number: both are planned as they are.
        (self.directory / "plan").rename(self.directory / "first")
        accepted = subprocess.run([sys.executable, "-I", "-B", str(TOOL), str(self.directory / "export.tar"), str(self.directory / "plan"), "--accept", "f/Members/sync.script.json", "f/Members/sheet.variable.json"], capture_output=True, text=True, timeout=60)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        by_path = {call["body"].get("path"): call["body"] for call in json.loads((self.directory / "plan/import.json").read_text())}
        self.assertEqual((by_path["f/Members/sync"]["content"], by_path["f/Members/sheet"]["value"]), (export["f/Members/sync.py"], RANDOM))
        self.assertNotIn("f/Members/bill", by_path)
        for name in ["f/Members/sync", "f/Members/sync.py"]:
            unknown = subprocess.run([sys.executable, "-I", "-B", str(TOOL), str(self.directory / "export.tar"), str(self.directory / "third"), "--accept", name], capture_output=True, text=True, timeout=60)
            self.assertEqual((unknown.returncode, (self.directory / "third").exists()), (1, False))

    def test_nothing_of_a_schema_or_a_namesake_slips_through(self):
        token = "ghp_" + "synthetic0" * 3
        lock = f"y==1 --hash=sha256:{HEXADECIMAL * 2}"
        export = {"f/a/x.script.json": {"schema": {"properties": {"expr": token, "b": {"type": "rawscript", "content": token}}}}, "f/a/x.py": "def main(): pass\n",
                  "kind.resource-type.json": {"schema": {"expr": token}}, "f/a/x.b.resource.json": {"resource_type": "x", "value": {"note": "the password is hunter2222"}},
                  "f/a/x.variable.json": {"value": RANDOM, "is_secret": False}, "f/a/y.flow.json": {"value": {"modules": [{"value": {"type": "rawscript", "language": "python3", "content": "x", "lock": lock}}]}}}
        self.run_tool(export)
        accepted = subprocess.run([sys.executable, "-I", "-B", str(TOOL), str(self.directory / "export.tar"), str(self.directory / "other"), "--accept", "f/a/x.script.json"], capture_output=True, text=True, timeout=60)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        for directory in ["plan", "other"]:
            written = (self.directory / directory / "import.json").read_text()
            for value in [token, RANDOM, "hunter2222"]:
                self.assertNotIn(value, written)
            self.assertIn(lock, written)

    def test_a_long_line_does_not_take_hours(self):
        scan, started = tool().scan, time.monotonic()
        for piece in ["pass", "password", "password ", "password='", "password=", "Bearer ", "Bearer a", "--user a", "://", "token: ", "a1B",
                      "define('A_KEY", "define('A_PASS', '", "define('A_KEY', 'a1", 's:1:"pass', 's:1:"pass";s:1:"', "abcd ", "abcd1 ", "QUJD"]:
            scan(piece * (200_000 // len(piece)), True)
        self.assertLess(time.monotonic() - started, 60)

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
