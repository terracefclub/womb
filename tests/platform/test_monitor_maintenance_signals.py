"""Offline tests for the native maintenance receipt."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import monitor_maintenance as monitor

NOW = 1_800_000_000
MONOTONIC = 1_000_000_000
FIVE_MINUTES = 300_000_000


class MaintenanceSignalsTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.metrics = self.root / "metrics/terrace_backup.prom"
        self.status = self.root / "status"
        self.status.mkdir()
        self.identity = self.root / "identity.show"
        self.sweep = self.root / "sweep.show"

    def write_metrics(self, *targets):
        # Invoke only the native textfile writer with fixture status records.
        producer = ROOT / "platform/backup/common.sh"
        script = 'source "$1"; STATE="$2"; TARGETS=("${@:3}"); write_metrics'
        subprocess.run(["bash", "-euo", "pipefail", "-c", script,
                        "fixture-metrics", str(producer), str(self.root), *targets],
                       check=True, stdin=subprocess.DEVNULL, capture_output=True, timeout=5)

    def target(self, name, backup=NOW, integrity=NOW, backup_ok=1, integrity_ok=1):
        (self.status / (name + ".env")).write_text(
            f"backup_last_success={backup}\nbackup_last_ok={backup_ok}\n"
            f"check_last_success={integrity}\ncheck_last_ok={integrity_ok}\n"
        )

    def unit(self, name, *, state="inactive", result="success", exit_at=MONOTONIC):
        path = self.identity if name == monitor.IDENTITY else self.sweep
        path.write_text(
            f"Result={result}\nExecMainExitTimestampMonotonic={exit_at}\n"
            f"Id={name}\nLoadState=loaded\nActiveState={state}\n"
        )

    def relay(self):
        return monitor.collect("relay", self.metrics, observed_at=NOW)["signals"]

    def app(self, *, secondary=False):
        return monitor.collect("app", self.metrics, observed_at=NOW, secondary=secondary,
                               monotonic_usec=MONOTONIC, identity=self.identity, sweep=self.sweep)["signals"]

    def test_actual_metric_output_separates_freshness_from_last_failure(self):
        self.target("primary", backup=NOW - 26 * 3600, integrity=NOW - 8 * 86400, backup_ok=0)
        self.target("secondary", backup=NOW - 26 * 3600 - 1, integrity=NOW - 8 * 86400 - 1, integrity_ok=0)
        self.write_metrics("primary", "secondary")
        signals = self.app(secondary=True)
        self.assertEqual(signals, {
            "backup-freshness/primary": "ok", "backup-result/primary": "last_failed",
            "integrity-freshness/primary": "ok", "integrity-result/primary": "ok",
            "backup-freshness/secondary": "stale", "backup-result/secondary": "ok",
            "integrity-freshness/secondary": "stale", "integrity-result/secondary": "last_failed",
            "identity-readiness": "unavailable", "cms-sweep": "unavailable",
        })

    def test_native_zeroes_do_not_claim_that_a_run_failed(self):
        self.write_metrics("primary")
        self.assertEqual(self.relay(), {
            "backup-freshness/primary": "never_succeeded", "backup-result/primary": "unknown",
            "integrity-freshness/primary": "never_succeeded", "integrity-result/primary": "unknown",
        })

    def test_missing_target_and_contradictory_values_preserve_other_signals(self):
        self.target("primary", backup=NOW + 1, integrity=0, integrity_ok=1)
        self.write_metrics("primary")
        self.unit(monitor.IDENTITY)
        self.unit(monitor.SWEEP)
        signals = self.app(secondary=True)
        self.assertEqual(signals["backup-freshness/primary"], "unavailable")
        self.assertEqual(signals["integrity-result/primary"], "unavailable")
        self.assertEqual(signals["backup-result/secondary"], "unavailable")
        self.assertEqual(signals["identity-readiness"], "ok")
        self.target("primary")
        self.write_metrics("primary")
        signals = self.app(secondary=True)
        self.assertEqual(signals["backup-result/primary"], "ok")
        self.assertEqual(signals["integrity-freshness/secondary"], "unavailable")
        self.assertEqual(signals["identity-readiness"], "ok")

    def test_missing_malformed_nonregular_and_unexpected_metrics_fail_closed(self):
        self.assertEqual(set(self.relay().values()), {"unavailable"})
        self.target("primary")
        self.write_metrics("primary")
        original = self.metrics.read_text()
        duplicate = 'terrace_backup_last_run_ok{target="primary"} 1\n'
        for value in (original + duplicate, original + "\x00", original[:-1], original + "#" * 8200):
            with self.subTest(length=len(value)):
                self.metrics.write_text(value)
                self.assertEqual(set(self.relay().values()), {"unavailable"})
        self.metrics.unlink()
        link = self.root / "metric-data"
        link.write_text(original)
        self.metrics.symlink_to(link)
        self.assertEqual(set(self.relay().values()), {"unavailable"})
        self.metrics.unlink()
        os.mkfifo(self.metrics)
        self.assertEqual(set(self.relay().values()), {"unavailable"})
        self.metrics.unlink()
        self.write_metrics("primary", "secondary")
        self.assertEqual(set(self.relay().values()), {"unavailable"})

    def test_unit_failure_pending_skip_and_readiness_age_boundaries(self):
        self.unit(monitor.IDENTITY, exit_at=MONOTONIC - FIVE_MINUTES)
        self.unit(monitor.SWEEP, state="failed", result="timeout", exit_at=MONOTONIC - 1)
        self.assertEqual(self.app()["identity-readiness"], "ok")
        self.assertEqual(self.app()["cms-sweep"], "last_failed")

        self.unit(monitor.IDENTITY, state="activating", exit_at=MONOTONIC - FIVE_MINUTES - 1)
        self.unit(monitor.SWEEP, result="exec-condition", exit_at=0)
        self.assertEqual(self.app()["identity-readiness"], "stale")
        self.assertEqual(self.app()["cms-sweep"], "skipped")

        self.unit(monitor.IDENTITY, exit_at=0)
        self.unit(monitor.SWEEP, state="activating", exit_at=0)
        self.assertEqual(self.app()["identity-readiness"], "pending")
        self.assertEqual(self.app()["cms-sweep"], "pending")

        self.unit(monitor.IDENTITY, result="exit-code")
        self.unit(monitor.SWEEP)
        self.assertEqual(self.app()["identity-readiness"], "last_failed")
        self.assertEqual(self.app()["cms-sweep"], "ok")

    def test_wrong_unit_future_timestamp_duplicate_or_unloaded_fail_closed(self):
        self.unit(monitor.IDENTITY, exit_at=MONOTONIC + 1)
        self.unit(monitor.SWEEP)
        self.assertEqual(self.app()["identity-readiness"], "unavailable")
        original = self.sweep.read_text()
        for text in (original.replace(monitor.SWEEP, monitor.IDENTITY), original + "Result=success\n",
                     original.replace("LoadState=loaded", "LoadState=not-found")):
            self.sweep.write_text(text)
            self.assertEqual(self.app()["cms-sweep"], "unavailable")

    def test_cli_emits_fixed_labels_and_rejects_cross_role_inputs(self):
        self.target("primary")
        self.write_metrics("primary")
        with self.metrics.open("a") as stream:
            stream.write("# TRACE_SYNTHETIC_NOT_REPORTED\n")
        output = io.StringIO()
        args = ["--role", "relay", "--metrics", str(self.metrics), "--as-of", str(NOW)]
        with redirect_stdout(output):
            self.assertEqual(monitor.main(args), 0)
        self.assertEqual(json.loads(output.getvalue()), {
            "version": 1, "role": "relay", "observed_at": NOW, "signals": self.relay(),
        })
        self.assertNotIn("TRACE_SYNTHETIC_NOT_REPORTED", output.getvalue())
        self.assertNotIn(str(self.metrics), output.getvalue())
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as invalid:
            monitor.main([*args, "--sweep-show", str(self.sweep)])
        self.assertEqual(invalid.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
