"""Synthetic schema-1 receipts for the read-only rehearsal overview."""

import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools/rehearsal_evidence.py"
spec = importlib.util.spec_from_file_location("rehearsal_evidence", TOOL)
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)


def fixture():
    run_id = "a" * 32
    protocol = {"protocolAssertions": 12, "browserSwitch": True,
                "nativeApplications": {name: True for name in evidence.NATIVE}}
    tailnet = {key: True for key in ("nativeSensorRead", "deniedPeer", "deniedOtherPeerSsh",
                                    "deniedPathAndWrite", "deniedBackendPortAndLAN")}
    checks = {name: True for name in evidence.TRUE_CHECKS}
    for name in ("application", "simultaneousRestoredApplications", "restoredApplication"):
        checks[name] = copy.deepcopy(protocol)
    for name in ("tailnetPrivateAccess", "restoredTailnetIdentitiesAndPrivateAccess"):
        checks[name] = copy.deepcopy(tailnet)
    for name in ("websiteLifecycleOriginal", "websiteLifecycleRestored"):
        checks[name] = {"checks": {"content": 3}, "stepSeconds": {"synthetic": 1.5}}
    scenario = {
        "schema": 1, "scope": evidence.SCOPE, "checks": checks | {"allGuestsStopped": True},
        "timings": {name: 2 for name in evidence.TIMINGS},
        "originalGuests": [{"pid": n, "name": name, "start": str(n), "absentBeforeRestore": True}
                           for n, name in enumerate(("gateway", "automation", "relay"), 1)],
        "finalGuests": [{"pid": n, "name": name, "start": str(n), "absentAfterShutdown": True}
                        for n, name in enumerate(("gateway", "automation", "relay", "client"), 4)],
        "execution": {"nativeSystemd": ["web", "cms", "keycloak", "postgresql", "vaultwarden", "headscale",
                                         "home-assistant", "frigate", "go2rtc"],
                      "managedPodman": ["documenso", "windmill-server", "windmill-worker"],
                      "k3sWorkloads": ["synthetic persistent-volume probe"], "testGuestCount": 4},
        "artifacts": {name: {"bytes": 123, "sha256": "b" * 64}
                      for name in ("encrypted-repository.tar", "recovery-escrow.tar")},
        "postgresConnectionLimits": {"roles": {"keycloak": 10, "terrace_cms": 10, "terrace_documenso": 6,
                                               "terrace_windmill": 10, "terrace_vaultwarden": 6},
                                     "configuredMaximum": 64, "superuserReserved": 3, "nonAppHeadroom": 19},
        "postgresConnectionSamples": {phase: {"samples": 2, "sampledPeakClients": 22,
                                              "configuredMaximum": 64, "elapsedMs": 1000}
                                      for phase in ("original", "restored")},
        "peakBytes": {name: 1024 for name in evidence.UNITS},
        "automationPeakBytes": {name: 1024 for name in ("home-assistant", "frigate", "go2rtc", "nginx")},
        "relayPeakBytes": {"headscale": 1024, "nginx": 1024},
        "containerMemory": {name: {"peakBytes": 1024, "maximumBytes": 2048} for name in evidence.CONTAINERS},
    }
    scenario["restoredContainerMemory"] = copy.deepcopy(scenario["containerMemory"])
    return {"schema": 1, "scope": evidence.SCOPE, "runId": run_id, "complete": True, "computeOff": True,
            "containment": {"unit": "terrace-rehearsal-" + run_id + ".service",
                            "observedGuestPids": list(range(1, 8)), "driverSeconds": 10},
            "scenario": scenario, "syntheticStatePurged": False}


