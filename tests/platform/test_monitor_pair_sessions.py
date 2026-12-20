"""Protected paired-session fixtures and adversarial aggregate inputs."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools/monitor_pair_sessions.py"
sys.path.insert(0, str(TOOL.parent))
import monitor_pair_sessions as monitor


SESSION_PATH = "production-pair-session-result.json"
EXERCISE = [
    "preflight", "arm-expiry", "create-original", "install-original-app", "install-original-relay",
    "seed-and-check", "hold-original", "backup-app", "backup-relay", "check-before-retire",
    "confirm-original-hold", "retire-original", "create-replacement", "install-replacement-app",
    "install-replacement-relay", "check-before-restore", "restore-app", "restore-relay", "verify-replacement",
]
TEARDOWN = ["stop-local-writers", "cleanup", "audit", "verify-local", "disarm-expiry", "verify-expiry-inactive"]
SITE = ["rehearsal_private_diagnostic.py", 123456789]


def completed(run="a" * 32, storage="b" * 32, hold=751):
    return {
        "run": run, "storageRun": storage, "failedStep": None, "status": "passed", "teardownFailures": [],
        "filePurgeVerified": True, "storagePurgeFailed": False, "storageDeleted": True,
        "initialBaselineVerified": True,
        "pair": {
            "run": run, "status": "passed", "failedStep": None, "passedSteps": EXERCISE + TEARDOWN,
            "teardownFailures": [], "storageDisposition": "preserve-run-storage",
            "recovery": {"heldUntilVerifiedSeconds": hold, "lastCoveredWriteAt": {"app": 1760000011,
                         "relay": 1760000022}, "syntheticStateMatched": True},
        },
    }


class MonitorPairSessionsTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="pair-monitor-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve(strict=True)

    def write(self, receipt, raw=None):
        storage = self.root / receipt["storageRun"]
        storage.mkdir(mode=0o700, exist_ok=True)
        path = storage / SESSION_PATH
        path.write_bytes(raw if raw is not None else json.dumps(receipt).encode("utf-8"))
        path.chmod(0o600)
        return path

    def run_cli(self, *paths):
        return subprocess.run([sys.executable, "-B", str(TOOL), *map(str, paths)], capture_output=True, text=True,
                              cwd=ROOT, check=False)

    def assert_rejected(self, *paths):
        command = self.run_cli(*paths)
        self.assertEqual(command.returncode, 2)
        self.assertEqual(command.stdout, "")
        self.assertEqual(command.stderr, "Paired session evidence rejected.\n")

    def test_aggregate_counts_passed_purge_failure_and_incomplete_teardown(self):
        good = completed()
        lost_purge = completed("c" * 32, "d" * 32, 320)
        lost_purge.update(status="failed", filePurgeVerified=False, storagePurgeFailed=True,
                          failedSites={"purge-storage": [SITE]})
        failed_close = completed("e" * 32, "f" * 32, 806)
        failed_close.update(status="teardown-unverified", filePurgeVerified=False, storageDeleted=False,
                            initialBaselineVerified=False,
                            teardownFailures=["pair-absence-unverified", "audit-initial-baseline"],
                            failedSites={"audit-initial-baseline": []})
        failed_close["pair"].update(status="teardown-unverified", passedSteps=EXERCISE + [
            "stop-local-writers", "audit", "verify-local"], teardownFailures=["cleanup"],
            failedSites={"cleanup": [SITE]})
        paths = [self.write(value) for value in (good, lost_purge, failed_close)]
        command = self.run_cli(*paths)
        self.assertEqual(command.returncode, 0, command.stderr)
        self.assertEqual(command.stderr, "")
        self.assertEqual(json.loads(command.stdout), {
            "schema": 1, "scope": "terrace-synthetic-paired-sessions", "sessions": 3,
            "outcomes": {"passed": 1, "failed": 1, "interrupted": 0, "teardown-unverified": 1,
                         "evidence-incomplete": 0},
            "writerHold": {"samples": 3, "totalSeconds": 1877, "maxSeconds": 806},
            "teardown": {"unverifiedSessions": 1, "storageDeleted": 2, "initialBaselineVerified": 2},
            "filePurge": {"verified": 1, "failed": 1, "unverified": 1},
        })
        for private in [self.root.name, SITE[0], str(SITE[1]), "1760000011", "1760000022",
                        *(value[key] for value in (good, lost_purge, failed_close) for key in ("run", "storageRun"))]:
            self.assertNotIn(private, command.stdout)

    def test_failed_or_interrupted_before_recovery_has_no_timing(self):
        failed = completed()
        failed.update(status="failed", pair=None, filePurgeVerified=False, storageDeleted=False,
                      failedStep="start-storage", failedSites={"start-storage": [SITE]})
        interrupted = completed("c" * 32, "d" * 32)
        interrupted.update(status="interrupted")
        interrupted["pair"].update(status="interrupted", failedStep="check-before-retire", recovery=None,
                                   passedSteps=EXERCISE[:9] + TEARDOWN)
        report = monitor.aggregate([self.write(failed), self.write(interrupted)])
        self.assertEqual(report["writerHold"], {"samples": 0, "totalSeconds": 0, "maxSeconds": None})
        self.assertEqual(report["outcomes"]["failed"], 1)
        self.assertEqual(report["outcomes"]["interrupted"], 1)
        self.assertEqual(report["filePurge"], {"verified": 1, "failed": 0, "unverified": 1})

    def test_pair_evidence_incomplete_preserves_completed_writer_hold(self):
        receipt = completed(hold=0)
        receipt["status"] = "evidence-incomplete"
        receipt["pair"].update(status="evidence-incomplete", receiptWritten=False)
        report = monitor.aggregate([self.write(receipt)])
        self.assertEqual(report["outcomes"]["evidence-incomplete"], 1)
        self.assertEqual(report["writerHold"], {"samples": 1, "totalSeconds": 0, "maxSeconds": 0})

    def test_inconsistent_and_unknown_values_are_rejected(self):
        def variants():
            yield {"storageDeleted": 1}
            yield {"filePurgeVerified": "yes"}
            yield {"storagePurgeFailed": True}
            yield {"storageDeleted": False}
            yield {"initialBaselineVerified": False}
            yield {"teardownFailures": ["cleanup-storage"]}
            yield {"status": "unknown-host.example"}
            yield {"pair": None}
            yield {"privateHost": "unknown-host.example"}
            yield {"run": "b" * 32}
            yield {"failedSites": {"wrong-step": [SITE]}}

        for patch in variants():
            with self.subTest(patch=patch):
                with self.assertRaises(monitor.Rejected):
                    monitor.aggregate([self.write(completed() | patch)])

    def test_inconsistent_nested_result_and_hostile_recovery_are_rejected(self):
        for patch in (
            {"run": "c" * 32}, {"recovery": None}, {"passedSteps": EXERCISE + TEARDOWN[1:]},
            {"passedSteps": EXERCISE[::-1] + TEARDOWN}, {"receiptWritten": True},
            {"status": "passed", "teardownFailures": ["cleanup"]},
        ):
            with self.subTest(patch=patch):
                receipt = completed()
                receipt["pair"].update(patch)
                with self.assertRaises(monitor.Rejected):
                    monitor.aggregate([self.write(receipt)])
        for patch in (
            {"heldUntilVerifiedSeconds": True}, {"heldUntilVerifiedSeconds": -1},
            {"heldUntilVerifiedSeconds": 21601}, {"syntheticStateMatched": False},
            {"lastCoveredWriteAt": {"app": 1760000011, "relay": "unknown-host.example"}},
        ):
            with self.subTest(patch=patch):
                receipt = completed()
                receipt["pair"]["recovery"].update(patch)
                with self.assertRaises(monitor.Rejected):
                    monitor.aggregate([self.write(receipt)])

    def test_error_diagnostics_only_accept_bounded_source_frames_for_failed_steps(self):
        receipt = completed()
        receipt.update(status="failed", filePurgeVerified=False, storagePurgeFailed=True)
        for diagnostics in (
            {"compose-pair": [SITE]}, {"purge-storage": [[f"/secret/{SITE[0]}", 1]]},
            {"purge-storage": [[SITE[0], True]]}, {"purge-storage": [[SITE[0], 0]]},
            {"purge-storage": [[SITE[0], 2**40]]}, {"purge-storage": [SITE] * 9},
            {"purge-storage": [SITE + ["credential"]]}, {"purge-storage": "SSH failed"},
        ):
            with self.subTest(diagnostics=diagnostics):
                with self.assertRaises(monitor.Rejected):
                    monitor.aggregate([self.write(receipt | {"failedSites": diagnostics})])

    def test_bad_batch_is_redacted_and_never_returns_partial_counts(self):
        path = self.write(completed())
        with self.subTest(problem="repeated receipt"):
            self.assert_rejected(path, path)
        with self.subTest(problem="repeated pair run"):
            self.assert_rejected(path, self.write(completed("a" * 32, "c" * 32)))
        with self.subTest(problem="same identity in different leases"):
            self.assert_rejected(path, self.write(completed("b" * 32, "c" * 32)))
        with self.subTest(problem="batch limit"):
            self.assert_rejected(*([path] * 129))
        with self.subTest(problem="empty batch"):
            self.assert_rejected()
        with self.subTest(problem="bad CLI flag"):
            self.assert_rejected("--SECRET_MARKER")

    def test_malformed_or_overlong_receipts_are_redacted(self):
        receipt = completed()
        encoded = json.dumps(receipt).encode("utf-8")
        good_path = self.write(completed("c" * 32, "d" * 32))
        for raw in (b"{", b"\xff", b"[]", b'{"run":"SECRET_MARKER","run":null}',
                    encoded.replace(b'"relay": 1760000022', b'"relay":NaN'),
                    b" " * 65537, b"[" * 2000 + b"]" * 2000):
            with self.subTest(size=len(raw), prefix=raw[:12]):
                self.assert_rejected(good_path, self.write(receipt, raw))

    def test_receipt_path_must_be_canonical_and_separately_bound_to_storage_run(self):
        path = self.write(completed())
        self.assert_rejected(path.relative_to(self.root))
        self.assert_rejected(path.parent / ".." / path.parent.name / path.name)
        wrong = self.root / ("d" * 32)
        wrong.mkdir(mode=0o700)
        self.assert_rejected(path.rename(wrong / path.name))

    def test_receipt_refuses_public_modes_symlinks_links_and_fifos(self):
        path = self.write(completed())
        path.parent.chmod(0o755)
        self.assert_rejected(path)
        path.parent.chmod(0o700)
        path.chmod(0o640)
        self.assert_rejected(path)
        path.chmod(0o600)
        aliases = self.root / "other"
        aliases.mkdir(mode=0o700)
        other = aliases / path.name
        os.link(path, other)
        self.assert_rejected(path)
        path.unlink()
        path.symlink_to(other)
        self.assert_rejected(path)
        path.unlink()
        os.mkfifo(path, mode=0o600)
        self.assert_rejected(path)
        path.unlink()
        path.parent.rmdir()
        path.parent.symlink_to(aliases, target_is_directory=True)
        self.assert_rejected(path)

    def test_unknown_fields_reject_in_memory_only_outer_result(self):
        receipt = completed()
        receipt["status"] = "evidence-incomplete"
        receipt["receiptWritten"] = False
        self.assert_rejected(self.write(receipt))


if __name__ == "__main__":
    unittest.main()
