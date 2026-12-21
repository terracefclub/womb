"""Exercise the locked provider gates against receipts emitted by Workflow.run."""

from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import tempfile
import unittest

import rehearsal_production_transition as gate
from test_rehearsal_production_pair import LocalPair, RUN, inventory


PROVIDER = "1.42.0"


class Adapter(LocalPair):
    def __init__(self, root, fault=None):
        super().__init__(root)
        self.credential_sha = gate.pair.digest("fixture provider credential")
        self.manifest["credentialSha256"] = self.credential_sha
        self.fault = fault
        self.checked = []

    def authority(self):
        return gate.Authority(self.plan, self.plan.approval_sha256(), self.plan.adapter_sha256,
                              self.credential_sha, lambda: self.plan.production_inputs_sha256,
                              lambda: self.armed, self.api.inventory)

    def _op_arm_expiry(self, call):
        os.close(os.open(self.directory / "lock", os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        return super()._op_arm_expiry(call)

    def _op_retire(self, call, original, capture, readback):
        def observe(hosts):
            observed = self._op_confirm_original_hold(call, hosts)
            return replace(observed, writers_stopped=False) if self.fault == "writers-active" else observed

        authority = self.authority()
        if self.fault == "credential":
            authority = replace(authority, credential_sha256=gate.pair.digest("different assigned project"))
        if self.fault == "adapter":
            authority = replace(authority, adapter_sha256=gate.pair.digest("stale adapter"))
        if self.fault == "expiry":
            authority = replace(authority, expiry_ready=lambda: False)
        if self.fault == "original-role-swap":
            servers = self.api.data["servers"]
            servers[-2]["name"], servers[-1]["name"] = servers[-1]["name"], servers[-2]["name"]
        repeated = ("snapshot_id", "repository_config_sha256", "escrow_sha256")
        if self.fault in ("wrong-snapshot", "wrong-reader", "wrong-approval", "stale-hold", *repeated):
            path = self.directory / gate.pair.RECOVERY_PROOF
            proof = gate.pair.private_json(self.directory, path.name)
            if self.fault in repeated:
                app, relay = proof["independentReadback"]["snapshots"]
                relay[self.fault] = app[self.fault]
            if self.fault == "wrong-snapshot":
                proof["independentReadback"]["snapshots"][1]["host"]["server_id"] += 10
            if self.fault == "wrong-reader":
                proof["independentReadback"]["reader_scope"] = self.plan.builder_scope
            if self.fault == "wrong-approval":
                proof["approvedSha256"] = "0" * 64
            if self.fault == "stale-hold":
                proof["capture"]["held_since"] = self.plan.expires_at - 21601
            path.write_text(json.dumps(proof))
        now = (lambda: self.plan.expires_at - gate.pair.RESERVE) if self.fault == "deadline" else lambda: self.at
        with gate.locked(self.directory, authority, now=now) as transition:
            ids = transition.authorize_retirement(observe)
            self.checked.append(("retirement", ids))
            if self.fault == "replay":
                try:
                    transition.authorize_retirement(observe)
                except gate.Refused:
                    pass
                else:
                    raise RuntimeError("retirement authorization was reusable")
            with (self.directory / "lock").open("r+b") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    raise RuntimeError("production and existing lease locks differ")
            receipt = super()._op_retire(call, original, capture, readback)
            if self.fault == "unresolved-retirement":
                receipt = dict(receipt, unresolvedDispatches=["original"])
            stamp = (self.at - 1 if self.fault == "stale-absence" else self.at) * 10**9
            gate.lease.write_private(self.directory / f"original-absence-{stamp}.json", receipt)
        self.closed_transition = transition
        # Let the orchestrator proceed so the locked absence gate can reject
        # the unresolved receipt on disk independently of its returned witness.
        if self.fault == "unresolved-retirement":
            return dict(receipt, unresolvedDispatches=[])
        return receipt

    def _op_create(self, call, phase):
        if phase == "original":
            return super()._op_create(call, phase)
        original = gate.pair.private_json(self.directory, "original-input.json")
        candidate = dict(original, phase="replacement", location="nbg1" if self.fault == "old-site" else "fsn1")
        stage = self.directory / "replacement"
        stage.mkdir()
        config_path = self.directory / "replacement-input.json"
        gate.lease.write_private(config_path, candidate)
        _, input_sha = gate.protected(self.directory, config_path.name)
        targets = sorted(gate.apply.phase_targets("replacement", RUN))
        prefix = f"urn:pulumi:replacement::{gate.apply.PROJECT}::"
        stack = prefix + f"pulumi:pulumi:Stack::{gate.apply.PROJECT}-replacement"
        provider = prefix + "pulumi:providers:hcloud::default_" + PROVIDER.replace(".", "_")
        saved = {"resourcePlans": {urn: {"steps": ["create"]} for urn in (*targets, stack, provider)}}
        if self.fault == "saved-delete":
            saved["resourcePlans"][targets[0]]["steps"] = ["delete"]
        gate.lease.write_private(stage / "plan.json", saved)
        _, saved_sha = gate.protected(self.directory, "replacement/plan.json")
        gate.lease.write_private(stage / "review.json", {
            "creates": targets, "roles": ["app", "relay"], "sourceSha256": self.plan.creator_sha256,
            "inputSha256": input_sha, "planSha256": saved_sha,
        })
        _, review_sha = gate.protected(self.directory, "replacement/review.json")
        if self.fault == "missing-retirement":
            (self.directory / gate.RETIREMENT).unlink()
        if self.fault == "changed-proof":
            proof_path = self.directory / gate.pair.RECOVERY_PROOF
            with proof_path.open("a") as stream:
                stream.write(" ")
        if self.fault == "changed-config":
            with config_path.open("a") as stream:
                stream.write(" ")
        authority = self.authority()
        if self.fault == "new-production-inputs":
            authority = replace(authority, current_production_inputs_sha256=lambda: gate.pair.digest("new release"))
        if self.fault == "old-id-visible":
            authority = replace(authority, inventory=self.inventory_with_original)
        with gate.locked(self.directory, authority, now=lambda: self.at) as transition:
            self.checked.append(("replacement", transition.authorize_replacement(review_sha, PROVIDER)))
            if self.fault == "replay":
                try:
                    transition.authorize_replacement(review_sha, PROVIDER)
                except gate.Refused:
                    pass
                else:
                    raise RuntimeError("replacement authorization was reusable")
            # Reuse the existing pair fixture for its provider observation while
            # keeping the pre-dispatch review files this gate actually approved.
            with tempfile.TemporaryDirectory(dir=self.directory.parent) as scratch:
                run_directory = self.directory
                self.directory = Path(scratch) / RUN
                self.directory.mkdir(mode=0o700)
                try:
                    cohort = super()._op_create(call, phase)
                    creation = gate.pair.private_json(self.directory, "replacement-created.json")
                finally:
                    self.directory = run_directory
            gate.lease.write_private(self.directory / "replacement-created.json", creation)
            gate.lease.write_private(self.directory / "replacement-dispatched.json", {
                "run": RUN, "reviewSha256": "f" * 64 if self.fault == "wrong-replacement-dispatch" else review_sha,
            })
            hosts = cohort.hosts
            if self.fault == "reused-original-id":
                hosts = (replace(hosts[0], server_id=10), hosts[1])
            self.checked.append(("created", transition.check_replacement_created(hosts, PROVIDER)))
            return cohort

    def inventory_with_original(self):
        # A hidden original ID must still be recognized by its immutable ID.
        rows = self.api.inventory()
        rows["servers"].append({"id": 10, "name": "renamed", "labels": {}})
        return rows


class ProductionTransitionTest(unittest.TestCase):
    def fixture(self, fault=None):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Adapter(Path(temporary.name).resolve(), fault=fault)

    def test_real_workflow_receipt_authorizes_both_locked_transitions(self):
        fixture = self.fixture("replay")
        result = fixture.execute()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual([step for step, _ in fixture.checked], ["retirement", "replacement", "created"])
        self.assertEqual(fixture.checked[0][1]["servers"], [10, 12])
        self.assertEqual(fixture.checked[1][1], {"servers": [], "primary_ips": [], "ssh_keys": [9], "firewalls": [8]})
        self.assertEqual([host.server_id for host in fixture.checked[2][1]], [20, 22])
        self.assertEqual(fixture.api.inventory(), inventory())
        with self.assertRaises(gate.Refused):
            fixture.closed_transition.authorize_retirement(None)

    def test_retirement_fails_closed_for_stale_or_mismatched_evidence(self):
        for fault in ("credential", "adapter", "expiry", "deadline", "wrong-snapshot", "wrong-reader", "wrong-approval",
                      "stale-hold", "original-role-swap", "writers-active", "snapshot_id", "repository_config_sha256",
                      "escrow_sha256"):
            with self.subTest(fault=fault):
                fixture = self.fixture(fault)
                result = fixture.execute()
                self.assertEqual(result["failedStep"], "retire-original", result)
                self.assertEqual(fixture.checked, [])
                self.assertFalse((fixture.directory / gate.RETIREMENT).exists())
                if fault == "original-role-swap":
                    self.assertEqual(result["status"], "teardown-unverified")
                    self.assertEqual(fixture.api.deleted, [])
                    self.assertTrue(fixture.armed)
                else:
                    self.assertEqual(fixture.api.inventory(), inventory())

    def test_replacement_refuses_mismatch_before_reservation(self):
        for fault in ("old-site", "changed-proof", "new-production-inputs", "old-id-visible", "saved-delete", "changed-config",
                      "unresolved-retirement", "stale-absence", "missing-retirement"):
            with self.subTest(fault=fault):
                fixture = self.fixture(fault)
                result = fixture.execute()
                self.assertEqual(result["failedStep"], "create-replacement", result)
                self.assertEqual([step for step, _ in fixture.checked], ["retirement"])
                self.assertFalse((fixture.directory / gate.REPLACEMENT).exists())
                self.assertNotIn("install-replacement-app", fixture.calls)
                self.assertEqual(fixture.api.inventory(), inventory())

    def test_replacement_created_must_match_its_review_at_dispatch(self):
        for fault in ("wrong-replacement-dispatch", "reused-original-id"):
            with self.subTest(fault=fault):
                fixture = self.fixture(fault)
                self.assertEqual(fixture.execute()["failedStep"], "create-replacement")
                self.assertEqual([step for step, _ in fixture.checked], ["retirement", "replacement"])
                self.assertNotIn("install-replacement-app", fixture.calls)
                self.assertEqual(fixture.api.inventory(), inventory())

    def test_no_authority_refuses_before_reading_run_state(self):
        with self.assertRaises(gate.Refused):
            with gate.locked(self.fixture().directory / "absent", None):
                self.fail("unconfigured adapter opened the lease")


if __name__ == "__main__":
    unittest.main()
