"""Exercise the locked provider adapter through real Workflow receipts and tool code."""

import base64
from dataclasses import replace
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile
import sys
import time
import rehearsal_provider_transport as transport
import unittest
from unittest.mock import patch

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_production_pair as pair
import rehearsal_production_transition as transition
from rehearsal_production_provider import ProductionProvider
from test_rehearsal_apply import FOUNDATION, create_foundation, create_host, digest, saved_plan
from test_rehearsal_lease import FakeApi
from test_rehearsal_production_pair import LocalPair, RUN, file_hash, inventory


class MemoryTransport(FakeApi):
    def __init__(self, fixture):
        super().__init__(inventory())
        self.fixture = fixture
        self.commands = []
        self.actions = []
        self.delete_attempts = []
        self.writer = None

    def bind_writer(self, phase, action):
        self.expect_lock()
        self.writer = (phase, action)

    def check_create_budget(self, phase):
        self.expect_lock()
        if self.writer != (phase, "create"):
            raise AssertionError("budget check outside a bound create")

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
        if kind == "servers":
            for firewall in self.data["firewalls"]:
                firewall["applied_to"] = [entry for entry in firewall["applied_to"] if entry["server"]["id"] != rid]
        if self.fixture.fault == "interrupt-retirement" and rid == 10:
            self.fixture.cancelled = True
        return 1000 + rid

    def action_status(self, aid):
        self.actions.append(aid)
        return "success"

    def add_cohort_host(self, phase, role, server_id):
        create_host(self.data, role)
        server = self.data["servers"][-1]
        primary = self.data["primary_ips"][-1]
        name = server["name"].replace("-original-", f"-{phase}-")
        address = f"8.8.4.{server_id + 1}"
        if phase == "replacement" and role == "relay" and self.fixture.fault in ("recycle", "cross-role"):
            address = "8.8.4.13" if self.fixture.fault == "recycle" else "8.8.4.11"
        server.update(name=name, id=server_id, location={"name": "nbg1" if phase == "original" else "fsn1"})
        server["public_net"]["ipv4"].update(id=server_id + 1, ip=address)
        primary.update(name=name + "-ip", id=server_id + 1, assignee_id=server_id, ip=address)
        self.data["firewalls"][-1]["applied_to"].append({"type": "server", "server": {"id": server_id}})

    def pulumi(self, project, env, args, *, seconds, output=False, failure_receipt=None, targets=(),
               needles=(), dispatch=None):
        self.expect_lock()
        if "HCLOUD_TOKEN" in env or project != self.fixture.directory / "project/rehearsal-create":
            raise RuntimeError("fixture received real transport material or a different staged project")
        if args[0] == "up":
            dispatch()
        self.commands.append((args, seconds))
        if args[:2] == ["stack", "init"]:
            return None
        phase = args[args.index("--stack") + 1]
        scope = apply.phase_targets(phase, RUN)
        server_urns = [urn for urn, (kind, _) in scope.items() if kind == "servers"]
        expected = (b"PRIVATE KEY-----",) if server_urns else ()
        if needles != expected:
            raise RuntimeError("production path skipped the expected bootstrap artifact checks")
        secret = {**apply.PULUMI_SECRET_SIGNATURE, "ciphertext": "fixture ciphertext"}
        if args[0] == "preview":
            plan = saved_plan(phase)
            for urn in server_urns:
                plan["resourcePlans"][urn]["goal"] = {"inputDiff": {"adds": {"userData": secret}}}
            lease.write_private(Path(args[-1]), plan)
            return digest(phase)
        if args[0] == "up":
            authorization = transition.INITIAL_AUTHORIZATION[phase] if phase != "replacement" else transition.REPLACEMENT
            if not (self.fixture.directory / authorization).exists():
                raise RuntimeError("Pulumi mutation ran without a durable reservation")
            if not (self.fixture.directory / f"{phase}-dispatched.json").exists():
                raise RuntimeError("Pulumi mutation ran without a durable dispatch receipt")
            reviewed = self.fixture.directory / phase / "plan.json"
            if ("--json" in args) != (not server_urns) or args[-2:] != ["--plan", str(reviewed)]:
                raise RuntimeError("Pulumi did not receive the exact protected saved plan")
            if phase == "foundation":
                create_foundation(self.data)
                config = pair.private_json(self.fixture.directory, "foundation-input.json")
                self.data["ssh_keys"][-1]["public_key"] = config["sshPublicKey"]
                self.data["firewalls"][-1]["rules"][0]["source_ips"] = config["sshCidrs"]
                if self.fixture.fault == "lost-foundation":
                    self.data["firewalls"].pop()
                    raise OSError("synthetic response lost after partial foundation create")
                return None
            start = 10 if phase == "original" else 20
            self.add_cohort_host(phase, "app", start)
            if self.fixture.fault == ("lost-original" if phase == "original" else "lost-create"):
                raise OSError("synthetic response lost after partial pair create")
            self.add_cohort_host(phase, "relay", start + 2)
            checkpoint = self.fixture.directory / phase / "backend/.pulumi/stacks" / apply.PROJECT / f"{phase}.json"
            checkpoint.parent.mkdir(parents=True)
            lease.write_private(checkpoint, {"checkpoint": {"latest": {"resources": [
                {"urn": urn, "inputs": {"userData": secret}} for urn in server_urns
            ]}}})
            return None
        if args[:2] == ["stack", "output"]:
            if phase == "foundation":
                return {"servers": [], "primary_ips": [], "firewalls": [8], "ssh_keys": [9]}
            start = 10 if phase == "original" else 20
            return {"servers": [start, start + 2], "primary_ips": [start + 1, start + 3],
                    "firewalls": [], "ssh_keys": []}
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
        location = "fsn1" if phase == "replacement" else config["location"]
        return dict(config, phase=phase, location=location, bootstrapProofs=nonces,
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
        if any((self.directory / f"{phase}-dispatched.json").exists()
               and not (self.directory / f"{phase}-created.json").exists() for phase in apply.PHASES):
            self.at += 301  # past the real journal's unresolved dispatch quiet period
        try:
            return self.provider.cleanup(self.directory)
        finally:
            for path in self.disks.iterdir():
                shutil.rmtree(path)


class FullAdapter(Adapter):
    operator = "ssh-ed25519 " + base64.b64encode(transition.ED25519_WIRE_PREFIX + b"F" * 32).decode("ascii")

    def phase_input(self, phase, config):
        return dict(super().phase_input(phase, config), bootstrapOperatorPublicKey=self.operator)

    def _op_create(self, call, phase):
        if phase != "original":
            return super()._op_create(call, phase)
        foundation = {"phase": "foundation", "run": RUN, "sshPublicKey": self.operator,
                      "sshCidrs": ["192.0.2.4/32"]}
        if self.fault == "wide-ssh":
            foundation["sshCidrs"] = ["0.0.0.0/0"]
        lease.write_private(self.directory / "foundation-input.json", foundation)
        kwargs = {"cancelled": call.interrupted}
        if self.fault == "legacy-foundation":
            self._legacy("foundation")
        approval = self.provider.preview_foundation(self.directory, **kwargs)
        if self.fault == "source-drift":
            with (self.directory / "project/rehearsal-create/input.ts").open("a") as stream:
                stream.write(" ")
        if self.fault == "expiry-not-ready":
            self.provider.authority = replace(self.provider.authority, expiry_ready=lambda: False)
        if self.fault == "wrong-foundation-approval":
            approval = "f" * 64
        result = self.provider.create_foundation(self.directory, approval, **kwargs)
        if self.fault == "unreviewed-foundation":
            (self.directory / transition.INITIAL_AUTHORIZATION["foundation"]).unlink()
        original = self.phase_input(phase, {"run": RUN, "sshKeyId": result["ssh_keys"][0],
                                            "firewallId": result["firewalls"][0], "location": "nbg1",
                                            "image": "debian-13", "appType": "cpx42", "relayType": "cpx22"})
        if self.fault == "one-role":
            original["roles"] = ["app"]
        if self.fault == "wrong-cpu":
            original["relayType"] = "cax21"
        if self.fault == "wrong-foundation-id":
            original["firewallId"] = 1
        lease.write_private(self.directory / "original-input.json", original)
        if self.fault == "legacy-foundation":
            self._legacy("original")
        approval = self.provider.preview_original(self.directory, **kwargs)
        if self.fault == "invalid-saved-plan":
            plan_path = self.directory / "original/plan.json"
            plan = apply.read_json(plan_path)
            next(iter(plan["resourcePlans"].values()))["steps"] = ["delete"]
            plan_path.write_text(json.dumps(plan))
            review_path = self.directory / "original/review.json"
            review = apply.read_json(review_path)
            review["planSha256"] = file_hash(plan_path)
            review_path.write_text(json.dumps(review))
            approval = file_hash(review_path)
        cohort = self.provider.create_original(self.directory, approval, **kwargs)
        if self.fault == "legacy-foundation":
            try:
                self.provider.create_original(self.directory, approval, **kwargs)
            except lease.Rejected:
                pass
            else:
                raise RuntimeError("guarded original dispatch could be repeated")
        return cohort

    def _legacy(self, phase):
        for action in ("preview", "create"):
            with patch.object(lease, "Api", side_effect=AssertionError("legacy attempted a transport")):
                try:
                    apply.operate(action, self.directory, self.manifest, b"", phase, None, None, None)
                except lease.Rejected:
                    continue
                raise RuntimeError("production pair reached a legacy initial dispatch")


class ProductionProviderTest(unittest.TestCase):
    def fixture(self, fault=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return Adapter(Path(temp.name).resolve(), fault)

    def test_a_different_transport_credential_cannot_enter_any_phase(self):
        fixture = self.fixture()
        fixture.api.credential_sha256 = pair.digest("different project")
        for operation, args in ((fixture.provider.preview_foundation, ()),
                                (fixture.provider.create_foundation, ("f" * 64,)),
                                (fixture.provider.preview_original, ()),
                                (fixture.provider.create_original, ("f" * 64,)),
                                (fixture.provider.preview_replacement, ()),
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


class ProductionStartTest(unittest.TestCase):
    def fixture(self, fault=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return FullAdapter(Path(temp.name).resolve(), fault)

    def test_slow_pre_create_inventory_stops_before_dispatch(self):
        fixture = self.fixture()
        clock = [1000.0]
        def bind(phase, action):
            fixture.api.expect_lock()
            fixture.api.writer = (phase, action)
            fixture.writer = transport.ProviderTransport(
                fixture.directory, fixture.directory / "unused", fixture.api.credential_sha256,
                pulumi_binary=sys.executable, tool_path="/usr/bin", deadline=clock[0] + 480,
                cancelled=lambda: False)
            fixture.writer.bind_writer(phase, action)

        observed = fixture.api.inventory
        def slow_inventory():
            if fixture.api.writer == ("foundation", "create"):
                clock[0] += 75
            return observed()

        fixture.api.bind_writer = bind
        fixture.api.check_create_budget = lambda phase: fixture.writer.check_create_budget(phase)
        fixture.provider.authority = replace(fixture.provider.authority, inventory=slow_inventory)
        with patch.object(transport.guard, "verify_writer_identity", return_value="fixture.service"), \
                patch.object(transport.guard.timer, "read_property", return_value="1000000000"), \
                patch.object(time, "monotonic", side_effect=lambda: clock[0]):
            result = fixture.execute()
        self.assertNotEqual(result["status"], "passed")
        self.assertGreaterEqual(clock[0], 1075)
        self.assertTrue((fixture.directory / transition.INITIAL_AUTHORIZATION["foundation"]).exists())
        self.assertFalse((fixture.directory / "foundation-dispatched.json").exists())
        self.assertEqual([cmd[0][0] for cmd in fixture.api.commands], ["stack", "preview"])
        self.assertEqual(observed(), inventory())
        self.assertFalse(fixture.armed)

    def test_complete_foundation_original_and_replacement(self):
        fixture = self.fixture("legacy-foundation")
        result = fixture.execute()
        self.assertEqual(result["status"], "passed", result)
        commands = fixture.api.commands
        self.assertEqual([args[0] for args, _ in commands], ["stack", "preview", "up", "stack"] * 3)
        self.assertEqual([seconds for _, seconds in commands], [25, 120, 170, 15] * 3)
        for phase, group in zip(("foundation", "original", "replacement"), (commands[:4], commands[4:8], commands[8:])):
            for args, _ in group[1:3]:
                self.assertEqual([args[i + 1] for i, arg in enumerate(args) if arg == "--target"],
                                 list(apply.phase_targets(phase, RUN)))
        foundation = pair.private_json(fixture.directory, transition.INITIAL_AUTHORIZATION["foundation"])
        original = pair.private_json(fixture.directory, transition.INITIAL_AUTHORIZATION["original"])
        self.assertIsNone(foundation["foundationBindingSha256"])
        self.assertTrue(pair.is_digest(original["foundationBindingSha256"]))
        self.assertEqual(fixture.api.inventory(), inventory())
        self.assertFalse(fixture.armed)

    def test_unsafe_inputs_stop_before_their_preview(self):
        for fault, stages in (("wide-ssh", 0), ("one-role", 1), ("wrong-cpu", 1), ("wrong-foundation-id", 1),
                              ("unreviewed-foundation", 1)):
            with self.subTest(fault=fault):
                fixture = self.fixture(fault)
                result = fixture.execute()
                self.assertEqual((result["status"], result["failedStep"]), ("failed", "create-original"), result)
                self.assertEqual([args[0] for args, _ in fixture.api.commands], ["stack", "preview", "up", "stack"] * stages)
                self.assertEqual(fixture.api.inventory(), inventory())
                self.assertFalse(fixture.armed)

    def test_expiry_source_and_review_drift_stop_initial_dispatch(self):
        for fault, up in (("source-drift", 0), ("expiry-not-ready", 0), ("wrong-foundation-approval", 0),
                          ("invalid-saved-plan", 1)):
            with self.subTest(fault=fault):
                fixture = self.fixture(fault)
                result = fixture.execute()
                self.assertEqual((result["status"], result["failedStep"]), ("failed", "create-original"), result)
                self.assertEqual(sum(args[0] == "up" for args, _ in fixture.api.commands), up)
                self.assertFalse((fixture.directory / "original-dispatched.json").exists())
                self.assertEqual(fixture.api.inventory(), inventory())

    def test_foundation_attachment_checks_require_exact_direct_ids(self):
        fixture = self.fixture()
        data = fixture.api.data
        create_foundation(data)
        fixture.api.add_cohort_host("original", "app", 10)
        fixture.api.add_cohort_host("original", "relay", 12)
        owned, _ = lease.select_owned(RUN, fixture.manifest["baseline"], data, "final")
        firewall, = owned["firewalls"]
        apply.verify_foundation(owned, FOUNDATION, attached=True)
        with self.assertRaises(lease.Rejected):
            apply.verify_foundation(owned, FOUNDATION)
        for attachments in ([{"type": "label_selector", "label_selector": {"selector": "fixture"}}],
                            [{"type": "server", "server": {"id": rid}} for rid in (10, 10)],
                            [{"type": "server", "server": {"id": rid}} for rid in (10, 12, 99)]):
            with self.subTest(attachments=attachments):
                firewall["applied_to"] = attachments
                with self.assertRaises(lease.Rejected):
                    apply.verify_foundation(owned, FOUNDATION, attached=True)

    def test_lost_initial_responses_are_cleaned_and_keep_expiry_armed(self):
        for fault, phase, deleted in (("lost-foundation", "foundation", [("ssh_keys", 9)]),
                                      ("lost-original", "original", [("servers", 10), ("primary_ips", 11),
                                                                    ("firewalls", 8), ("ssh_keys", 9)])):
            with self.subTest(phase=phase):
                fixture = self.fixture(fault)
                result = fixture.execute()
                self.assertEqual((result["status"], result["failedStep"]), ("teardown-unverified", "create-original"))
                self.assertTrue((fixture.directory / f"{phase}-dispatched.json").is_file())
                self.assertFalse((fixture.directory / f"{phase}-created.json").exists())
                final, = fixture.directory.glob("final-absence-*.json")
                self.assertEqual(pair.private_json(fixture.directory, final.name)["unresolvedDispatches"], [phase])
                self.assertEqual(fixture.api.deleted, deleted)
                self.assertEqual(fixture.api.inventory(), inventory())
                self.assertTrue(fixture.armed)


if __name__ == "__main__":
    unittest.main()
