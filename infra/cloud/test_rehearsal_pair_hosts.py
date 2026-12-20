"""Exercise the production host adapter with pinned SSH and synthetic inventory."""

import base64
from dataclasses import asdict, replace
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest

import rehearsal_pair_hosts as hosts
from rehearsal_lease_driver import Outcome
from test_rehearsal_pair_hold import Fixture, NOW, SYSTEM, hold, pair


class HostFixture(Fixture):
    def __init__(self, root):
        super().__init__(root)
        self.adapter = hosts.PairHosts(self.cfg, self, self.inventory, deploy_secrets=self.deploy,
                                       observe_seed=self.seeded, observe_replacement=self.accepted,
                                       repository_config=self.config, now=lambda: NOW)
        self.deployed = []
        self.state = {role: "blank" for role in pair.lease.ROLES}
        self.ids = {role: pair.digest(["new", role]) for role in pair.lease.ROLES}
        self.files = {role: {name: pair.digest(name) for name in required}
                      for role, required in hosts.REQUIRED_FILES.items()}
        self.files["app"]["/var/lib/terrace-cms-media/test photo"] = "a" * 64
        self.published = set()
        self.remote = []

    def deploy(self, call, endpoint):
        assert self.boot[endpoint.host.role] == endpoint.boot_id
        assert endpoint.pin.name == f"{endpoint.host.phase}-{endpoint.host.role}-installed-known-hosts"
        self.deployed.append(endpoint.host)

    def seeded(self, _call, endpoints):
        assert len(endpoints) == 2 and all(self.state[role] == "active" for role in self.state)
        return hosts.Seeded(self.capture.state, dict.fromkeys(pair.ACCESS_CHECKS, True),
                            dict.fromkeys(pair.lease.ROLES, NOW))

    def config(self, call, host, identifier):
        assert call.step == f"backup-{host.role}" and identifier == self.ids[host.role]
        return pair.digest(["fixture repository", host.role])

    def accepted(self, _call, endpoints):
        return pair.Acceptance(tuple(endpoint.host for endpoint in endpoints), self.capture.state,
                               dict.fromkeys(pair.ACCESS_CHECKS, True), self.fault != "no-peer", True)

    def run(self, argv, timeout, *, label, cwd, env, grace, interrupted, stdout_only):
        assert stdout_only
        assert cwd == self.directory and label == "production host SSH" and timeout > 0
        assert "StrictHostKeyChecking=yes" in argv and "IdentitiesOnly=yes" in argv
        assert "IdentityAgent=none" in argv and "ClearAllForwardings=yes" in argv
        assert "-T" in argv and "GlobalKnownHostsFile=/dev/null" in argv
        command = shlex.split(argv[-1])
        assert command[:4] == ["sudo", "-n", "timeout", "--kill-after=5"]
        assert int(command[4]) < timeout
        assert command[5:7] == ["bash", "-c"]
        script = command[7]
        boot, system, role, *args = command[9:]
        assert boot == self.boot[role] and system == SYSTEM
        assert script.startswith(hosts.INSTALLED)
        self.remote.append((role, script, args))
        body = script.removeprefix(hosts.INSTALLED)
        if body.endswith(hold.READ_HOLD):
            lines = [f"terrace-held-v1 {boot}"]
            for unit in args:
                active = "active" if self.fault == "active-writer" and unit == "nginx.service" else "inactive"
                stamps = "11 12 13" if self.fault == "changed-transition" and role == "relay" else "1 2 3"
                lines.append(f"{unit} {active} {stamps}")
            return Outcome(0, ("\n".join(lines) + "\n").encode())
        if body == hosts.NEW:
            assert any(host.role == role and host.phase == "original" for host in self.deployed)
            self.state[role] = "active"
        elif body == hosts.ACTIVE_HOLDS:
            assert self.state[role] == "active"
            return Outcome(0, b"released\n" if self.fault == "released" else b"terrace-active-holds-v1\n")
        elif body == hosts.VERIFY_IDENTITY:
            assert role == "app" and self.state[role] == "active"
            assert self.remote[-2][1].endswith(hosts.QUIESCE)
            assert "terrace-identity-health.timer" in self.remote[-2][2]
            if self.fault == "identity-failure":
                return Outcome(1, b"", None, True)
        elif body == hosts.QUIESCE:
            if "nginx.service" in args:
                if role == "app":
                    assert not set(args).intersection({"postgresql.target", "postgresql-setup.service", "postgresql.service"})
                self.state[role] = "quiesced-except-pg" if role == "app" else "held"
            if tuple(args) == hosts.PG:
                assert role == "app"
                self.state[role] = "held"
        elif body == hosts.LIST_SNAPSHOTS:
            entries = []
            if role in self.published:
                entries.append({"hostname": role, "id": self.ids[role], "tags": ["terrace"],
                                "time": datetime.fromtimestamp(NOW, timezone.utc).isoformat()})
                if self.fault == "ambiguous-snapshot":
                    entries.append({**entries[0], "id": "f" * 64})
            return Outcome(0, json.dumps(entries).encode())
        elif body == hosts.BACKUP_PRIMARY:
            assert self.state[role] == ("quiesced-except-pg" if role == "app" else "held")
            if self.fault == "guest-error":
                return Outcome(1, b"protected failure\nterrace-guest-line 17\n", None, True)
            if self.fault == "backup-failure":
                return Outcome(1, b"protected failure", None, True)
            self.published.add(role)
        elif body == hosts.READ_MANIFEST:
            assert role in self.published and self.state[role] == "held"
            return Outcome(0, json.dumps(self.files[role]).encode())
        elif body == hosts.READ_ESCROW_DIGEST:
            return Outcome(0, (pair.digest(["escrow", role]) + "\n").encode())
        elif body == hosts.RESTORE_STAGE:
            assert self.state[role] == "blank" and args == [self.ids[role]]
            assert any(host.role == role and host.phase == "replacement" for host in self.deployed)
            self.state[role] = "staged"
        elif body == hosts.STAGED_HASHES:
            assert self.state[role] == "staged"
            if self.fault == "damaged-restore":
                return Outcome(0, b"")
            return Outcome(0, "".join(f"{digest}  .{name}\0" for name, digest in self.files[role].items()).encode())
        elif body == hosts.RESTORE_LOAD:
            assert self.state[role] == "staged"
            self.state[role] = "loaded"
        elif body == hosts.ADOPT_RESTORED:
            assert self.state[role] == "loaded"
            self.state[role] = "active"
        elif body == hosts.MIGRATE:
            assert role == "app" and self.state[role] == "active"
        else:
            raise AssertionError("unknown production command")
        return Outcome(0, b"")

    def original(self):
        self.adapter.seed_and_check(self.call("seed-and-check"), self.hosts)
        capture = self.adapter.hold_original(self.call("hold-original"), self.hosts)
        return tuple(self.adapter.backup(self.call(f"backup-{host.role}"), host, capture) for host in self.hosts)

    def replacement(self, snapshots):
        self.model.cleanup_provider("original", {"servers": {host.server_id for host in self.hosts},
                                                  "primary_ips": {host.ip_id for host in self.hosts}})
        replacement = self.model._op_create(None, "replacement").hosts
        for host in replacement:
            role = host.role
            prefix = f"replacement-{role}"
            public = base64.b64encode(hold.rescue.KEY_PREFIX + bytes([host.server_id]) * 32).decode("ascii")
            address = f"8.8.4.{host.ip_id}"
            boot = f"{host.server_id:08x}-1111-aaaa-2222-222222222222"
            self.boot[role] = boot
            self.state[role] = "blank"
            binding = {"run": self.plan.run, "phase": "replacement", "role": role, "ipv4": address,
                       "expires": self.plan.expires_at, "serverId": host.server_id}
            disk = pair.digest(["disk", host.server_id])
            plan_path = self.directory / f"{prefix}-install.json"
            pair.lease.write_private(plan_path, {"system": SYSTEM, "diskSha256": disk})
            _, plan_sha = hold.rescue.read_json(plan_path)
            pair.lease.write_private(self.directory / f"{prefix}-installed.json", {
                "binding": binding, "mountedExt4Verified": True, "system": SYSTEM, "planSha256": plan_sha,
                "installedHostKey": public,
            })
            pair.lease.write_private(self.directory / f"{prefix}-installed-boot.json", binding)
            pair.lease.write_private(self.directory / f"{prefix}-production-install-proof.json", {
                "productionInputsSha256": self.plan.production_inputs_sha256, "serverId": host.server_id,
                "ipId": host.ip_id, "diskSha256": disk, "planSha256": plan_sha,
                "pinSha256": hashlib.sha256(public.encode()).hexdigest(), "installedBootId": boot,
                "blankDiskVerified": True, "writersHeld": True,
            })
            pin = self.directory / f"{prefix}-installed-known-hosts"
            pin.write_text(f"{address} ssh-ed25519 {public}\n")
            pin.chmod(0o600)
        exports = [{"role": role,
                    "manifestSha256": pair.private_json(self.directory, hosts.record_name(role, "backup"))["manifestSha256"]}
                   for role in pair.lease.ROLES]
        witness = {"schema": 1, "run": self.plan.run, "step": "check-before-restore",
                   "approvalSha256": self.plan.approval_sha256(), "readerScope": self.plan.reader_scope,
                   "snapshots": [asdict(item) for item in snapshots], "exports": exports}
        pair.lease.write_private(self.directory / (hosts.READBACK + "-started.json"), witness)
        pair.lease.write_private(self.directory / (hosts.READBACK + "-verified.json"), {**witness, "verified": True})
        return replacement


