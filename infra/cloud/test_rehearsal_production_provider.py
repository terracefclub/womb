"""Exercise the locked provider adapter through real Workflow receipts and tool code."""

from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_production_pair as pair
import rehearsal_production_transition as transition
from rehearsal_production_provider import ProductionProvider
from test_rehearsal_apply import create_host, digest, saved_plan
from test_rehearsal_lease import FakeApi
from test_rehearsal_production_pair import LocalPair, RUN, file_hash, inventory


class MemoryTransport(FakeApi):
    def __init__(self, fixture):
        super().__init__(inventory())
        self.fixture = fixture
        self.commands = []
        self.actions = []
        self.delete_attempts = []

    def expect_lock(self):
        with (self.fixture.directory / "lock").open("r+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        raise RuntimeError("provider mutation outside the lease lock")

    def delete(self, kind, rid):
        self.expect_lock()
        self.delete_attempts.append((kind, rid))
        if self.fixture.fault == "delete-failure" and self.delete_attempts == [("servers", 10), ("servers", 12)]:
            raise OSError("synthetic lost delete response")
        super().delete(kind, rid)
        if self.fixture.fault == "interrupt-retirement" and rid == 10:
            self.fixture.cancelled = True
        return 1000 + rid

    def action_status(self, aid):
        self.actions.append(aid)
        return "success"

    def add_replacement(self, role, server_id):
        create_host(self.data, role)
        server = self.data["servers"][-1]
        primary = self.data["primary_ips"][-1]
        name = server["name"].replace("-original-", "-replacement-")
        server.update(name=name, id=server_id)
        server["public_net"]["ipv4"]["id"] = server_id + 1
        primary.update(name=name + "-ip", id=server_id + 1, assignee_id=server_id)

    def pulumi(self, project, env, args, *, seconds, output=False, failure_receipt=None, targets=(), needles=()):
        self.expect_lock()
        if "HCLOUD_TOKEN" in env or project != self.fixture.directory / "project/rehearsal-create":
            raise RuntimeError("fixture received real transport material or a different staged project")
        self.commands.append((args, seconds))
        if args[:2] == ["stack", "init"]:
            return None
        scope = apply.phase_targets("replacement", RUN)
        server_urns = [urn for urn, (kind, _) in scope.items() if kind == "servers"]
        if needles != (b"PRIVATE KEY-----",):
            raise RuntimeError("production path skipped the bootstrap artifact checks")
        secret = {**apply.PULUMI_SECRET_SIGNATURE, "ciphertext": "fixture ciphertext"}
        if args[0] == "preview":
            plan = saved_plan("replacement")
            for urn in server_urns:
                plan["resourcePlans"][urn]["goal"] = {"inputDiff": {"adds": {"userData": secret}}}
            lease.write_private(Path(args[-1]), plan)
            return digest("replacement")
        if args[0] == "up":
            if not (self.fixture.directory / transition.REPLACEMENT).exists():
                raise RuntimeError("Pulumi mutation ran without a durable reservation")
            if not (self.fixture.directory / "replacement-dispatched.json").exists():
                raise RuntimeError("Pulumi mutation ran without a durable dispatch receipt")
            if "--json" in args or args[-2:] != ["--plan", self.commands[1][0][-1]]:
                raise RuntimeError("Pulumi did not receive the exact protected saved plan")
            self.add_replacement("app", 20)
            if self.fixture.fault == "lost-create":
                raise OSError("synthetic response lost after partial provider create")
            self.add_replacement("relay", 22)
            checkpoint = self.fixture.directory / "replacement/backend/.pulumi/stacks" / apply.PROJECT / "replacement.json"
            checkpoint.parent.mkdir(parents=True)
            lease.write_private(checkpoint, {"checkpoint": {"latest": {"resources": [
                {"urn": urn, "inputs": {"userData": secret}} for urn in server_urns
            ]}}})
            return None
        if args[:2] == ["stack", "output"]:
            return {"servers": [20, 22], "primary_ips": [21, 23], "firewalls": [], "ssh_keys": []}
        raise RuntimeError("unexpected Pulumi command")


class Adapter(LocalPair):
    def __init__(self, root, fault=None):
        super().__init__(root)
        self.fault = fault
        self.cancelled = False
        self.api = MemoryTransport(self)
        src = Path(__file__).resolve().parent
        staging = self.directory / "project"
        project = staging / "rehearsal-create"
        project.mkdir(parents=True)
        for package in ("hcloud", "pulumi"):
            (staging / "node_modules/@pulumi" / package).mkdir(parents=True)
        for parent, target, names in ((src, staging, apply.PARENT_FILES),
                                      (src / "rehearsal-create", project, apply.PROJECT_FILES)):
            for name in names:
                path = target / name
                shutil.copyfile(parent / name, path)
                path.chmod(0o600)
        self.plan = replace(self.plan, creator_sha256=apply.source_sha(project))
        self.current_inputs = self.plan.production_inputs_sha256
        credential = pair.digest("synthetic fixture project identity")
        self.manifest["credentialSha256"] = credential
        self.api.credential_sha256 = credential
        authority = transition.Authority(self.plan, self.plan.approval_sha256(), self.plan.adapter_sha256,
                                         credential, lambda: self.current_inputs, lambda: self.armed, self.api.inventory)
        self.provider = ProductionProvider(authority, self.api, now=lambda: self.at,
                                           now_ns=lambda: self.at * 10**9, cleanup_delay=0)

    def _op_arm_expiry(self, call):
        os.close(os.open(self.directory / "lock", os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
        return super()._op_arm_expiry(call)

    def phase_input(self, phase, config):
        nonces = {}
        for i, role in enumerate(lease.ROLES, start=1 if phase == "original" else 3):
            nonce = (pair.digest(["synthetic nonce", i]) + "\n").encode()
            path = self.directory / f"{phase}-{role}-bootstrap-nonce"
            path.write_bytes(nonce)
            path.chmod(0o600)
            nonces[role] = {"nonceSha256": file_hash(path)}
        return dict(config, phase=phase, bootstrapProofs=nonces,
                    bootstrapOperatorPublicKey="ssh-ed25519 " + "z" * 68)

    def _op_create(self, call, phase):
        if phase == "original":
            cohort = super()._op_create(call, phase)
            foundation, _ = transition.protected(self.directory, "foundation-input.json")
            foundation["sshPublicKey"] = "ssh-ed25519 " + "z" * 68
            (self.directory / "foundation-input.json").write_text(json.dumps(foundation))
            self.api.data["ssh_keys"][-1]["public_key"] = foundation["sshPublicKey"]
            config, _ = transition.protected(self.directory, "original-input.json")
            original = self.directory / "original-input.json"
            original.write_text(json.dumps(self.phase_input("original", config)))
            review, _ = transition.protected(self.directory, "original/review.json")
            review["inputSha256"] = file_hash(original)
            (self.directory / "original/review.json").write_text(json.dumps(review))
            dispatch, _ = transition.protected(self.directory, "original-dispatched.json")
            dispatch["reviewSha256"] = file_hash(self.directory / "original/review.json")
            (self.directory / "original-dispatched.json").write_text(json.dumps(dispatch))
            return replace(cohort, inventory=self.api.inventory())
        original, _ = transition.protected(self.directory, "original-input.json")
        lease.write_private(self.directory / "replacement-input.json", self.phase_input("replacement", original))
        approval = self.provider.preview_replacement(self.directory, cancelled=call.interrupted)
        if self.fault == "stale-production-inputs":
            self.current_inputs = pair.digest("different production inputs")
        if self.fault == "changed-review":
            with (self.directory / "replacement/plan.json").open("a") as stream:
                stream.write(" ")
        if self.fault == "before-dispatch":
            write_private = lease.write_private

            def fail_dispatch(path, value):
                if path.name == "replacement-dispatched.json":
                    raise OSError("synthetic dispatch receipt write failure")
                return write_private(path, value)

            with patch.object(lease, "write_private", fail_dispatch):
                return self.provider.create_replacement(self.directory, approval, cancelled=call.interrupted)
        return self.provider.create_replacement(self.directory, approval, cancelled=call.interrupted)

    def _op_retire(self, call, original, _capture, _readback):
        if self.fault == "changed-recovery-proof":
            (self.directory / pair.RECOVERY_PROOF).unlink()
        if self.fault == "legacy-refusal":
            self.check_legacy_refused()
        receipt = self.provider.retire(self.directory, lambda hosts: self._op_confirm_original_hold(call, hosts),
                                       cancelled=lambda: self.cancelled or call.interrupted())
        for host in original:
            shutil.rmtree(self.disk(host))
        self.disconnected = True
        return receipt

    def check_legacy_refused(self):
        with patch.object(lease, "Api", side_effect=AssertionError("legacy attempted a transport")):
            try:
                apply.operate("create", self.directory, self.manifest, b"", "replacement", None, None, None)
            except lease.Rejected:
                pass
            else:
                raise RuntimeError("production workflow reached legacy apply")
        try:
            lease.require_retirement_scope(self.directory, self.manifest)
        except lease.Rejected:
            pass
        else:
            raise RuntimeError("production workflow reached legacy retirement")

    def _op_cleanup(self, _call):
        if self.fault == "lost-create":
            self.at += 301  # past the real journal's unresolved dispatch quiet period
        try:
            return self.provider.cleanup(self.directory)
        finally:
            for path in self.disks.iterdir():
                shutil.rmtree(path)


class ProductionProviderTest(unittest.TestCase):
    def fixture(self, fault=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Adapter(Path(temp.name).resolve(), fault)

    def test_a_different_transport_credential_cannot_enter_any_phase(self):
        fixture = self.fixture()
        fixture.api.credential_sha256 = pair.digest("different project")
        for operation, args in ((fixture.provider.preview_replacement, ()),
                                (fixture.provider.create_replacement, ("f" * 64,)),
                                (fixture.provider.retire, (None,)), (fixture.provider.cleanup, ())):
            with self.subTest(operation=operation.__name__):
                with self.assertRaisesRegex(lease.Rejected, "transport does not match"):
                    operation(fixture.directory, *args)
        self.assertEqual(fixture.api.commands, [])
        self.assertEqual(fixture.api.deleted, [])

    def test_delete_preview_replacement_restore_and_cleanup(self):
        fixture = self.fixture("legacy-refusal")
        result = fixture.execute()
        self.assertEqual(result["status"], "passed", result)
        commands = fixture.api.commands
        self.assertEqual([args[0] for args, _ in commands], ["stack", "preview", "up", "stack"])
        self.assertEqual([seconds for _, seconds in commands], [25, 120, 170, 15])
        for args, _ in commands[1:3]:
            self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--target"],
                             list(apply.phase_targets("replacement", RUN)))
        self.assertEqual(fixture.api.deleted, [("servers", 10), ("servers", 12), ("primary_ips", 11),
                                               ("primary_ips", 13), ("servers", 20), ("servers", 22),
                                               ("primary_ips", 21), ("primary_ips", 23), ("firewalls", 8), ("ssh_keys", 9)])
        for filename, action in (("original-action-1010.json", 1010), ("final-action-1020.json", 1020)):
            self.assertIn(action, fixture.api.actions)
            self.assertEqual(pair.private_json(fixture.directory, filename), {"id": action})
        self.assertEqual(fixture.api.inventory(), inventory())
        self.assertFalse(fixture.armed)

    def test_original_failure_and_interrupt_after_reservation_use_final_cleanup(self):
        for fault, status in (("delete-failure", "failed"), ("interrupt-retirement", "interrupted")):
            with self.subTest(fault=fault):
                fixture = self.fixture(fault)
                result = fixture.execute()
                self.assertEqual((result["status"], result["failedStep"]), (status, "retire-original"), result)
                self.assertTrue((fixture.directory / transition.RETIREMENT).is_file())
                self.assertFalse(tuple(fixture.directory.glob("original-absence-*.json")))
                self.assertEqual(fixture.api.commands, [])
                self.assertEqual(fixture.api.inventory(), inventory())
                self.assertFalse(fixture.armed)

    def test_guard_and_predispatch_failures_do_not_run_create(self):
        for fault in ("changed-recovery-proof", "stale-production-inputs", "changed-review", "before-dispatch"):
            with self.subTest(fault=fault):
                fixture = self.fixture(fault)
                result = fixture.execute()
                failed = "retire-original" if fault == "changed-recovery-proof" else "create-replacement"
                self.assertEqual((result["status"], result["failedStep"]), ("failed", failed), result)
                self.assertNotIn("up", [args[0] for args, _ in fixture.api.commands])
                self.assertEqual((fixture.directory / transition.REPLACEMENT).exists(), fault == "before-dispatch")
                self.assertFalse((fixture.directory / "replacement-dispatched.json").exists())
                self.assertEqual(fixture.api.inventory(), inventory())
                self.assertFalse(fixture.armed)

    def test_partial_provider_create_is_removed_but_its_dispatch_remains_unresolved(self):
        fixture = self.fixture("lost-create")
        result = fixture.execute()
        self.assertEqual(result["status"], "teardown-unverified", result)
        self.assertEqual(result["failedStep"], "create-replacement")
        self.assertEqual(result["teardownFailures"], ["cleanup"])
        self.assertTrue((fixture.directory / "replacement-dispatched.json").is_file())
        self.assertFalse((fixture.directory / "replacement-created.json").exists())
        final, = fixture.directory.glob("final-absence-*.json")
        receipt = pair.private_json(fixture.directory, final.name)
        self.assertEqual(receipt["unresolvedDispatches"], ["replacement"])
        self.assertEqual(receipt["verifiedAbsent"]["servers"], [10, 12, 20])
        self.assertEqual(fixture.api.inventory(), inventory())
        self.assertTrue(fixture.armed)
        self.assertNotIn("disarm-expiry", fixture.calls)


if __name__ == "__main__":
    unittest.main()
