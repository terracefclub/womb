"""platform/production/applications/terrace-applications.sh with a stand-in systemctl. Run: python3 -B tests/platform/test_terrace_applications.py -v"""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / "platform/production/applications/terrace-applications.sh"
SYSTEMCTL = """#!/usr/bin/env bash
echo "$*" >>"$ROOT/calls"
case $1 in
  show) if [[ -e $ROOT/busy-$2 ]]; then echo active; else echo inactive; fi ;;
  is-active) [[ -e $ROOT/active-$3 ]] ;;
  start) for unit in "${@:2}"; do [[ ! -e $ROOT/fail-$unit ]] || exit 1; done ;;
  stop) [[ ! -e $ROOT/fail-stop ]] ;;
esac
"""
# The databases are files in $ROOT/databases.
RUNUSER = """#!/usr/bin/env bash
shift 3
cd "$ROOT/databases" || exit 1
case $1 in
  psql)
    query=${*: -1}
    if [[ $query == *count* ]]; then name=${query##*= \\'}; if [[ -e ${name%\\'} ]]; then echo 1; else echo 0; fi
    else read -r _ _ from _ _ to <<<"$query"; mv "$from" "$to"; fi ;;
  pg_restore) input=$(cat); [[ $input != broken ]] || exit 1; echo "$input" >"${input%%:*}" ;;
  dropdb) [[ ! -e $ROOT/fail-dropdb ]] || exit 1; rm -f "$3" ;;
esac
"""
# While $ROOT/fail-cp exists, every copy ends as on a full disk.
CP = """#!/usr/bin/env bash
PATH=/run/current-system/sw/bin:/usr/bin:/bin
cp "$@"; [[ ! -e $ROOT/fail-cp ]]
"""
SYNC = "#!/bin/sh\necho sync >>\"$ROOT/calls\"\n"
SNAPSHOT = "0123abcd"


