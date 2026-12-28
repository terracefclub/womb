"""platform/production-demo-server, the parts that build nothing: `run` with a stand-in driver, and `discard`.
Run: python3 -B tests/platform/test_production_demo_server.py -v"""
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[2] / "platform/production-demo-server"
# Called as the lease driver is: `run`, the options, and the approved plan. OPTIONS[0] says how it ends.
DRIVER = """
import json, pathlib, sys
action, ending, directory, flag, digest = sys.argv[1:]
assert (action, flag, digest) == ("run", "--approved-plan-sha", "d" * 64)
directory = pathlib.Path(directory)
if ending == "refused":
    sys.exit(2)
(directory / "lease.json").write_text("{}")
(directory / "lease-closed.json").write_text("{}")
for name in ["driver", "host-evidence/receipts"]:
    (directory / name).mkdir(parents=True)
(directory / "driver/final-audit.json").write_text(json.dumps({"pass": ending == "passed", "inventoryEqual": True, "absence": True}))
(directory / "host-evidence/receipts/A3.json").write_text(json.dumps({"step": "A3", "title": "load", "status": "pass", "seconds": 5, "started": 1, "observations": {"measured": {"usedMiB": 7}}}))
sys.exit(0 if ending == "passed" else 1)
"""


@unittest.skipUnless(sys.platform == "linux", "the command itself needs GNU realpath and flock")
class Server(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.leases = self.root / "leases"
        self.leases.mkdir()
        (self.root / "bin").mkdir()
        uname = self.root / "bin/uname"
        uname.write_text('#!/bin/sh\ncase $1 in -s) echo Linux ;; *) echo x86_64 ;; esac\n')
        uname.chmod(0o755)
        (self.root / "driver.py").write_text(DRIVER)

    def planned(self, ending="passed", digit="a"):
        directory = self.leases / (digit * 32)
        for path in [directory, Path(f"{directory}-source"), Path(f"{directory}-tools")]:
            path.mkdir()
        (directory / "provider-token").write_text("placeholder")
        (directory / "lease-plan.json").write_text(json.dumps({"inputs": {"serverType": "cpx62", "location": "nbg1"}}))
        Path(f"{directory}.arguments").write_text("\n".join([sys.executable, "-E", "-s", "-B", str(self.root / "driver.py"), ending, str(directory)]) + "\n")
        return directory

    def call(self, *arguments):
        environment = {"PATH": f"{self.root}/bin:{os.environ['PATH']}", "HOME": str(self.root), "LEASE_ROOT": str(self.leases)}
        return subprocess.run(["bash", str(SCRIPT), *map(str, arguments)], env=environment, capture_output=True, text=True, timeout=60)

    def test_a_run_leaves_one_receipt_that_nothing_overwrites(self):
        directory = self.planned()
        result = self.call("run", directory, "d" * 64)
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads((directory / "receipt.json").read_text())
        self.assertEqual((receipt["passed"], receipt["teardown"], receipt["measured"]), (True, {"closed": True, "inventoryEqual": True, "absent": True}, {"A3": {"usedMiB": 7}}))
        self.assertEqual((receipt["serverType"], receipt["location"]), ("cpx62", "nbg1"))
        for arguments in [("run", directory, "d" * 64), ("discard", directory)]:
            self.assertEqual(self.call(*arguments).returncode, 1)
        self.assertEqual(json.loads((directory / "receipt.json").read_text()), receipt)

    def test_a_failed_run_is_not_a_pass(self):
        directory = self.planned("failed")
        self.assertEqual(self.call("run", directory, "d" * 64).returncode, 1)
        self.assertFalse(json.loads((directory / "receipt.json").read_text())["passed"])

    def test_a_run_that_was_refused_can_be_repeated_or_discarded(self):
        directory = self.planned("refused")
        for _ in range(2):
            result = self.call("run", directory, "d" * 64)
            self.assertEqual((result.returncode, (directory / "receipt.json").exists()), (2, False))
        self.assertEqual(self.call("discard", directory).returncode, 0)
        self.assertEqual(list(self.leases.iterdir()), [])

    def test_a_type_or_place_outside_the_list_is_refused_before_any_build(self):
        file = self.root / "driver.py"
        for extra in [("nbg1", "cpx42"), ("ash",), ("nbg1\n--revision", "cx53"), ("nbg1", "cx53\nx"), ("nbg1", "cx53", "more")]:
            environment = {"PATH": f"{self.root}/bin:{os.environ['PATH']}", "HOME": str(self.root), "LEASE_ROOT": str(self.leases), "BUILD_LOCK": str(file)}
            repository = self.root / "repository"
            (repository / "platform").mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", str(repository)], check=True)
            copy = repository / "platform/production-demo-server"
            copy.write_bytes(SCRIPT.read_bytes())
            (repository / ".gitignore").write_text("*\n")
            result = subprocess.run(["bash", str(copy), "plan", str(self.root), str(self.root), str(file), "192.0.2.1", "", *extra],
                                    env=environment, capture_output=True, text=True, timeout=60)
            self.assertEqual((result.returncode, list(self.leases.iterdir())), (2, []), result.stderr)

    def test_a_plan_that_was_cut_off_can_only_be_discarded(self):
        directory = self.planned()
        Path(f"{directory}.arguments").write_text("")
        self.assertIn("not finished", self.call("run", directory, "d" * 64).stderr)
        self.assertEqual(self.call("discard", directory).returncode, 0)
        self.assertEqual(list(self.leases.iterdir()), [])

    def test_discard_keeps_other_directories_and_a_run_under_way(self):
        directory, other = self.planned(), self.planned(digit="b")
        with open(f"{directory}.arguments") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertIn("under way", self.call("discard", directory).stderr)
        for wrong in [self.leases, self.root]:
            self.assertEqual(self.call("discard", wrong).returncode, 1)
        self.assertEqual(self.call("discard", directory).returncode, 0)
        self.assertEqual(sorted(path.name for path in self.leases.iterdir()), sorted([other.name, f"{other.name}-source", f"{other.name}-tools", f"{other.name}.arguments"]))


if __name__ == "__main__":
    unittest.main()
