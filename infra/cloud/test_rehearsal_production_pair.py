"""Off-network local file and provider receipt fixtures for the production pair workflow."""

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import sys
import threading
import tempfile
import time
import unittest
from unittest.mock import patch

import rehearsal_production_pair as pair
from rehearsal_lease_driver import Runner
from test_rehearsal_lease import FakeApi, PREFIX, RUN, inventory, populate, resource


START = int(datetime(2026, 12, 19, 10, tzinfo=timezone.utc).timestamp())
MAIN = (
    "preflight", "arm-expiry", "create-original", "install-original-app", "install-original-relay",
    "seed-and-check", "hold-original", "backup-app", "backup-relay", "check-before-retire", "confirm-original-hold",
    "retire-original", "create-replacement", "install-replacement-app", "install-replacement-relay",
    "check-before-restore", "restore-app", "restore-relay", "verify-replacement",
)
CLEAN = ("stop-local-writers", "cleanup", "audit", "verify-local", "disarm-expiry", "verify-expiry-inactive")
NO_ARM = ("stop-local-writers", "audit", "verify-local")


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class LocalPair:
    def __init__(self, root):
        self.directory = root / RUN
        self.directory.mkdir(mode=0o700)
        self.storage = root / "independent-storage"
        self.storage.mkdir()
        self.reader = root / "independent-reader"
        self.reader.mkdir()
        self.disks = root / "guest-disks"
        self.disks.mkdir()
        self.helper = root / "run-helper"
        self.helper.touch()
        self.unrelated = root / "unrelated"
        self.unrelated.write_text("retain")
        self.api = FakeApi(inventory())
        baseline = pair.lease.baseline_from(self.api.inventory())
        self.plan = pair.Plan(RUN, pair.digest("creator"), pair.digest("production app and relay"), pair.digest(baseline),
                              pair.digest("adapter"), pair.digest("builder"), pair.digest("storage"),
                              pair.digest("reader"), START + 21600)
        self.manifest = {"schema": 1, "run": RUN, "baseline": baseline, "expires": self.plan.expires_at}
        self.at = START
        self.held_at = None
        self.last_writes = {}
        self.armed = False
        self.calls = []
        self.reads = []
        self.disconnected = False
        self.before = {}
        self.after = {}
        self.monotonic = 0

    def __getattr__(self, name):
        # The wrapper exercises failures and real signals at the port boundary,
        # including when the operation has already changed the fixture.
        operation = getattr(self, f"_op_{name}", None) if not name.startswith("_") else None
        if operation is None:
            raise AttributeError(name)

        def call(context, *args):
            self.calls.append(context.step)
            self.at += 1
            if context.step in self.before:
                self.before[context.step](context)
            result = operation(context, *args)
            if context.step in self.after:
                result = self.after[context.step](context, result)
            return result

        return call

    def execute(self, approval=None):
        workflow = pair.Workflow(self.directory, self.plan, self, now=lambda: self.at,
                                 monotonic=lambda: self.monotonic)
        return workflow.run(approval if approval is not None else self.plan.approval_sha256())

    def _op_preflight(self, _call):
        return pair.Preflight(self.api.inventory(), self.plan.adapter_sha256, self.plan.production_inputs_sha256,
                              self.plan.builder_scope, self.plan.storage_scope, self.plan.reader_scope, True, True)

    def _op_arm_expiry(self, _call):
        pair.lease.write_private(self.directory / "lease.json", self.manifest)
        self.armed = True
        return True

    def _op_create(self, _call, phase):
        if not self.armed:
            raise RuntimeError("expiry absent")
        if phase == "original":
            self.api.data["firewalls"].append(resource(8, PREFIX + "-firewall", applied_to=[], rules=[{
                "direction": "in", "protocol": "tcp", "port": "22", "source_ips": ["192.0.2.4/32"],
                "destination_ips": [],
            }]))
            self.api.data["ssh_keys"].append(resource(9, PREFIX + "-key", public_key="ssh-ed25519 synthetic"))
            pair.lease.write_private(self.directory / "foundation-input.json", {
                "sshCidrs": ["192.0.2.4/32"], "sshPublicKey": "ssh-ed25519 synthetic",
            })
            pair.lease.write_private(self.directory / "foundation-created.json", {
                "servers": [], "primary_ips": [], "firewalls": [8], "ssh_keys": [9],
            })
        elif any((self.disks / f"original-{role}").exists() for role in pair.lease.ROLES):
            raise RuntimeError("original disks still exist")
        start = 10 if phase == "original" else 20
        hosts = tuple(pair.Host(phase, role, start + 2 * i, start + 2 * i + 1)
                      for i, role in enumerate(pair.lease.ROLES))
        site = "nbg1" if phase == "original" else "fsn1"
        for host in hosts:
            name = f"{PREFIX}-{phase}-{host.role}"
            populate(self.api.data, phase, host.server_id, host.ip_id)
            server = self.api.data["servers"][-1]
            ip = self.api.data["primary_ips"][-1]
            address = f"8.8.4.{host.ip_id}"  # Global-shaped fixture value. No connection is made.
            server.update(name=name, public_net={"ipv4": {"id": host.ip_id, "ip": address}, "ipv6": None,
                                                "firewalls": [{"id": 8, "status": "applied"}], "floating_ips": []},
                          server_type={"name": "cpx42" if host.role == "app" else "cpx22"},
                          location={"name": site}, image={"name": "debian-13"}, rescue_enabled=False,
                          backup_window=None, protection={"delete": False, "rebuild": False})
            ip.update(name=name + "-ip", ip=address, assignee_type="server", auto_delete=False,
                      protection={"delete": False})
        input_path = self.directory / f"{phase}-input.json"
        pair.lease.write_private(input_path, {"run": RUN, "phase": phase, "appType": "cpx42", "relayType": "cpx22",
                                              "location": site, "image": "debian-13", "firewallId": 8, "sshKeyId": 9})
        review_path = self.directory / phase / "review.json"
        review_path.parent.mkdir()
        pair.lease.write_private(review_path, {"inputSha256": file_hash(input_path), "roles": ["app", "relay"],
                                               "sourceSha256": self.plan.creator_sha256,
                                               "creates": sorted(pair.apply.phase_targets(phase, RUN))})
        pair.lease.write_private(self.directory / f"{phase}-dispatched.json", {
            "run": RUN, "reviewSha256": file_hash(review_path),
        })
        pair.lease.write_private(self.directory / f"{phase}-created.json", {
            "servers": [host.server_id for host in hosts], "primary_ips": [host.ip_id for host in hosts],
            "firewalls": [], "ssh_keys": [],
        })
        return pair.Cohort(hosts, self.api.inventory())

    def disk(self, host):
        return self.disks / f"{host.phase}-{host.role}"

    def state(self, host):
        return {name: file_hash(self.disk(host) / name) for name in pair.ROLE_DATA[host.role]}

    def _op_install(self, _call, host):
        self.disk(host).mkdir()  # refuses reuse in this fixture
        (self.disk(host) / "writers-held").touch()
        return pair.Install(host, self.plan.production_inputs_sha256, pair.digest(["disk", host.server_id]),
                            pair.digest(["pin", host.server_id]), True, True)

    def _op_seed_and_check(self, _call, original):
        for host in original:
            (self.disk(host) / "writers-held").unlink()
            for name in pair.ROLE_DATA[host.role]:
                (self.disk(host) / name).write_text(f"fixture {host.role} {name}")
            self.last_writes[host.role] = self.at
        return dict.fromkeys(pair.ACCESS_CHECKS, True)

    def _op_hold_original(self, call, original):
        self.held_at = self.at
        for host in original:
            (self.disk(host) / "writers-held").touch()
        return self._op_confirm_original_hold(call, original)

    def _op_confirm_original_hold(self, _call, original):
        return pair.Capture({host.role: self.state(host) for host in original}, dict(self.last_writes), self.held_at,
                            all((self.disk(host) / "writers-held").is_file() for host in original))

    def _op_backup(self, _call, host, capture):
        snapshot_id = pair.digest([host.role, self.state(host), self.at])
        target = self.storage / snapshot_id
        target.mkdir()
        for name in pair.ROLE_DATA[host.role]:
            shutil.copyfile(self.disk(host) / name, target / name)
        (target / "config").write_text("disposable " + host.role)
        return pair.Snapshot(host, self.plan.storage_scope, snapshot_id, file_hash(target / "config"),
                             pair.digest("synthetic escrow witness " + host.role), pair.digest(self.state(host)),
                             capture.last_writes[host.role], self.at)

    def _op_readback(self, call, snapshots):
        for snapshot in snapshots:
            target = self.storage / snapshot.snapshot_id
            with tempfile.TemporaryDirectory(dir=self.reader) as read_dir:
                local = Path(read_dir)
                for name in (*pair.ROLE_DATA[snapshot.host.role], "config"):
                    shutil.copyfile(target / name, local / name)
                state = {name: file_hash(local / name) for name in pair.ROLE_DATA[snapshot.host.role]}
                if file_hash(local / "config") != snapshot.repository_config_sha256 or pair.digest(state) != snapshot.state_sha256:
                    raise ValueError("independent restore reconciliation failed")
        self.reads.append(call.step)
        return pair.Readback(self.plan.reader_scope, snapshots, True)

    def cleanup_provider(self, phase, known):
        receipt = pair.lease.clean(self.api, self.manifest, phase, known,
                                   deadline=time.monotonic() + 2, delay=0)
        return dict(receipt, run=RUN, unresolvedDispatches=[])

    def _op_retire(self, _call, original, capture, readback):
        proof = pair.private_json(self.directory, pair.RECOVERY_PROOF)
        if (proof["run"] != RUN or proof["approvedSha256"] != self.plan.approval_sha256()
                or proof["capture"]["state"] != capture.state
                or len(proof["independentReadback"]["snapshots"]) != len(readback.snapshots)):
            raise RuntimeError("retirement proof absent or mismatched")
        receipt = self.cleanup_provider("original", {"servers": {host.server_id for host in original},
                                                     "primary_ips": {host.ip_id for host in original}})
        for host in original:
            shutil.rmtree(self.disk(host))
        self.disconnected = True
        return receipt

    def _op_restore(self, _call, host, snapshot):
        for name in pair.ROLE_DATA[host.role]:
            shutil.copyfile(self.storage / snapshot.snapshot_id / name, self.disk(host) / name)
        return pair.Restored(host, snapshot, self.state(host), (self.disk(host) / "writers-held").is_file())

    def _op_verify_replacement(self, _call, replacement):
        return pair.Acceptance(replacement, {host.role: self.state(host) for host in replacement},
                               dict.fromkeys(pair.ACCESS_CHECKS, True), self.disconnected,
                               all((self.disk(host) / "writers-held").is_file() for host in replacement))

    def _op_stop_local_writers(self, _call):
        self.helper.unlink(missing_ok=True)
        return True

    def _op_cleanup(self, _call):
        known = {kind: set() for kind in pair.lease.DELETION_ORDER}
        for phase in ("foundation", "original", "replacement"):
            path = self.directory / f"{phase}-created.json"
            if path.exists():
                for kind, ids in json.loads(path.read_text()).items():
                    known[kind].update(ids)
        receipt = self.cleanup_provider("final", known)
        for path in self.disks.iterdir():
            shutil.rmtree(path)
        pair.lease.write_private(self.directory / "closed.json", {"closedAt": self.at})
        return receipt

    def _op_audit(self, _call):
        return self.api.inventory()

    def _op_verify_local(self, _call):
        return not self.helper.exists() and not any(self.reader.iterdir())

    def _op_disarm_expiry(self, _call):
        self.armed = False
        return True

    def _op_verify_expiry_inactive(self, _call):
        return not self.armed


class ProductionPairTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()

    def fixture(self):
        return LocalPair(Path(tempfile.mkdtemp(dir=self.root)))

    def assert_clean(self, fixture):
        self.assertFalse(fixture.armed)
        self.assertEqual(fixture.api.inventory(), inventory())
        self.assertEqual(list(fixture.disks.iterdir()), [])
        self.assertFalse(fixture.helper.exists())
        self.assertEqual(fixture.unrelated.read_text(), "retain")

    def test_failure_site_keeps_protected_cause_locations_without_values(self):
        try:
            try:
                pair.require(False, "private cause")
            except pair.Refused:
                raise pair.Refused("private wrapper") from None
        except pair.Refused as exc:
            exc.__context__.__context__ = exc
            self.assertEqual(pair.failure_site(exc), [
                ["rehearsal_production_pair.py", pair.require.__code__.co_firstlineno + 2],
            ])

    def test_happy_path_recovers_real_fixture_and_retains_snapshots(self):
        fixture = self.fixture()
        result = fixture.execute()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(tuple(fixture.calls), MAIN + CLEAN)
        self.assertEqual(result["passedSteps"], fixture.calls)
        self.assertEqual(fixture.reads, ["check-before-retire", "check-before-restore"])
        self.assertEqual(result["recovery"]["lastCoveredWriteAt"], fixture.last_writes)
        self.assertGreater(result["recovery"]["heldUntilVerifiedSeconds"], 0)
        self.assertTrue(result["recovery"]["syntheticStateMatched"])
        self.assertEqual(len(list(fixture.storage.iterdir())), 2)
        self.assertEqual(fixture.api.deleted, [
            ("servers", 10), ("servers", 12), ("primary_ips", 11), ("primary_ips", 13),
            ("servers", 20), ("servers", 22), ("primary_ips", 21), ("primary_ips", 23),
            ("firewalls", 8), ("ssh_keys", 9),
        ])
        self.assert_clean(fixture)
        self.assertEqual(pair.private_json(fixture.directory, pair.RESULT), result)

    def test_fresh_approved_pair_plan_required(self):
        for change in ("creator_sha256", "production_inputs_sha256", "baseline_sha256", "adapter_sha256",
                       "storage_scope", "reader_scope", "expires_at"):
            with self.subTest(change=change):
                fixture = self.fixture()
                approved = fixture.plan.approval_sha256()
                fixture.plan = replace(fixture.plan, **{change: START + 18000 if change == "expires_at" else "c" * 64})
                with self.assertRaises(pair.Refused):
                    fixture.execute(approved)
                self.assertEqual(fixture.calls, [])
        fixture = self.fixture()
        self.assertEqual(fixture.execute()["status"], "passed")
        with self.assertRaises(pair.Refused):
            fixture.execute()
        self.assertEqual(tuple(fixture.calls), MAIN + CLEAN)

    def test_reject_same_storage_scope_or_protected_window(self):
        for changes in ({"storage_scope": pair.digest("builder")}, {"reader_scope": pair.digest("storage")},
                        {"expires_at": START + 300}):
            with self.subTest(changes=changes):
                fixture = self.fixture()
                fixture.plan = replace(fixture.plan, **changes)
                with self.assertRaises(pair.Refused):
                    fixture.execute()
        fixture = self.fixture()
        fixture.at += 9 * 3600
        fixture.plan = replace(fixture.plan, expires_at=fixture.at + 5 * 3600)
        with self.assertRaises(pair.Refused):
            fixture.execute()

    def test_every_ordinary_step_failure_and_interruption_tears_down(self):
        for step in MAIN:
            for event in ("before", "after", "signal"):
                with self.subTest(step=step, event=event):
                    fixture = self.fixture()

                    def fail(*_args):
                        raise RuntimeError("private fixture diagnostic")

                    def interrupt(_call, value):
                        os.kill(os.getpid(), signal.SIGTERM)
                        return value

                    hook = fixture.before if event == "before" else fixture.after
                    hook[step] = interrupt if event == "signal" else fail
                    result = fixture.execute()
                    self.assertEqual(result["status"], "interrupted" if event == "signal" else "failed", result)
                    self.assertEqual(result["failedStep"], step)
                    self.assertNotIn("private fixture diagnostic", json.dumps(result))
                    expected = MAIN[:MAIN.index(step) + 1] + (NO_ARM if step == "preflight" else CLEAN)
                    self.assertEqual(tuple(fixture.calls), expected)
                    self.assert_clean(fixture)

    def test_teardown_keeps_expiry_until_cleanup_and_independent_checks_succeed(self):
        failures = {
            "stop-local-writers": ["stop-local-writers", "audit", "verify-local"],
            "cleanup": ["cleanup", "audit"],
            "disarm-expiry": ["disarm-expiry", "verify-expiry-inactive"],
        }
        for step in CLEAN:
            with self.subTest(step=step):
                fixture = self.fixture()

                def fail(_call):
                    raise RuntimeError("private fixture diagnostic")

                fixture.before[step] = fail
                result = fixture.execute()
                self.assertEqual(result["status"], "teardown-unverified", result)
                self.assertEqual(result["teardownFailures"], failures.get(step, [step]))
                self.assertIn("audit", fixture.calls)
                self.assertIn("verify-local", fixture.calls)
                self.assertEqual(fixture.armed, step != "verify-expiry-inactive")
                if step in CLEAN[:4]:
                    self.assertNotIn("disarm-expiry", fixture.calls)
                if step == "stop-local-writers":
                    self.assertNotIn("cleanup", fixture.calls)

    def test_signals_during_teardown_do_not_interrupt_cleanup(self):
        for step, sig in zip(CLEAN, (signal.SIGINT, signal.SIGTERM, signal.SIGHUP) * 2, strict=True):
            with self.subTest(step=step):
                fixture = self.fixture()
                fixture.before[step] = lambda _call: os.kill(os.getpid(), sig)
                self.assertEqual(fixture.execute()["status"], "passed")
                self.assert_clean(fixture)

    def test_plan_time_reserve_and_adapter_bound_stop_future_mutations(self):
        fixture = self.fixture()

        def time_passed(_call, value):
            fixture.at = fixture.plan.expires_at - pair.RESERVE - pair.BOUNDS["backup-relay"] + 1
            return value

        fixture.after["backup-app"] = time_passed
        self.assertEqual(fixture.execute()["failedStep"], "backup-relay")
        self.assertNotIn("backup-relay", fixture.calls)
        self.assert_clean(fixture)
        fixture = self.fixture()

        def timed_out(call, value):
            fixture.monotonic += call.timeout_seconds + 1
            return value

        fixture.after["create-original"] = timed_out
        self.assertEqual(fixture.execute()["failedStep"], "create-original")
        self.assertNotIn("install-original-app", fixture.calls)
        self.assert_clean(fixture)

    def test_bounded_child_is_stopped_on_timeout_and_interrupt(self):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                fixture = self.fixture()
                runner = Runner()

                def real_child(call):
                    timer = None
                    if interrupted:
                        timer = threading.Timer(0.15, os.kill, args=(os.getpid(), signal.SIGINT))
                        timer.start()
                    try:
                        short = replace(call, deadline=time.monotonic() + 0.4, monotonic=time.monotonic)
                        short.run_child(runner, [sys.executable, "-B", "-c", "import time; time.sleep(20)"],
                                        env={}, grace=0.1)
                    finally:
                        if timer is not None:
                            timer.cancel()
                            timer.join()

                fixture.before["preflight"] = real_child
                result = fixture.execute()
                self.assertEqual(result["status"], "interrupted" if interrupted else "failed", result)
                self.assertEqual(result["failedStep"], "preflight")
                self.assertIsNone(runner.current)
                self.assertEqual(runner.leftovers, [])
                self.assert_clean(fixture)

    def test_evidence_failure_stops_at_guard(self):
        changes = (
            ("preflight", lambda x: replace(x, storage_preflight_passed=False)),
            ("preflight", lambda x: replace(x, isolated_and_synthetic=False)),
            ("preflight", lambda x: replace(x, adapter_sha256="e" * 64)),
            ("arm-expiry", lambda _x: False),
            ("create-original", lambda x: replace(x, hosts=x.hosts[:1])),
            ("create-original", lambda x: replace(x, hosts=(replace(x.hosts[0], server_id=1), x.hosts[1]))),
            ("install-original-app", lambda x: replace(x, writers_held=False)),
            ("seed-and-check", lambda x: dict(x, memberAdminDenied=False)),
            ("hold-original", lambda x: replace(x, writers_stopped=1)),
            ("hold-original", lambda x: replace(x, state={"app": {}})),
            ("hold-original", lambda x: replace(x, last_writes=dict(x.last_writes, app=START - 1))),
            ("backup-app", lambda x: replace(x, storage_scope=pair.digest("builder"))),
            ("backup-app", lambda x: replace(x, last_write_at=x.last_write_at - 1)),
            ("backup-relay", lambda x: replace(x, snapshot_id="0")),
            ("check-before-retire", lambda x: replace(x, reader_scope=pair.digest("builder"))),
            ("check-before-retire", lambda x: replace(x, snapshots=x.snapshots[:1])),
            ("confirm-original-hold", lambda x: replace(x, held_since=x.held_since - 1)),
            ("retire-original", lambda x: dict(x, absenceReads=2)),
            ("retire-original", lambda x: dict(x, verifiedAbsent={})),
            ("retire-original", lambda x: dict(x, unresolvedDispatches=["original"])),
            ("install-replacement-app", lambda x: replace(x, blank_disk_verified=False)),
            ("install-replacement-app", lambda x: replace(x, pin_sha256=pair.digest(["pin", 10]))),
            ("check-before-restore", lambda x: replace(x, full_read_and_reconciled=False)),
            ("restore-app", lambda x: replace(x, state={})),
            ("restore-relay", lambda x: replace(x, writers_held=False)),
            ("verify-replacement", lambda x: replace(x, peer_reconnected=False)),
            ("verify-replacement", lambda x: replace(x, checks=dict(x.checks, peerMutationDenied=1))),
            ("verify-replacement", lambda x: replace(x, write_holds_intact=False)),
        )
        for step, change in changes:
            with self.subTest(step=step, change=change):
                fixture = self.fixture()
                fixture.after[step] = lambda _call, value: change(value)
                result = fixture.execute()
                self.assertEqual(result["status"], "failed", result)
                self.assertEqual(result["failedStep"], step)
                self.assertEqual(tuple(fixture.calls), MAIN[:MAIN.index(step) + 1]
                                 + (NO_ARM if step == "preflight" else CLEAN))
                self.assert_clean(fixture)

    def test_duplicate_role_backups_stop_before_independent_read(self):
        for field in ("snapshot_id", "repository_config_sha256", "escrow_sha256"):
            with self.subTest(field=field):
                fixture = self.fixture()
                shared = {}
                def remember(_call, app):
                    shared[field] = getattr(app, field)
                    return app
                fixture.after["backup-app"] = remember
                fixture.after["backup-relay"] = lambda _, relay: replace(relay, **shared)
                result = fixture.execute()
                self.assertEqual(result["failedStep"], "backup-relay", result)
                self.assertNotIn("check-before-retire", fixture.calls)
                self.assertNotIn("retire-original", fixture.calls)
                self.assert_clean(fixture)

    def test_swapped_roles_and_changed_dispatch_are_refused(self):
        for fault in ("swap", "stale"):
            with self.subTest(fault=fault):
                fixture = self.fixture()

                def changed(_call, value):
                    if fault == "swap":
                        return replace(value, hosts=tuple(replace(host, server_id=other.server_id, ip_id=other.ip_id)
                                                         for host, other in zip(value.hosts, reversed(value.hosts))))
                    with (fixture.directory / "original-input.json").open("a") as stream:
                        stream.write(" ")
                    return value

                fixture.after["create-original"] = changed
                self.assertEqual(fixture.execute()["failedStep"], "create-original")
                self.assert_clean(fixture)

    def test_changed_original_receipt_and_missing_durable_proof_prevent_retirement(self):
        for fault in ("created-receipt", "proof-write"):
            with self.subTest(fault=fault):
                fixture = self.fixture()
                write_private = pair.lease.write_private

                def write(path, value):
                    if fault == "proof-write" and path.name == pair.RECOVERY_PROOF:
                        raise OSError("cannot record recovery proof")
                    return write_private(path, value)

                def alter(_call, value):
                    if fault == "created-receipt":
                        with (fixture.directory / "original-created.json").open("a") as stream:
                            stream.write(" ")
                    return value

                fixture.after["confirm-original-hold"] = alter
                with patch.object(pair.lease, "write_private", write):
                    result = fixture.execute()
                self.assertEqual(result["status"], "failed", result)
                self.assertEqual(result["failedStep"], "retire-original")
                self.assertNotIn("retire-original", fixture.calls)
                self.assertNotIn("create-replacement", fixture.calls)
                self.assert_clean(fixture)

    def test_corrupted_backups_fail_before_retirement_or_restore(self):
        for preceding, fails_at in (("backup-relay", "check-before-retire"), ("retire-original", "check-before-restore")):
            with self.subTest(preceding=preceding):
                fixture = self.fixture()

                def damage(_call, value):
                    target, = fixture.storage.glob("*/media")
                    target.write_text("mutated fixture bytes")
                    return value

                fixture.after[preceding] = damage
                self.assertEqual(fixture.execute()["failedStep"], fails_at)
                self.assert_clean(fixture)

    def test_missing_or_unresolved_resource_receipt_keeps_expiry_armed(self):
        for bad in ({"verifiedAbsent": {}}, {"unresolvedDispatches": ["replacement"]}):
            with self.subTest(bad=bad):
                fixture = self.fixture()
                fixture.after["cleanup"] = lambda _call, value: dict(value, **bad)
                self.assertEqual(fixture.execute()["teardownFailures"], ["cleanup"])
                self.assertTrue(fixture.armed)

    def test_independent_inventory_sees_baseline_drift(self):
        fixture = self.fixture()
        fixture.after["audit"] = lambda _call, value: dict(value, servers=[])
        self.assertEqual(fixture.execute()["teardownFailures"], ["audit"])
        self.assertTrue(fixture.armed)

    def test_failed_result_write_does_not_change_cleanup(self):
        fixture = self.fixture()
        write_private = pair.lease.write_private

        def write(path, value):
            if path.name == pair.RESULT:
                raise OSError("no spare space")
            return write_private(path, value)

        with patch.object(pair.lease, "write_private", write):
            result = fixture.execute()
        self.assertEqual(result["status"], "evidence-incomplete", result)
        self.assertIs(result["receiptWritten"], False)
        self.assert_clean(fixture)
        with self.assertRaises(pair.Refused):
            fixture.execute()


if __name__ == "__main__":
    unittest.main()
