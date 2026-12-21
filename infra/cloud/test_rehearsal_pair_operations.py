"""Exercise the real parent, locked provider, hold witness and encrypted reader together."""

from dataclasses import replace
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest

from rehearsal_pair_hold import PairHoldVerifier
from rehearsal_pair_operations import PairOperations, Placement, StorageWitness
from rehearsal_production_pair import Workflow
from test_rehearsal_pair_integrated import IntegratedPair
from test_rehearsal_production_pair import CLEAN, MAIN, file_hash, inventory, pair


class Driver(IntegratedPair):
    """Replace network, systemd and operator approval at the edges."""

    def __init__(self, root, fault=None):
        super().__init__(root)
        self.fault = fault
        self.guard = self.installer = self
        self.config = SimpleNamespace(run_directory=self.directory, manifest_sha256=self.plan.adapter_sha256)
        self.runner = None
        self.approvals = []
        self.witnessed = []
        self.clients = []
        self.applied = []
        key = self.directory / "operator-ed25519.pub"
        key.write_text(self.operator + "\n")
        key.chmod(0o666 if fault == "key-writable" else 0o644)
        if fault == "stale":
            (self.directory / "replacement-relay-bootstrap-nonce").touch()
        self.placement = Placement("192.0.2.4/32", "nbg1", "cpx42", "cpx22")

    def transport(self, deadline, cancelled):
        self.clients.append((deadline, cancelled))
        if self.fault == "audit" and (self.directory / "closed.json").exists():
            raise OSError("final inventory unavailable")
        return self.api

    def authority(self, expiry_ready, inventory):
        return replace(self.provider.authority, expiry_ready=expiry_ready, inventory=inventory)

    def production_inputs_sha256(self):
        return self.current_inputs

    def expiry_ready(self):
        return self.armed

    def preflight_inventory(self, _call):
        return self.api.inventory()

    def inspect(self, call, _placement):
        return StorageWitness(self.plan.builder_scope, self.plan.storage_scope, self.plan.reader_scope,
                              True, self.fault != "storage")

    def preview(self, call, phase):
        return getattr(self.provider, f"preview_{phase}")(self.directory, cancelled=call.interrupted)

    def approval(self, _call, phase, digest):
        if digest != file_hash(self.directory / phase / "review.json"):
            raise AssertionError("approval was not for this review")
        self.approvals.append(phase)
        if self.fault == "interrupt" and phase == "original":
            raise InterruptedError
        if self.fault == "changed" and phase == "original":
            with (self.directory / phase / "plan.json").open("a") as stream:
                stream.write(" ")
        return self.fault != "deny-" + phase

    def apply(self, call, phase, digest):
        self.applied.append(phase)
        return getattr(self.provider, f"create_{phase}")(self.directory, digest, cancelled=call.interrupted)

    def observe(self, call, host, _address):
        self.witnessed.append((call.step, host.role))
        if call.step == "retire-original":
            self.api.expect_lock()
            if self.fault == "drift" and host.role == "relay":
                return "different boot"
        if not (self.disk(host) / "writers-held").exists():
            raise RuntimeError("writer was not held")
        return self.state(host)

    def exercise(self):
        driver = self

        class ExercisedOperations(PairOperations):
            def _provider(self, transport):
                driver.provider.authority = self.writer.authority(self.guard.expiry_ready, transport.inventory)
                return driver.provider

            def _hold(self, transport):
                witness = PairHoldVerifier(driver.config, None, transport.inventory, now=lambda: driver.at)
                witness._observe = driver.observe
                return witness

            def retire(self, call, original, capture, readback):
                receipt = super().retire(call, original, capture, readback)
                for host in original:
                    shutil.rmtree(driver.disk(host))
                driver.disconnected = True
                return receipt

            def cleanup(self, call):
                result = super().cleanup(call)
                for path in driver.disks.iterdir():
                    shutil.rmtree(path)
                return result

        ops = ExercisedOperations(self, self.placement, hosts=lambda inventory: self, reader=self,
                                  inspect_storage=self.inspect, await_approval=self.approval)
        workflow = Workflow(self.directory, self.plan, ops, now=lambda: self.at, monotonic=lambda: self.monotonic)
        return workflow.run(self.plan.approval_sha256())


@unittest.skipUnless(shutil.which("restic"), "requires Womb shell with Restic")
class ParentTest(unittest.TestCase):
    def run_case(self, fault=None):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        driver = Driver(Path(work.name).resolve(), fault)
        result = driver.exercise()
        self.assertEqual(driver.api.inventory(), inventory())
        self.assertFalse(any(driver.disks.iterdir()))
        self.assertFalse(driver.exports.exists())
        self.assertFalse(driver.helper.exists())
        self.assertEqual(driver.armed, fault == "audit")
        return driver, result

    def test_complete(self):
        driver, result = self.run_case()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(tuple(result["passedSteps"]), MAIN + CLEAN)
        self.assertEqual(driver.applied, ["foundation", "original", "replacement"])
        self.assertEqual(driver.applied, driver.approvals)
        self.assertEqual(driver.reads, ["check-before-retire", "check-before-restore"])
        self.assertEqual(driver.witnessed, [(step, role) for step in (
            "check-before-retire", "confirm-original-hold", "retire-original") for role in pair.lease.ROLES])
        self.assertEqual(len({file_hash(path) for path in driver.directory.glob("*-bootstrap-nonce")}), 4)

    def test_failure_boundaries(self):
        for fault, step, applied in (
            ("storage", "preflight", 0), ("stale", "preflight", 0), ("key-writable", "preflight", 0),
            ("deny-foundation", "create-original", 0),
            ("deny-original", "create-original", 1), ("changed", "create-original", 2),
            ("interrupt", "create-original", 1), ("drift", "retire-original", 2),
            ("deny-replacement", "create-replacement", 2),
        ):
            with self.subTest(fault=fault):
                driver, result = self.run_case(fault)
                self.assertEqual(result["failedStep"], step, result)
                self.assertEqual(result["status"], "interrupted" if fault == "interrupt" else "failed", result)
                self.assertEqual(len(driver.applied), applied)
                self.assertEqual(driver.disconnected, fault == "deny-replacement")

    def test_recycled_address_stops_before_replacement_install_and_cleans_up(self):
        for fault in ("recycle", "cross-role"):
            with self.subTest(fault=fault):
                driver, result = self.run_case(fault)
                self.assertEqual(result["failedStep"], "create-replacement", result)
                self.assertEqual(driver.applied[-1], "replacement")
                self.assertNotIn("install-replacement-app", driver.calls)
                self.assertEqual(result["teardownFailures"], [])
                self.assertEqual(driver.reads, ["check-before-retire"])

    def test_failed_inventory_keeps_timer(self):
        _, result = self.run_case("audit")
        self.assertEqual(result["status"], "teardown-unverified", result)
        self.assertEqual(result["teardownFailures"], ["audit"])
        self.assertNotIn("disarm-expiry", result["passedSteps"])


if __name__ == "__main__":
    unittest.main()
