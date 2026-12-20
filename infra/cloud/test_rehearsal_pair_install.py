"""Local receipt and command-scope tests. All provider and SSH commands are synthetic."""

import base64
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import threading
import unittest
from unittest.mock import patch

import rehearsal_pair_install as install
from rehearsal_lease_driver import Config, Outcome, Runner, tree_manifest
from rehearsal_production_pair import BOUNDS, Call, Host, Plan, Refused, digest
from test_lease_install_plan import in_store


RUN = "1a" * 16
NEW_BOOT = "01234567-89ab-cdef-0123-456789abcdef"


def public(index):
    data = install.rescue.KEY_PREFIX + bytes([index]) * 32
    return base64.b64encode(data).decode("ascii")


def key_line(index):
    return f"ssh-ed25519 {public(index)} synthetic\n"


class FixtureRunner:
    def __init__(self, fixture):
        self.fixture = fixture
        self.calls = []
        self.fail = {}
        self.proof = f"terrace-installed-v1 {NEW_BOOT}\n".encode()

    def run(self, argv, timeout, *, label, cwd, env, foreground, grace, interrupted):
        self.calls.append((label, argv, timeout))
        f = self.fixture
        host, path = f.current, f.path
        prefix = f"{host.phase}-{host.role}"
        index = install.PHASE_HOSTS.index((host.phase, host.role)) + 1
        binding = {"run": RUN, "phase": host.phase, "role": host.role, "serverId": host.server_id,
                   "ipv4": f"8.8.4.{index}", "expires": f.plan.expires_at}
        ram = f"{index:08x}-0000-0000-0000-000000000000"
        if label in self.fail:
            result = self.fail[label]
            return result() if callable(result) else result
        out = b""
        if label == "check installed operator key":
            out = key_line(33).encode()
        if label == "provider install binding":
            f.write(f"{prefix}-binding-{len(self.calls)}.json", {**binding, "observedAt": int(time.time())})
        if label == "pin stock SSH":
            f.write(f"{prefix}-bootstrap-proof.json", {"synthetic": True})
        if label == "verify RAM installer":
            f.write(f"{prefix}-ram-ready.json", {"bootId": ram})
        if label == "inspect whole disk":
            f.write(f"{prefix}-disk.json", {"binding": binding, "rescueKey": public(42),
                                           "disk": {"device": "/dev/sda", "canonical": "/dev/sda",
                                                    "bootId": ram, "size": 40 * 1024**3, "majorMinor": "8:0"}})
        if label == "record install plan":
            target = f.targets[(host.phase, host.role)]
            # Execute the real planner while stubbing only its ssh-keygen child.
            with patch.object(install.rescue, "checked_process", return_value=key_line(index).encode()):
                sha = install.lease_install_plan.record_plan(path, host.phase, host.role, target.outputs,
                                                            target.host_stage, target.host_public, f.store)
            out = ("Reviewed install plan and installed host key recorded; "
                   f"approve with --install-approved-sha {sha}\n").encode()
        if label == "install reviewed production system":
            plan, sha = install.rescue.read_json(path / f"{prefix}-install.json")
            f.write(f"{prefix}-install-dispatched.json",
                    {"binding": binding, "diskSha256": plan["diskSha256"], "planSha256": sha})
            f.write(f"{prefix}-installed.json", {"binding": binding, "system": plan["system"], "planSha256": sha,
                                                "installedHostKey": public(index), "mountedExt4Verified": True})
        if label == "installed disk boot":
            f.write(f"{prefix}-installed-boot.json", binding)
        if label == "read installed disk and writer hold":
            out = self.proof
        return Outcome(0, out, None, True)