class Applications(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        for name in ["bin", "state"]:
            (self.root / name).mkdir()
        for name, text in {"systemctl": SYSTEMCTL, "id": "#!/bin/sh\necho 0\n", "flock": '#!/bin/sh\ntest ! -e "$ROOT/locked-$2"\n', "runuser": RUNUSER, "cp": CP, "sync": SYNC}.items():
            (self.root / "bin" / name).write_text(text)
            (self.root / "bin" / name).chmod(0o755)
        for name in ["adopted", "subjects", "ready"]:
            (self.root / name).write_text("x")
        settings = f"adopted={self.root}/adopted lock={self.root}/lock backup_lock={self.root}/backup-lock state={self.root}/state ready={self.root}/ready subjects={self.root}/subjects\n"
        settings += "declare -A marker=(" + " ".join(f"[{name}]={self.root}/state/{name}-new" for name in ["documenso", "windmill", "vaultwarden"]) + ")\n"
        settings += f"restore={self.root}/restore dumps=/dumps\ndeclare -A files=(" + " ".join(f"[{name}]='{self.root}/live/{name}'" for name in ["documenso", "windmill", "vaultwarden"]) + ")\n"
        self.script = self.root / "terrace-applications"
        self.script.write_text("set -euo pipefail\n" + settings + SCRIPT.read_text())

    def run_tool(self, *arguments):
        environment = {"PATH": f"{self.root}/bin:/run/current-system/sw/bin:/usr/bin:/bin", "ROOT": str(self.root)}
        return subprocess.run(["bash", str(self.script), *arguments], env=environment, capture_output=True, text=True, timeout=60)

    def restore(self, *names):
        return self.run_tool("restore", "--snapshot", SNAPSHOT, *names)

    def touch(self, name):
        (self.root / name).touch()

    def markers(self):
        return sorted(path.name for path in (self.root / "state").iterdir())

    def test_every_application_is_migrated_before_it_opens(self):
        self.touch("state/documenso-old")
        result = self.run_tool("apply")
        self.assertEqual((result.returncode, result.stdout), (0, "documenso: running\nvaultwarden: running\nwindmill: running\n"), result.stderr)
        self.assertEqual(self.markers(), ["documenso-new", "vaultwarden-new", "windmill-new"])
        calls = (self.root / "calls").read_text().splitlines()
        self.assertLess(next(i for i, call in enumerate(calls) if call.startswith("reset-failed ")), calls.index("start terrace-documenso-migrate.service"))
        for name, service in [("documenso", "terrace-documenso"), ("vaultwarden", "vaultwarden"), ("windmill", "podman-terrace-windmill-server")]:
            self.assertLess(calls.index(f"start terrace-{name}-migrate.service"), calls.index(f"start {service}.service"))

    def test_one_that_fails_stays_closed_and_the_others_open(self):
        for failure in ["fail-terrace-documenso-migrate.service", "fail-terrace-documenso-bootstrap.service"]:
            with self.subTest(failure):
                self.touch(failure)
                self.touch("state/documenso-new")
                result = self.run_tool("apply")
                (self.root / failure).unlink()
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("documenso: running", result.stdout)
                self.assertEqual(self.markers(), ["vaultwarden-new", "windmill-new"])

    def test_a_service_that_does_not_stop_is_not_migrated(self):
        self.touch("fail-stop")
        self.assertEqual(self.run_tool("apply", "documenso").returncode, 1)
        self.assertNotIn("start terrace-documenso-migrate.service", (self.root / "calls").read_text())
        self.assertEqual(self.markers(), [])

    def test_windmill_waits_for_approved_accounts(self):
        (self.root / "subjects").write_text("")
        result = self.run_tool("apply")
        self.assertEqual(result.returncode, 3)
        self.assertIn("terrace-windmill-bindings propose", result.stderr)
        self.assertEqual(self.markers(), ["documenso-new", "vaultwarden-new"])

    def test_nothing_changes_while_something_else_runs(self):
        for obstacle, message in [("busy-terrace-switch.service", "terrace-switch.service is running"), ("busy-terrace-backup.service", "terrace-backup.service is running"),
                                  ("locked-9", "another apply"), ("locked-8", "a backup is running")]:
            with self.subTest(obstacle):
                self.touch(obstacle)
                self.touch("state/documenso-new")
                result = self.run_tool("apply")
                (self.root / obstacle).unlink()
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
                self.assertEqual(self.markers(), ["documenso-new"])
        (self.root / "adopted").unlink()
        self.assertIn("not adopted", self.run_tool("apply").stderr)

    def test_a_running_service_that_was_not_named_starts_again(self):
        self.touch("active-vaultwarden.service")
        self.assertEqual(self.run_tool("apply", "documenso").returncode, 0)
        self.assertEqual((self.root / "calls").read_text().splitlines()[-1], "start vaultwarden.service")

    def copy_and_live_data(self):
        """The newer release's data on the host, and a verified copy of the older."""
        for name in ["documenso", "windmill", "vaultwarden"]:
            for base, text in [(self.root / "live" / name, "newer"), (self.root / "restore/files" / str(self.root / "live" / name)[1:], "older")]:
                base.mkdir(parents=True)
                (base / "file").write_text(text)
            for path, text in [(self.root / "databases" / f"terrace_{name}", "newer"), (self.root / "restore/files/dumps" / f"terrace_{name}.dump", f"terrace_{name}: older")]:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        (self.root / "restore/reconciliation.txt").write_text(f"restored snapshot {SNAPSHOT} from target primary into /restore/files\nRECONCILIATION OK\n")

    def data(self, name, suffix=""):
        return [(self.root / path).read_text().strip().split(": ")[-1] for path in [f"databases/terrace_{name}{suffix}", f"live/{name}{suffix and '.replaced'}/file"]]

    def test_restore_puts_back_the_named_application_alone_and_keeps_what_it_replaced(self):
        self.copy_and_live_data()
        result = self.restore("documenso")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.data("documenso"), self.data("documenso", "_replaced"), self.data("windmill")), (["older"] * 2, ["newer"] * 2, ["newer"] * 2))
        self.assertEqual(self.markers(), ["documenso-new"])
        calls = (self.root / "calls").read_text().splitlines()
        self.assertEqual(calls[:calls.index("start terrace-documenso-migrate.service")].count("sync"), 3)
        self.assertLess(next(i for i, call in enumerate(calls) if call.startswith("stop terrace-documenso.service")), calls.index("start terrace-documenso-migrate.service"))
        again = self.restore("documenso")
        self.assertEqual(again.returncode, 1)
        self.assertIn("terrace_documenso_replaced is left from an earlier restore", again.stderr)

    def test_restore_changes_nothing_without_a_verified_copy(self):
        for spoil, message in [(lambda: (self.root / "restore/reconciliation.txt").write_text("RECONCILIATION OK\nRECONCILIATION FAILED: 1 mismatch(es)\n"), "holds no verified copy"),
                               (lambda: (self.root / "restore/files/dumps/terrace_windmill.dump").unlink(), "the copy has no database of windmill")]:
            with self.subTest(message):
                self.copy_and_live_data()
                self.touch("state/documenso-new")
                spoil()
                # The second name is the bad one: the first must not have been touched either.
                result = self.restore("documenso", "windmill")
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)
                self.assertEqual((self.data("documenso"), self.markers()), (["newer"] * 2, ["documenso-new"]))
                self.assertNotIn("stop ", (self.root / "calls").read_text())
                for name in ["live", "restore", "databases"]:
                    shutil.rmtree(self.root / name)
        for arguments in [[], ["documenso"], ["--snapshot", SNAPSHOT], ["--snapshot", "latest", "documenso"], ["--snapshot", SNAPSHOT, "documenso", "documenso"]]:
            self.assertEqual(self.run_tool("restore", *arguments).returncode, 2)

    def test_restore_refuses_the_copy_of_another_snapshot(self):
        self.copy_and_live_data()
        for report, held in [("restored snapshot 99887766 from target primary into /restore/files\n", "snapshot 99887766"), ("", "of unknown name")]:
            (self.root / "restore/reconciliation.txt").write_text(report + "RECONCILIATION OK\n")
            result = self.restore("documenso")
            self.assertEqual((result.returncode, self.data("documenso")), (1, ["newer"] * 2))
            self.assertIn(held, result.stderr)

    def test_a_restore_that_fails_puts_the_present_data_back(self):
        self.copy_and_live_data()
        self.touch("fail-cp")
        result = self.restore("documenso")
        self.assertEqual(result.returncode, 1)
        self.assertIn("its present data is back in place and it is closed", result.stderr)
        self.assertEqual((self.data("documenso"), self.markers()), (["newer"] * 2, []))
        self.assertEqual([path.name for path in (self.root / "live").iterdir() if path.name.startswith("documenso")], ["documenso"])
        (self.root / "fail-cp").unlink()
        self.assertEqual(self.restore("documenso").returncode, 0)
        self.assertEqual(self.data("documenso"), ["older"] * 2)

    def test_a_restore_that_was_cut_off_stays_closed_until_it_is_repeated(self):
        for database, files in [("terrace_documenso_replaced", "documenso"), ("terrace_documenso_replaced", "documenso.replaced")]:
            with self.subTest(files):
                self.copy_and_live_data()
                self.touch("state/restoring-documenso")
                (self.root / "databases/terrace_documenso").rename(self.root / "databases" / database)
                if files != "documenso":
                    (self.root / "live/documenso").rename(self.root / "live" / files)
                (self.root / "live/documenso.restoring").mkdir()
                result = self.run_tool("apply", "documenso", "windmill")
                self.assertEqual((result.returncode, result.stdout), (1, "windmill: running\n"))
                self.assertIn("run that restore again", result.stderr)
                result = self.restore("documenso")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual((self.data("documenso"), self.data("documenso", "_replaced")), (["older"] * 2, ["newer"] * 2))
                self.assertEqual(self.markers(), ["documenso-new", "windmill-new"])
                self.assertFalse((self.root / "live/documenso.restoring").exists())
                for name in ["live", "restore", "databases"]:
                    shutil.rmtree(self.root / name)

    def test_a_restore_that_cannot_be_undone_says_so_and_stays_closed(self):
        self.copy_and_live_data()
        (self.root / "restore/files/dumps/terrace_documenso.dump").write_text("broken")
        self.touch("fail-dropdb")
        result = self.restore("documenso")
        self.assertEqual((result.returncode, self.markers()), (1, ["restoring-documenso"]))
        self.assertIn("could not be undone", result.stderr)
        self.assertEqual(self.run_tool("apply", "documenso").returncode, 1)

    def test_a_copy_that_does_not_load_leaves_the_present_database(self):
        self.copy_and_live_data()
        (self.root / "restore/files/dumps/terrace_documenso.dump").write_text("broken")
        result = self.restore("documenso")
        self.assertEqual(result.returncode, 1)
        self.assertIn("its present data is back in place", result.stderr)
        self.assertEqual((self.data("documenso"), self.markers()), (["newer"] * 2, []))
        self.assertNotIn("start terrace-documenso-migrate.service", (self.root / "calls").read_text())

    def test_unknown_names_and_status(self):
        self.assertEqual(self.run_tool("apply", "website").returncode, 2)
        self.touch("state/windmill-new")
        output = self.run_tool("status").stdout
        self.assertIn("windmill: migrated for this release", output)
        self.assertIn("documenso: not migrated for this release", output)


if __name__ == "__main__":
    unittest.main()
