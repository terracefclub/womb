"""Offline production writer hold checks with synthetic provider and SSH evidence."""

import base64
from dataclasses import asdict, replace
import fcntl
import hashlib
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import time
import unittest

import rehearsal_pair_hold as hold
from rehearsal_lease_driver import Config, Outcome
import rehearsal_production_transition as transition
from rehearsal_production_provider import ProductionProvider
from test_rehearsal_production_pair import LocalPair, RUN, START, pair


NOW = START + 100
SYSTEM = "/nix/store/" + "a" * 32 + "-nixos-system-fixture"


class Fixture:
    def __init__(self, root):
        self.model = LocalPair(root)
        self.directory = self.model.directory
        self.plan = self.model.plan
        self.cfg = Config(self.directory)
        self.credential = pair.digest("fixture provider credential")
        self.model.manifest["credentialSha256"] = self.credential
        self.model.api.credential_sha256 = self.credential
        self.model._op_arm_expiry(None)
        pair.lease.write_private(self.directory / pair.STARTED,
                                 {"run": RUN, "approvedSha256": self.plan.approval_sha256()})
        os.close(os.open(self.directory / "lock", os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        self.hosts = self.model._op_create(None, "original").hosts
        self.capture = pair.Capture({role: {name: pair.digest([role, name]) for name in names}
                                     for role, names in pair.ROLE_DATA.items()},
                                    dict.fromkeys(pair.lease.ROLES, START + 10), START + 20, True)
        self.snapshots = tuple(pair.Snapshot(host, self.plan.storage_scope, pair.digest(host.role),
                                             pair.digest(["repo", host.role]), pair.digest(["escrow", host.role]),
                                             pair.digest(self.capture.state[host.role]), START + 10, START + 30)
                               for host in self.hosts)
        self.calls = []
        self.boot = {}
        self.fault = None
        self.inventory_read_with_lock = None
        key = self.directory / hold.lease_host_steps.OPERATOR_KEY
        key.write_text("synthetic private file")
        key.chmod(0o600)
        for index, host in enumerate(self.hosts, 1):
            address = f"8.8.4.{host.ip_id}"  # Global-shaped in-memory fixture. No SSH or provider packet is sent.
            binding = {"run": RUN, "phase": "original", "role": host.role, "ipv4": address,
                       "expires": self.plan.expires_at, "serverId": host.server_id}
            prefix = f"original-{host.role}"
            key = base64.b64encode(hold.rescue.KEY_PREFIX + bytes([index]) * 32).decode("ascii")
            self.boot[host.role] = f"{index:08x}-1111-aaaa-2222-222222222222"
            plan_path = self.directory / f"{prefix}-install.json"
            pair.lease.write_private(plan_path, {"system": SYSTEM, "diskSha256": pair.digest("disk")})
            _, plan_sha = hold.rescue.read_json(plan_path)
            pair.lease.write_private(self.directory / f"{prefix}-installed.json", {
                "binding": binding, "mountedExt4Verified": True, "system": SYSTEM, "planSha256": plan_sha,
                "installedHostKey": key,
            })
            pair.lease.write_private(self.directory / f"{prefix}-installed-boot.json", binding)
            pair.lease.write_private(self.directory / f"{prefix}-production-install-proof.json", {
                "productionInputsSha256": self.plan.production_inputs_sha256, "serverId": host.server_id,
                "ipId": host.ip_id, "diskSha256": pair.digest("disk"), "planSha256": plan_sha,
                "pinSha256": hashlib.sha256(key.encode()).hexdigest(), "installedBootId": self.boot[host.role],
                "blankDiskVerified": True, "writersHeld": True,
            })
            pin = self.directory / f"{prefix}-installed-known-hosts"
            pin.write_text(f"{address} ssh-ed25519 {key}\n")
            pin.chmod(0o600)
        self.verifier = hold.PairHoldVerifier(self.cfg, self, self.inventory, now=lambda: NOW)

    def inventory(self):
        with (self.directory / "lock").open("r+b") as check:
            try:
                fcntl.flock(check, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.inventory_read_with_lock = False
            except BlockingIOError:
                self.inventory_read_with_lock = True
        return self.model.api.inventory()

    def run(self, argv, timeout, *, label, cwd, env, grace, interrupted, stdout_only):
        assert stdout_only
        self.calls.append((argv, timeout))
        command = shlex.split(argv[-1])
        boot, system, role, *units = command[9:]
        assert boot == self.boot[role] and system == SYSTEM and tuple(units) == hold.units_for(role)
        if self.fault == "runner-interrupt":
            return Outcome(143, b"", "interrupted", True)
        if self.fault == "dirty-group":
            return Outcome(0, b"", None, False)
        if self.fault == "wrong-boot":
            boot = self.boot["relay"] if role == "app" else self.boot["app"]
        if self.fault == "missing-unit":
            units.pop()
        stamps = "11 12 13" if self.fault == "changed-transition" and role == "relay" else "1 2 3"
        lines = [f"terrace-held-v1 {boot}"]
        for unit in units:
            active = "active" if self.fault == "active-writer" and unit == "postgresql.service" else "inactive"
            lines.append(f"{unit} {active} {stamps}")
        return Outcome(0, ("\n".join(lines) + "\n").encode())

    def call(self, step, *, cancelled=False, seconds=None):
        limit = pair.BOUNDS[step]
        return pair.Call(self.plan, self.directory, step, limit, lambda: cancelled,
                         time.monotonic() + (limit if seconds is None else seconds), time.monotonic)

    def initial(self):
        self.verifier.record_after_backup(self.call("check-before-retire"), self.hosts, self.capture, self.snapshots)

    def recovery(self, **replacement):
        proof = {"schema": 1, "run": RUN, "approvedSha256": self.plan.approval_sha256(),
                 "originalBindingSha256": pair.original_binding(self.directory),
                 "originalHosts": [asdict(host) for host in self.hosts], "capture": asdict(self.capture),
                 "independentReadback": asdict(pair.Readback(self.plan.reader_scope, self.snapshots, True))}
        pair.lease.write_private(self.directory / pair.RECOVERY_PROOF, {**proof, **replacement})

    def retire(self):
        authority = transition.Authority(self.plan, self.plan.approval_sha256(), self.plan.adapter_sha256,
                                         self.credential, lambda: self.plan.production_inputs_sha256,
                                         lambda: True, self.model.api.inventory)
        provider = ProductionProvider(authority, self.model.api, now=lambda: NOW,
                                      now_ns=lambda: NOW * 10**9, cleanup_delay=0)
        return provider.retire(self.directory, self.verifier.retirement_check(self.call("retire-original")))


class PairHoldTest(unittest.TestCase):
    def fixture(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        return Fixture(Path(root.name).resolve())

    def test_capture_returned_only_after_fresh_witness_and_real_locked_retirement(self):
        f = self.fixture()
        f.initial()
        with self.assertRaisesRegex(pair.Refused, "post-backup scope"):
            f.initial()
        self.assertEqual(f.verifier.confirm_original_hold(f.call("confirm-original-hold"), f.hosts), f.capture)
        self.assertFalse(f.inventory_read_with_lock)
        f.recovery()
        receipt = f.retire()
        self.assertTrue(f.inventory_read_with_lock)
        self.assertEqual(receipt["verifiedAbsent"]["servers"], [10, 12])
        self.assertEqual(f.model.api.deleted, [("servers", 10), ("servers", 12), ("primary_ips", 11),
                                               ("primary_ips", 13)])
        self.assertEqual(len(f.calls), 6)
        argv, timeout = f.calls[-1]
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn(f"UserKnownHostsFile={f.directory}/original-relay-installed-known-hosts", argv)
        self.assertIn("IdentityAgent=none", argv)
        self.assertIn("operator@8.8.4.13", argv)
        self.assertLessEqual(timeout, hold.SSH_SECONDS)

    def test_reboot_restart_and_active_writer_block_before_any_delete(self):
        for fault in ("changed-transition", "wrong-boot", "active-writer", "missing-unit", "dirty-group"):
            with self.subTest(fault=fault):
                f = self.fixture()
                f.initial()
                f.recovery()
                f.fault = fault
                with self.assertRaises(pair.Refused):
                    f.retire()
                self.assertEqual(f.model.api.deleted, [])
                self.assertFalse((f.directory / transition.RETIREMENT).exists())

    def test_shared_backup_is_rejected_before_ssh(self):
        for field in ("snapshot_id", "repository_config_sha256", "escrow_sha256"):
            with self.subTest(field=field):
                f = self.fixture()
                app, relay = f.snapshots
                f.snapshots = (app, replace(relay, **{field: getattr(app, field)}))
                with self.assertRaises(pair.Refused):
                    f.initial()
                self.assertEqual(f.calls, [])
                self.assertFalse((f.directory / hold.RECEIPT).exists())

    def test_snapshot_or_recovery_drift_blocks_before_observation(self):
        f = self.fixture()
        wrong = replace(f.snapshots[0], last_write_at=START + 9)
        with self.assertRaisesRegex(pair.Refused, "does not cover"):
            f.verifier.record_after_backup(f.call("check-before-retire"), f.hosts, f.capture, (wrong, f.snapshots[1]))
        self.assertEqual(f.calls, [])
        f.initial()
        different = replace(f.snapshots[0], snapshot_id=pair.digest("different fixture snapshot"))
        readback = asdict(pair.Readback(f.plan.reader_scope, (different, f.snapshots[1]), True))
        f.recovery(independentReadback=readback)
        with self.assertRaisesRegex(pair.Refused, "recovery proof differs"):
            f.retire()
        self.assertEqual(len(f.calls), 2)
        self.assertEqual(f.model.api.deleted, [])

    def test_changed_pin_and_provider_binding_prevent_ssh(self):
        for fault in ("pin", "address", "ip-id", "install-plan"):
            with self.subTest(fault=fault):
                f = self.fixture()
                if fault == "pin":
                    pin = f.directory / "original-app-installed-known-hosts"
                    pin.write_text("8.8.4.11 ssh-ed25519 " + "z" * 68 + "\n")
                elif fault == "address":
                    f.model.api.data["servers"][-2]["public_net"]["ipv4"]["ip"] = "8.8.4.99"
                    f.model.api.data["primary_ips"][-2]["ip"] = "8.8.4.99"
                elif fault == "ip-id":
                    f.model.api.data["servers"][-2]["public_net"]["ipv4"]["id"] = 99
                else:
                    path = f.directory / "original-app-install.json"
                    path.write_bytes(path.read_bytes() + b" ")
                with self.assertRaises(pair.Refused):
                    f.initial()
                self.assertEqual(f.calls, [])

    def test_interruption_and_no_budget_fail_closed(self):
        f = self.fixture()
        with self.assertRaises(InterruptedError):
            f.verifier.record_after_backup(f.call("check-before-retire", cancelled=True), f.hosts, f.capture, f.snapshots)
        with self.assertRaisesRegex(pair.Refused, "SSH budget"):
            f.verifier.record_after_backup(f.call("check-before-retire", seconds=5), f.hosts, f.capture, f.snapshots)
        self.assertEqual(f.calls, [])
        f.fault = "runner-interrupt"
        with self.assertRaises(InterruptedError):
            f.initial()
        self.assertFalse((f.directory / hold.RECEIPT).exists())

    def test_remote_shell_checks_actual_readback_properties(self):
        # Run the production script with fixed local substitutes instead of systemd or SSH.
        stubs = r"""
        cat() { printf '%s\n' "${FIXTURE_BOOT:-fixture-boot}"; }
        hostname() { echo app; }
        readlink() { echo fixture-system; }
        systemctl() {
            if [[ $1 == list-jobs ]]; then
                if [[ $FAULT == jobs ]]; then echo pending; fi
                return 0
            fi
            unit=${@: -1}
            active=inactive sub=dead pid=0 group=
            if [[ $unit == postgresql-setup.service ]]; then active=active sub=exited; fi
            if [[ $FAULT == timer && $unit == terrace-backup.timer ]]; then active=active; fi
            if [[ $FAULT == pid && $unit == postgresql.service ]]; then pid=17; fi
            if [[ $FAULT == cgroup && $unit == postgresql.service ]]; then group="/system.slice/$unit"; fi
            printf 'Id=%s\nLoadState=loaded\nActiveState=%s\nSubState=%s\nMainPID=%s\nControlPID=0\nControlGroup=%s\n' \
                "$unit" "$active" "$sub" "$pid" "$group"
            printf 'InactiveExitTimestampMonotonic=1\nActiveEnterTimestampMonotonic=2\nInactiveEnterTimestampMonotonic=3\n'
        }
        """
        units = hold.units_for("app")
        for suffix in ("timer", "service"):
            name = "terrace-identity-temporary-admin-check." + suffix
            self.assertIn(name, units)
            self.assertNotIn(name, hold.units_for("relay"))
        f = self.fixture()
        cgroup_root = f.directory / "cgroup"
        group = cgroup_root / "system.slice/postgresql.service"
        group.mkdir(parents=True)
        (group / "cgroup.events").write_text("populated 1\n")
        probe = hold.READ_HOLD.replace("/sys/fs/cgroup", str(cgroup_root))
        for fault in ("", "timer", "pid", "jobs", "boot", "cgroup"):
            with self.subTest(fault=fault):
                args = ["bash", "-c", stubs + probe, "fixture", "fixture-boot", "fixture-system", "app", *units]
                env = {"PATH": os.environ["PATH"], "FAULT": fault}
                if fault == "boot":
                    env["FIXTURE_BOOT"] = "different"
                result = subprocess.run(args, timeout=hold.REMOTE_SECONDS, capture_output=True, env=env, check=False)
                self.assertEqual(result.returncode == 0, not fault)
                if not fault:
                    self.assertTrue(pair.is_digest(hold.hold_fingerprint(result.stdout, "fixture-boot", units)))


if __name__ == "__main__":
    unittest.main()