class PairFixture:
    def __init__(self, root):
        self.path = root / RUN
        self.path.mkdir(mode=0o700)
        source = root / "source"
        source.mkdir()
        (source / "fixture").touch()
        self.store = root / "store"
        self.store.mkdir()
        self.config = Config(self.path, source=source, manifest_sha256=tree_manifest(source), kexec_archive=root / "ram",
                             kexec_sha256=digest("archive"), store_dir=self.store)
        self.targets = {}
        self.hosts = []
        for index, (phase, role) in enumerate(install.PHASE_HOSTS, 1):
            stage = root / f"{phase}-{role}"
            stage.mkdir(mode=0o700)
            staged = stage / install.lease_install_plan.STAGED_KEY
            staged.write_text("synthetic key")
            staged.chmod(0o600)
            pin = stage / "host.pub"
            pin.write_text(key_line(index))
            manifest = self.store / f"{phase}-{role}.json"
            manifest.write_text(json.dumps({"schema": 1, "role": role, "device": "/dev/sda",
                                            "system": "/nix/store/" + "a" * 32 + f"-nixos-system-{role}-test",
                                            "disko": "/nix/store/" + "b" * 32 + "-disko",
                                            "installer": "/nix/store/" + "c" * 32 + "-nixos-install"}))
            self.targets[(phase, role)] = install.InstallTarget(manifest, stage, pin, 40)
            self.hosts.append(Host(phase, role, 100 + index, 200 + index))
        operator = self.path / install.lease_host_steps.OPERATOR_KEY
        operator.write_text("synthetic private key")
        operator.chmod(0o600)
        operator.with_suffix(".pub").write_text(key_line(33))
        self.runner = FixtureRunner(self)
        self.adapter = install.PairInstaller(self.config, self.targets, self.runner)
        expires = int(time.time()) + 18000
        baseline = {"servers": {}, "primary_ips": {}}
        self.plan = Plan(RUN, digest("creator"), self.adapter.production_inputs_sha256(), digest(baseline),
                         digest("adapter"), digest("builder"), digest("storage"), digest("reader"), expires)
        self.write("lease.json", {"schema": 1, "run": RUN, "expires": expires, "baseline": baseline})
        for phase in install.lease.PHASES:
            scoped = [host for host in self.hosts if host.phase == phase]
            self.write(f"{phase}-created.json", {"servers": [host.server_id for host in scoped],
                                                "primary_ips": [host.ip_id for host in scoped]})
            input_sha = self.write(f"{phase}-input.json", {"run": RUN, "phase": phase, "image": "debian-13",
                                                          "bootstrapProofs": {h.role: {"nonceSha256": digest(h.role)}
                                                                              for h in scoped}})
            (self.path / phase).mkdir()
            review_sha = self.write(f"{phase}/review.json", {"inputSha256": input_sha,
                                                             "roles": list(install.lease.ROLES),
                                                             "sourceSha256": self.plan.creator_sha256})
            self.write(f"{phase}-dispatched.json", {"run": RUN, "reviewSha256": review_sha})

    def write(self, relative, payload):
        path = self.path / relative
        install.lease.write_private(path, payload)
        return install.rescue.read_json(path)[1]

    def dispatch(self, host, *, cancelled=False, bump=0):
        self.current = host
        step = f"install-{host.phase}-{host.role}"
        call = Call(self.plan, self.path, step, BOUNDS[step], lambda: cancelled,
                    time.monotonic() + BOUNDS[step] + bump, time.monotonic)
        return self.adapter.install(call, host)

    def labels(self):
        return [label for label, _argv, _budget in self.runner.calls]


class PairInstallTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        stock = in_store()
        stock.start()
        self.addCleanup(stock.stop)
        self.f = PairFixture(Path(temp.name))

    def test_install_refresh_receives_its_cancellation_callback(self):
        tick = threading.Event()
        host = self.f.hosts[0]
        call = Call(self.f.plan, self.f.path, "install-original-app", 60, lambda: False,
                    time.monotonic() + 60, time.monotonic)

        def observed(current, target, creds, *, abort, foreground):
            self.assertIs(current, call)
            self.assertIs(target, host)
            self.assertFalse(abort())
            self.assertFalse(foreground)
            tick.set()

        with patch.object(install, "REFRESH_SECONDS", 0.02), patch.object(self.f.adapter, "_fresh_binding", observed):
            with self.f.adapter._refresh(call, host, []) as cancelled:
                self.assertTrue(tick.wait(2))
                self.assertFalse(cancelled())

    def test_four_roles_use_real_plan_and_independent_receipts(self):
        proofs = [self.f.dispatch(host) for host in self.f.hosts]
        self.assertEqual(len({proof.disk_sha256 for proof in proofs}), 4)
        self.assertEqual(len({proof.pin_sha256 for proof in proofs}), 4)
        self.assertTrue(all(proof.writers_held and proof.blank_disk_verified for proof in proofs))
        for host, proof in zip(self.f.hosts, proofs):
            prefix = f"{host.phase}-{host.role}"
            saved = install.private_json(self.f.path, f"{prefix}-production-install-proof.json")
            self.assertEqual(saved["installedBootId"], NEW_BOOT)
            self.assertEqual(saved["pinSha256"], proof.pin_sha256)
        boot_commands = [argv for label, argv, _ in self.f.runner.calls if label == "installed disk boot"]
        self.assertEqual(len(boot_commands), 4)
        for host, argv in zip(self.f.hosts, boot_commands):
            self.assertIn("--unit=" + install.boot_unit(RUN, host.phase, host.role), argv)
            self.assertIn("--property=RuntimeMaxSec=230", argv)
            self.assertIn("boot-installed", argv)

    def test_readback_uses_only_the_installed_pin_and_checks_role_units(self):
        host = self.f.hosts[-1]
        self.f.dispatch(host)
        argv, = [argv for label, argv, _ in self.f.runner.calls if label == "read installed disk and writer hold"]
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertIn("GlobalKnownHostsFile=/dev/null", argv)
        self.assertIn(f"UserKnownHostsFile={self.f.path}/replacement-relay-installed-known-hosts", argv)
        self.assertIn("operator@8.8.4.4", argv)
        parts = shlex.split(argv[-1])
        self.assertIn("headscale.service", parts)
        self.assertNotIn("postgresql.service", parts)
        self.assertEqual(parts[:6], ["sudo", "-n", "timeout", "--kill-after=5", "20", "bash"])
        subprocess.run(["bash", "-n", "-c", install.READBACK], check=True)

    def test_resume_cannot_repeat_a_destructive_install(self):
        self.f.dispatch(self.f.hosts[0])
        self.f.runner.calls.clear()
        with self.assertRaisesRegex(Refused, "already have been dispatched"):
            self.f.dispatch(self.f.hosts[0])
        self.assertEqual(self.f.labels(), [])

    def test_changed_install_inputs_stop_before_any_child(self):
        target = self.f.targets[("replacement", "relay")]
        self.f.adapter.targets[("replacement", "relay")] = replace(target, disk_gb=41)
        with self.assertRaisesRegex(Refused, "changed after approval"):
            self.f.dispatch(self.f.hosts[-1])
        self.assertEqual(self.f.labels(), [])

    def test_replacement_keeps_approval_after_original_key_copy_is_removed(self):
        host = self.f.hosts[0]
        self.f.dispatch(host)
        original = self.f.targets[(host.phase, host.role)]
        (original.host_stage / install.lease_install_plan.STAGED_KEY).unlink()
        self.assertEqual(self.f.adapter.production_inputs_sha256(), self.f.plan.production_inputs_sha256)
        self.f.dispatch(self.f.hosts[-1])

    def test_different_baseline_rejects_an_install_before_ssh(self):
        (self.f.path / "lease.json").unlink()
        self.f.write("lease.json", {"schema": 1, "run": RUN, "expires": self.f.plan.expires_at,
                                   "baseline": {"servers": {"old": {}}, "primary_ips": {}}})
        with self.assertRaisesRegex(Refused, "lease drifted"):
            self.f.dispatch(self.f.hosts[0])
        self.assertEqual(self.f.labels(), [])

    def test_reused_key_is_refused_even_at_a_different_address(self):
        original = self.f.targets[("original", "app")].host_public
        target = self.f.targets[("replacement", "app")].host_public
        target.write_bytes(original.read_bytes())
        with self.assertRaises(Refused):
            self.f.adapter.production_inputs_sha256()

    def test_bad_writer_hold_does_not_produce_success_receipt(self):
        self.f.runner.fail["read installed disk and writer hold"] = Outcome(1, b"synthetic private output", None, True)
        with self.assertRaisesRegex(Refused, "writer hold failed") as caught:
            self.f.dispatch(self.f.hosts[0])
        self.assertNotIn("private output", str(caught.exception))
        self.assertFalse((self.f.path / "original-app-production-install-proof.json").exists())

    def test_readback_refuses_the_ram_boot_id(self):
        self.f.runner.proof = b"terrace-installed-v1 00000001-0000-0000-0000-000000000000\n"
        with self.assertRaisesRegex(Refused, "reused the RAM boot"):
            self.f.dispatch(self.f.hosts[0])

    def test_bad_disk_receipt_stops_before_formatting(self):
        def wrong_disk():
            path = self.f.path / "original-app-disk.json"
            path.unlink(missing_ok=True)
            self.f.write(path.name, {"binding": {}, "disk": {"device": "/dev/sda"}, "rescueKey": public(42)})
            return Outcome(0, b"", None, True)

        self.f.runner.fail["inspect whole disk"] = wrong_disk
        with self.assertRaisesRegex(Refused, "whole-disk receipt"):
            self.f.dispatch(self.f.hosts[0])
        self.assertNotIn("install reviewed production system", self.f.labels())

    def test_ambiguous_boot_stops_exact_unit_and_does_not_poll(self):
        self.f.runner.fail["installed disk boot"] = Outcome(143, b"", "interrupted", True)
        with self.assertRaises(InterruptedError):
            self.f.dispatch(self.f.hosts[0])
        label, argv, _ = self.f.runner.calls[-1]
        self.assertEqual(label, "stop installed boot unit")
        self.assertEqual(argv[-2:], ["stop", install.boot_unit(RUN, "original", "app")])
        self.assertNotIn("wait for installed SSH", self.f.labels())

    def test_readback_shell_rejects_writer_work_and_wrong_root(self):
        sandbox = self.f.path / "readback"
        sandbox.mkdir()
        stubs = """
        boot=$1; shift
        cat() { printf '%s\n' "$boot"; }
        hostname() { echo relay; }
        readlink() {
            case "$2" in /dev/*) echo "$2" ;; *) echo fixture-system ;; esac
        }
        findmnt() {
            case "${@: -1}" in FSTYPE) echo ext4 ;; SOURCE) echo /dev/sda1 ;; esac
        }
        lsblk() { echo "${ROOT_DISK:-/dev/sda}"; }
        blockdev() { echo 40; }
        terrace-production() { echo 'not adopted: no writer starts at boot'; }
        ss() { echo 'LISTEN 0 1 0.0.0.0:22 0.0.0.0:*'; }
        systemctl() {
            if [[ $* == *--value* ]]; then echo no; return; fi
            if [[ $1 == list-jobs ]]; then return; fi
            state=inactive
            if [[ ${@: -1} == "${BUSY_UNIT:-}" ]]; then state=active; fi
            printf 'LoadState=loaded\nActiveState=%s\nMainPID=0\nControlPID=0\n' "$state"
        }
        """
        readback = install.READBACK.replace("/var/lib/", f"{sandbox}/")
        argv = ["bash", "-c", stubs + readback, "terrace", NEW_BOOT, "fixture-system", "relay", "/dev/sda",
                "40", "00000000-0000-0000-0000-000000000000", install.TARGET, install.BOOT_GATE,
                *install.ROLE_UNITS["relay"]]
        cases = ({}, {"BUSY_UNIT": "headscale.service"}, {"BUSY_UNIT": "terrace-backup.timer"},
                 {"ROOT_DISK": "/dev/sdb"})
        for case in cases:
            with self.subTest(case=case):
                result = subprocess.run(argv, env={"PATH": os.environ["PATH"], **case}, capture_output=True,
                                        timeout=5, check=False)
                self.assertEqual(result.returncode == 0, not case)
                self.assertEqual(result.stdout, b"" if case else self.f.runner.proof)
        (sandbox / "headscale").mkdir()
        (sandbox / "headscale" / "db.sqlite").touch()
        result = subprocess.run(argv, capture_output=True, timeout=5, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")

    def test_stock_ram_cancellation_reaps_its_separate_child(self):
        marker = self.f.path / "probe.pid"
        tools = Path(install.stock_kexec.__file__).parent
        probe = ("import os, pathlib, sys, time; "
                 "pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(8)")
        wrapper = ("import sys; sys.path[:0] = [sys.argv[1], sys.argv[2]]; "
                   "from stock_kexec import bounded_run; bounded_run([sys.executable, '-B', '-c', "
                   "sys.argv[3], sys.argv[4]], 8)")
        outcome = Runner().run([sys.executable, "-B", "-c", wrapper, str(tools), str(tools.parent / "cloud"),
                                probe, str(marker)], 5, label="synthetic RAM probe",
                               interrupted=marker.exists, grace=3)
        self.assertEqual(outcome.reason, "interrupted")
        self.assertTrue(outcome.gone)
        pid = int(marker.read_text())
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        # Clean up the exact fixture PID if the cancellation regression reappears.
        os.kill(pid, signal.SIGKILL)
        self.fail("the RAM probe subprocess survived its cancelled wrapper")

    def test_cancelled_and_out_of_budget_calls_start_no_children(self):
        with self.assertRaises(InterruptedError):
            self.f.dispatch(self.f.hosts[0], cancelled=True)
        with self.assertRaisesRegex(Refused, "no remaining time"):
            self.f.dispatch(self.f.hosts[0], bump=-3300)
        self.assertEqual(self.f.labels(), [])


if __name__ == "__main__":
    unittest.main()