class PairHostsTest(unittest.TestCase):
    def fixture(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        return HostFixture(Path(root.name).resolve())

    def test_paired_capture_and_replacement_use_native_command_paths(self):
        f = self.fixture()
        snapshots = f.original()
        self.assertTrue(pair.distinct_backups(snapshots))
        self.assertEqual(f.state, {"app": "held", "relay": "held"})
        for snapshot in snapshots:
            path = f.adapter.manifest_path(f.call("check-before-retire"), snapshot)
            expected = hosts.reader._expected_file(path)
            self.assertEqual(expected["files"], f.files[snapshot.host.role])
        replacement = f.replacement(snapshots)
        for host, snapshot in zip(replacement, snapshots, strict=True):
            restored = f.adapter.restore(f.call(f"restore-{host.role}"), host, snapshot)
            self.assertTrue(restored.writers_held)
        accepted = f.adapter.verify_replacement(f.call("verify-replacement"), replacement)
        self.assertEqual(accepted.state, f.capture.state)
        self.assertTrue(accepted.peer_reconnected and accepted.write_holds_intact)
        self.assertEqual(f.deployed, [*f.hosts, *replacement])
        self.assertFalse(any("arm-timers" in script for _, script, _ in f.remote))

    def test_failed_ssh_keeps_only_location_and_fixed_binding(self):
        f = self.fixture()
        f.adapter.seed_and_check(f.call("seed-and-check"), f.hosts)
        f.fault = "guest-error"
        with self.assertRaises(pair.Refused):
            f.adapter.hold_original(f.call("hold-original"), f.hosts)
        record = pair.private_json(f.directory, "production-pair-original-app-hold-original-failure.json")
        self.assertEqual((record["source"], record["line"]), ("guest", 17))
        self.assertNotIn("protected failure", json.dumps(record))

    def test_failed_fresh_identity_check_blocks_capture(self):
        f = self.fixture()
        f.adapter.seed_and_check(f.call("seed-and-check"), f.hosts)
        f.fault = "identity-failure"
        with self.assertRaises(pair.Refused):
            f.adapter.hold_original(f.call("hold-original"), f.hosts)
        self.assertFalse(f.published)
        self.assertFalse((f.directory / hosts.CAPTURE).exists())

    def test_app_backup_failure_stops_postgresql_and_never_publishes_capture(self):
        f = self.fixture()
        f.adapter.seed_and_check(f.call("seed-and-check"), f.hosts)
        f.fault = "backup-failure"
        with self.assertRaises(pair.Refused):
            f.adapter.hold_original(f.call("hold-original"), f.hosts)
        self.assertEqual(f.state["app"], "held")
        self.assertFalse((f.directory / hosts.CAPTURE).exists())

    def test_ambiguous_snapshot_refused(self):
        f = self.fixture()
        f.adapter.seed_and_check(f.call("seed-and-check"), f.hosts)
        f.fault = "ambiguous-snapshot"
        with self.assertRaises(pair.Refused):
            f.adapter.hold_original(f.call("hold-original"), f.hosts)
        self.assertFalse((f.directory / hosts.CAPTURE).exists())

    def test_changed_writer_fingerprint_prevents_relay_backup(self):
        f = self.fixture()
        f.adapter.seed_and_check(f.call("seed-and-check"), f.hosts)
        capture = f.adapter.hold_original(f.call("hold-original"), f.hosts)
        f.fault = "changed-transition"
        with self.assertRaises(pair.Refused):
            f.adapter.backup(f.call("backup-relay"), f.hosts[1], capture)
        self.assertEqual(f.published, {"app"})

    def test_changed_manifest_prevents_readback(self):
        f = self.fixture()
        snapshot, _relay = f.original()
        path = f.adapter.manifest_path(f.call("check-before-retire"), snapshot)
        path.write_text("{}")
        with self.assertRaises(pair.Refused):
            f.adapter.manifest_path(f.call("check-before-retire"), snapshot)

    def test_unapproved_restore_snapshot_never_connects(self):
        f = self.fixture()
        snapshots = f.original()
        app, _relay = f.replacement(snapshots)
        before = len(f.remote)
        with self.assertRaises(pair.Refused):
            f.adapter.restore(f.call("restore-app"), app, replace(snapshots[0], snapshot_id="e" * 64))
        self.assertEqual(before, len(f.remote))

    def test_damaged_staging_never_loads_or_adopts(self):
        f = self.fixture()
        snapshots = f.original()
        app, _relay = f.replacement(snapshots)
        f.fault = "damaged-restore"
        with self.assertRaises(pair.Refused):
            f.adapter.restore(f.call("restore-app"), app, snapshots[0])
        self.assertEqual(f.state["app"], "staged")
        self.assertFalse((f.directory / hosts.record_name("app", "restored")).exists())

    def test_acceptance_requires_observed_peer_and_active_holds(self):
        f = self.fixture()
        snapshots = f.original()
        replacement = f.replacement(snapshots)
        for host, snapshot in zip(replacement, snapshots, strict=True):
            f.adapter.restore(f.call(f"restore-{host.role}"), host, snapshot)
        for mode in ("released", "no-peer"):
            with self.subTest(mode=mode), self.assertRaises(pair.Refused):
                f.fault = mode
                f.adapter.verify_replacement(f.call("verify-replacement"), replacement)

    def test_stale_installed_pin_and_cancelled_call_never_connect(self):
        f = self.fixture()
        with self.assertRaises(InterruptedError):
            f.adapter.seed_and_check(f.call("seed-and-check", cancelled=True), f.hosts)
        self.assertFalse(f.remote)
        (f.directory / "original-relay-installed-known-hosts").write_text("invalid")
        with self.assertRaises(pair.Refused):
            f.adapter.seed_and_check(f.call("seed-and-check"), f.hosts)
        self.assertFalse(f.remote)

    def test_unadopted_guard_reads_the_real_production_status_prefix(self):
        f = self.fixture()
        native = Path(__file__).resolve().parents[2] / "platform/production/terrace-production.sh"
        prelude = r"""
terrace-production() (
    id() { printf '0\n'; }
    systemctl() {
        [[ $* == 'is-active terrace-production.target' ]]
        printf '%s\n' "$FIXTURE_TARGET"
        [[ $FIXTURE_TARGET == active ]]
    }
    state_dir=$FIXTURE_STATE
    current_system=$state_dir
    profile=$state_dir/system
    adopted=$state_dir/adopted
    adopting=$state_dir/adopting
    hold=$state_dir/timers-held
    service_hold=$state_dir/service-timers-held
    deploy_keys=(synthetic)
    . "$FIXTURE_NATIVE" "$@"
)
"""
        program = prelude + hosts.UNADOPTED.replace("/var/lib/terrace-production/adopting",
                                                    str(f.directory / "adopting"))
        environment = {**os.environ, "FIXTURE_STATE": str(f.directory), "FIXTURE_NATIVE": str(native)}
        command = ["bash", "-euo", "pipefail", "-c"]
        initial = subprocess.run([*command, prelude + "terrace-production status"],
                                 env={**environment, "FIXTURE_TARGET": "inactive"},
                                 capture_output=True, text=True, timeout=5, check=True)
        self.assertEqual(initial.stdout.splitlines()[:2], ["not adopted: no writer starts at boot", "inactive"])
        self.assertIn("deploy path: on, 1 trusted deploy key(s)", initial.stdout)
        for marker, target, expected in ((None, "inactive", True), (None, "active", False),
                                         ("adopting", "inactive", False), ("adopted", "inactive", False)):
            path = f.directory / marker if marker else None
            if path:
                path.write_text("fixture")
            with self.subTest(marker=marker, target=target):
                result = subprocess.run([*command, program], env={**environment, "FIXTURE_TARGET": target},
                                        capture_output=True, timeout=5, check=False)
                self.assertEqual(result.returncode == 0, expected, result.stderr)
            if path:
                path.unlink()

    def test_backup_only_adjusts_private_root_owned_state_for_postgres(self):
        f = self.fixture()
        prelude = r"""
role=app
systemctl() { return 0; }
stat() { printf '%s\n' "$OWNER_MODE"; }
chmod() { [[ $1 == 0711 && $2 == "$STATE" ]]; }
terrace-backup() { [[ $* == 'run primary' ]]; }
"""
        state = f.directory / "state"
        state.mkdir()
        script = prelude + hosts.BACKUP_PRIMARY.replace("state=/var/lib/terrace-backup", 'state="$STATE"')
        for mode in ("0:0:700", "0:0:711", "0:0:777", "1:0:700", "0:1:711"):
            env = {**os.environ, "OWNER_MODE": mode, "STATE": str(state)}
            result = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, timeout=3,
                                    capture_output=True, check=False)
            self.assertEqual(result.returncode == 0, mode in ("0:0:700", "0:0:711"))
        link = f.directory / "untrusted"
        link.symlink_to(state)
        result = subprocess.run(["bash", "-euo", "pipefail", "-c", script], timeout=3,
                                env={**env, "OWNER_MODE": "0:0:700", "STATE": str(link)},
                                capture_output=True, check=False)
        self.assertNotEqual(result.returncode, 0)

    def test_shell_programs_parse_with_bash(self):
        for name in ("NEW", "MIGRATE", "QUIESCE", "BACKUP_PRIMARY", "LIST_SNAPSHOTS", "READ_MANIFEST",
                     "READ_ESCROW_DIGEST", "RESTORE_STAGE", "STAGED_HASHES", "RESTORE_LOAD", "ADOPT_RESTORED",
                     "ACTIVE_HOLDS"):
            script = getattr(hosts, name)
            with self.subTest(script=name):
                subprocess.run(["bash", "-n"], input=hosts.INSTALLED + script, text=True, capture_output=True, check=True)


if __name__ == "__main__":
    unittest.main()