class EvidenceTests(unittest.TestCase):
    def test_complete_and_purged_are_reported_without_private_fields(self):
        receipt = fixture()
        receipt["scenario"]["privateText"] = "SECRET_MARKER"
        for purged in (False, True):
            receipt["syntheticStatePurged"] = purged
            report = evidence.summarize(receipt)
            self.assertEqual(report["status"], "evidence-complete")
            self.assertEqual(report["guestAbsenceWitnessCount"], 7)
            self.assertIs(report["syntheticStatePurged"], purged)
            self.assertNotIn("SECRET_MARKER", json.dumps(report))
            self.assertNotIn(receipt["runId"], json.dumps(report))

    def test_missing_backup_restore_and_teardown_are_distinct(self):
        receipt = fixture()
        del receipt["scenario"]["timings"]["backup-gateway"]
        del receipt["scenario"]["timings"]["restore-relay"]
        receipt["scenario"]["finalGuests"][0]["absentAfterShutdown"] = False
        receipt["computeOff"] = False
        report = evidence.summarize(receipt)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["coverage"]["backup"], "missing-or-invalid")
        self.assertEqual(report["coverage"]["restore"], "missing-or-invalid")
        self.assertEqual(report["coverage"]["teardown"], "missing-or-invalid")
        for missing in ("timing: backup-gateway", "timing: restore-relay", "guest absence witnesses", "compute off"):
            self.assertIn(missing, report["missing"])

    def test_optional_services_and_bad_metrics_do_not_pass(self):
        receipt = fixture()
        receipt["scenario"]["checks"]["windmillRestoredOriginalRosterContract"] = False
        receipt["scenario"]["checks"]["tailnetPrivateAccess"]["deniedPeer"] = False
        receipt["scenario"]["checks"]["application"]["protocolAssertions"] = True
        receipt["scenario"]["postgresConnectionSamples"]["restored"]["sampledPeakClients"] = 65
        receipt["scenario"]["timings"]["scenarioTotal"] = float("nan")
        receipt["scenario"]["peakBytes"]["postgresql"] = 0
        report = evidence.summarize(receipt)
        self.assertEqual(report["status"], "incomplete")
        for missing in ("check: windmillRestoredOriginalRosterContract", "tailnet: tailnetPrivateAccess",
                        "protocol: application", "postgres samples: restored", "timing: scenarioTotal",
                        "memory: postgresql"):
            self.assertIn(missing, report["missing"])
        json.dumps(report, allow_nan=False)

    def test_incomplete_run_and_wrong_containment_never_pass(self):
        receipt = fixture()
        receipt["complete"] = False
        receipt["containment"]["observedGuestPids"] = []
        receipt["containment"]["unit"] = "unrelated.service"
        report = evidence.summarize(receipt)
        self.assertIn("completed run", report["missing"])
        self.assertIn("containment witness", report["missing"])
        self.assertEqual(evidence.summarize({})["status"], "incomplete")
        receipt = fixture()
        receipt["scenario"]["checks"]["newCheck"] = {"passed": False}
        self.assertIn("recorded check failure", evidence.summarize(receipt)["missing"])

    def test_ambiguous_or_inconsistent_receipt_never_passes(self):
        with self.assertRaises(ValueError):
            evidence.unique_keys([("complete", False), ("complete", True)])
        receipt = fixture()
        receipt["schema"] = True
        scene = receipt["scenario"]
        scene["finalGuests"][-1]["name"] = "gateway"
        scene["checks"]["restoredApplication"]["protocolAssertions"] += 1
        del scene["restoredContainerMemory"]["terrace-documenso"]
        result = evidence.summarize(receipt)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual(result["coverage"]["teardown"], "missing-or-invalid")
        for key in ("receipt schema and scope", "restored protocol consistency",
                    "container memory: restoredContainerMemory/terrace-documenso"):
            self.assertIn(key, result["missing"])

    def test_private_reader_rejects_links_public_files_and_fifos(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good = root / "receipt.json"
            good.write_text(json.dumps(fixture()))
            good.chmod(0o600)
            self.assertEqual(evidence.summarize(evidence.private_receipt(good))["status"], "evidence-complete")
            link = root / "link"
            link.symlink_to(good)
            fifo = root / "fifo"
            os.mkfifo(fifo, 0o600)
            for path in (link, fifo):
                with self.assertRaises((ValueError, OSError)):
                    evidence.private_receipt(path)
            good.chmod(0o644)
            with self.assertRaises(ValueError):
                evidence.private_receipt(good)

    def test_cli_returns_nonzero_and_suppresses_invalid_input(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "SECRET_MARKER"
            path.write_text("{")
            path.chmod(0o600)
            result = subprocess.run([sys.executable, "-B", str(TOOL), str(path)], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 1)
            self.assertNotIn("SECRET_MARKER", result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)[0]["status"], "unreadable-or-invalid")
            path.write_text(json.dumps(fixture()))
            result = subprocess.run([sys.executable, "-B", str(TOOL), str(path)], capture_output=True, text=True, timeout=5)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(result.stdout)[0]["status"], "evidence-complete")


if __name__ == "__main__":
    unittest.main()
