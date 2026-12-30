"""Offline proof of the production lease driver (rehearsal_lease_driver.py).

A fake tool layer stands in for every tool: it records each call with its exact argv and environment, writes the
receipts the real tool would write, and can fail, hang, deliver a real signal to this process, or hand a step to the
REAL Runner with a real child process (a sleeper past its bound, a child trapping SIGTERM, a grandchild holding the
pipe). Nothing here contacts a provider or a host. Run: python3 -B infra/cloud/test_rehearsal_lease_driver.py -v
"""

import contextlib
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_lease_driver as driver  # also puts infra/nixos on the import path
import rehearsal_provider_actions
import rehearsal_sftp
import rehearsal_timer
import lease_host_steps  # noqa: E402
import lease_install_plan  # noqa: E402
import rescue_install  # noqa: E402
import stock_kexec  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
RUN = "c0ffee" + "0" * 26
REV = "1234567890abcdef1234567890abcdef12345678"
STORE_HASH = "0123456789abcdfghijklmnpqrsvwxyz"[:32]
KEXEC = f"/nix/store/{STORE_HASH}-terrace-kexec-tarball"
SYSTEM = f"/nix/store/{'a' * 32}-nixos-system-app-26.05"
DISKO = f"/nix/store/{'b' * 32}-disko"
INSTALLER = f"/nix/store/{'c' * 32}-nixos-install"
VARIANTS = {"v0": SYSTEM, **{name: f"/nix/store/{letter * 32}-nixos-system-app-{name}"
                             for name, letter in zip(("v1", "release", "v2", "v3", "v4", "v5"), "dfghij")}}
ADDRESS = "203.0.113.7"
FIXED = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc).timestamp()
USER = "operator-test"
HOST_LIST = b"2.1  first-boot window\n3.1  throwaway SFTP endpoint and reverse forward\n6  final evidence\n"
PLANTED = {"token": "PLANTEDtokenVALUE0123456789abcdefXYZ", "bootstrap": "PLANTED-BOOTSTRAP-PRIVATE-KEY-material",
           "deploy": "PLANTED-DEPLOY-SECRET-material", "spare": "PLANTED-SPARE-SECRET-material",
           "escrow": "AGE-SECRET-KEY-1PLANTEDESCROWVALUE", "hostkey": "PLANTED-HOST-OPERATOR-PRIVATE"}
BASELINE = {kind: {} for kind in lease.INVENTORY}
BASELINE.update(servers={"1": {"name": "existing"}}, primary_ips={"2": {"name": "a"}, "3": {"name": "b"}},
                ssh_keys={"4": {"name": "k"}})
COUNTS = {kind: len(rows) for kind, rows in BASELINE.items()}
SYSTEMCTL = "/run/current-system/sw/bin/systemctl"
SYSTEMD_RUN = "/run/current-system/sw/bin/systemd-run"
FLAGS = ["-E", "-s", "-B"]
WRITERS = ("foundation-preview", "foundation-apply", "original-preview", "original-apply", "original-app-apply")
SECRETS = ("operator-ed25519", "deploy-key.sec", "spare-key.sec", "escrow.age", "host-operator-ed25519", "secrets",
           "host-stage", "original-app-bootstrap-nonce", "foundation/passphrase.json", "original/passphrase.json",
           "run-ca.pem")


class FakeTools:
    """The fake tool layer. Each call is recorded as (label, argv); environments are kept in `envs`."""

    def __init__(self, case):
        self.case = case
        self.calls = []
        self.envs = []
        self.cwds = []
        self.fail = {}          # label -> exit code
        self.signal_at = {}     # label -> signal(s) sent to this process while the tool "runs"
        self.after_fail = set()  # labels whose side effects happen before the non-zero exit
        self.hang = set()       # labels that block until abort_current (0 if never aborted)
        self.real = {}          # label -> argv run by the REAL Runner instead
        self.aborted = threading.Event()
        self.overrides = {}
        self.real_runner = driver.Runner()

    def run(self, argv, timeout, *, label, foreground=True, grace=30, cwd=None, env=None, interrupted=None):
        self.calls.append((label, list(argv)))
        self.envs.append(env)
        self.cwds.append(cwd)
        if label in self.real:
            outcome = self.real_runner.run(self.real[label], timeout, label=label, grace=grace, env=None,
                                           interrupted=interrupted)
            if outcome.code == 0 and outcome.reason is None:
                self.effect(label, argv)
            return outcome
        if label in self.signal_at:
            for sig in (self.signal_at[label] if isinstance(self.signal_at[label], tuple) else (self.signal_at[label],)):
                os.kill(os.getpid(), sig)
                time.sleep(0.1)
        if label in self.hang:
            aborted = self.aborted.wait(3)
            return (-15, b"terminated\n") if aborted else (0, b"ran to the end\n")
        if label in self.fail:
            if label in self.after_fail:
                self.effect(label, argv)
            return self.fail[label], b"refused\n"
        if label in self.overrides:
            return self.overrides[label](argv)
        return self.effect(label, argv)

    def abort_current(self):
        self.aborted.set()

    def settle(self, seconds):
        return True

    def effect(self, label, argv):
        c = self.case
        R = c.R
        if label == "plan-host-steps-list":
            return 0, HOST_LIST
        if label == "plan-kexec-eval":
            return 0, (KEXEC + "\n").encode()
        if label == "plan-store-roots":
            target = argv[-1]
            link = c.R / "lease" if target.endswith("install.json") else c.R / "variants"
            return 0, f"{link} -> {target}\n".encode()
        if label == "idle-units":
            return 0, b""
        if label in ("7.1-wait", "7.1-show", "7.5-show", "7.6-show", "resume-units"):
            return 0, b"inactive\n"
        if label == "resume-load":
            return 0, b"not-found\n"
        if label == "7.7-timer":
            return 0, b"active\n"
        if label == "0.6a":
            key = Path(argv[-1])
            key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n" + PLANTED["bootstrap"] + "\n")
            key.chmod(0o600)
            Path(str(key) + ".pub").write_text("ssh-ed25519 " + "A" * 68 + " terrace-lease-bootstrap\n")
        elif label == "0.8a":
            c.planted.append((R / "original-app-bootstrap-nonce").read_text().strip())
        elif label == "0.8b":
            lease.write_private(R / "preflight/lease.json", {"schema": 1, "run": argv[argv.index("--run") + 1],
                                                             "baseline": c.preflight_baseline})
        elif label == "1.1a":
            lease.write_private(R / "lease.json", {"schema": 1, "run": RUN, "credentialSha256": "0" * 64,
                                                   "expires": int(argv[argv.index("--expires") + 1]),
                                                   "baseline": c.lease_baseline})
        elif label == "1.1b":
            lease.write_private(R / "timer-armed.json", {"run": RUN})
        elif label in ("1.2a", "1.3c"):
            phase = "foundation" if label == "1.2a" else "original"
            targets = apply.phase_targets(phase, RUN, single_app=phase == "original")
            (R / phase).mkdir(mode=0o700, exist_ok=True)
            lease.write_private(R / phase / "review.json", {"creates": sorted(targets),
                                                            "roles": [] if phase == "foundation" else ["app"],
                                                            "sourceSha256": c.source_sha})
            lease.write_private(R / phase / "passphrase.json", {"value": PLANTED["token"][::-1]})
        elif label == "1.2b":
            lease.write_private(R / "foundation-created.json",
                                {"servers": [], "primary_ips": [], "firewalls": [11], "ssh_keys": [12]})
        elif label == "1.3d":
            lease.write_private(R / "original-dispatched.json", {"run": RUN})
            lease.write_private(R / "original-created.json",
                                {"servers": [21], "primary_ips": [22], "firewalls": [], "ssh_keys": []})
        elif label in ("1.4", "1.7c", "1.4-refresh"):
            lease.write_private(R / f"original-app-binding-{time.time_ns()}.json", {
                "run": RUN, "phase": "original", "role": "app", "serverId": 21, "ipv4": ADDRESS,
                "expires": int(FIXED) + 14400, "observedAt": int(time.time())})
        elif label == "1.6a":
            path = R / "original-app-install.json"
            lease.write_private(path, {"diskSha256": "e" * 64, "system": SYSTEM, "disko": DISKO, "installer": INSTALLER})
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            return 0, f"Reviewed install plan and installed host key recorded; approve with --install-approved-sha {digest}\n".encode()
        elif label == "1.6b":
            lease.write_private(R / "original-app-installed.json", {
                "binding": {"run": RUN, "phase": "original", "role": "app", "serverId": 21, "ipv4": ADDRESS,
                            "expires": int(FIXED) + 14400}, "system": SYSTEM, "mountedExt4Verified": True})
        elif label == "2.1-6":
            (R / "host-steps").mkdir(mode=0o700, exist_ok=True)
            (R / "sftp" / "sftp-listener.json").write_text("{}")
            if not c.sftp_left_running:
                (R / "sftp" / "sftp-stopped.json").write_text("{}")
        elif label == "7.3":
            lease.write_private(R / "closed.json", {"closedAt": 1})
            lease.write_private(R / f"final-absence-{time.time_ns()}.json", {
                "run": RUN, "phase": "final", "baselinePreserved": True, "absenceReads": c.absence_reads,
                "unresolvedDispatches": []})
        elif label == "7.4":
            audit = Path(argv[argv.index("--directory") + 1])
            lease.write_private(audit / "lease.json", {"schema": 1, "baseline": c.audit_baseline})
        return 0, b"ok\n"


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp(prefix="lease-driver-")))  # the plan refuses a linked path
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # The bare-name commands and the store-path rclone belong to the build machine; their refusals have tests.
        self.bare_names = mock.patch.object(driver, "missing_on_path", return_value=[])
        self.rclone_pattern = mock.patch.object(rehearsal_sftp, "RCLONE",
                                                re.compile(re.escape(str(self.tmp)) + r"/bin/rclone"))
        for patcher in (self.bare_names, self.rclone_pattern):
            patcher.start()
            self.addCleanup(patcher.stop)
        original_root = driver.running_as_root
        driver.running_as_root = lambda: False  # CI runs these tests as root; the refusal has its own test
        self.addCleanup(setattr, driver, "running_as_root", original_root)
        # The user's runtime directory (/run/user/<uid>) as on the build machine; it has its own tests.
        runtime = mock.patch.object(driver, "runtime_dir_status", return_value=FakeStat(uid=os.getuid(), mode=0o40700))
        runtime.start()
        self.addCleanup(runtime.stop)
        self.planted = list(PLANTED.values())
        self.audit_baseline = BASELINE
        self.preflight_baseline = BASELINE
        self.lease_baseline = BASELINE
        self.absence_reads = 3
        self.sftp_left_running = False
        self.leases = self.tmp / "leases"
        self.leases.mkdir(mode=0o700)
        self.R = self.leases / RUN
        self.R.mkdir(mode=0o700)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name in ("pulumi-bin", "node-bin"):
            (self.tmp / name).mkdir()
        self.unit_path = f"{self.tmp / 'pulumi-bin'}:{self.tmp / 'node-bin'}"
        self.sbin = self.tmp / "sbin"  # outside --child-path: only the tool digest can see a changed sudo
        self.sbin.mkdir()
        (self.sbin / "sudo").write_text("#!/bin/sh\nexit 0\n")
        (self.sbin / "sudo").chmod(0o755)
        for name in ("ssh-keygen", "nix", "nix-store", "rclone", "restic", "sops", "terrace-secrets",
                     "queue-idle"):
            (self.bin / name).write_text("#!/bin/sh\nexit 0\n")
            (self.bin / name).chmod(0o755)
        self.source = self.make_source()
        self.source_sha = apply.fingerprint_source(lambda path: (self.source / "infra/cloud" / path).read_bytes())
        self.make_prepare_layout()
        self.make_store()
        self.stage()
        self.manifest = driver.tree_manifest(self.source)
        self.tools = FakeTools(self)
        self.out, self.err = io.StringIO(), io.StringIO()

    def make_source(self):
        source = self.tmp / "source"
        for relative in ["infra/cloud/rehearsal_lease.py", *(f"infra/cloud/{name}" for name in apply.PARENT_FILES),
                         *(f"infra/cloud/rehearsal-create/{name}" for name in apply.PROJECT_FILES),
                         "infra/nixos/kexec-installer.nix"]:
            (source / relative).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, source / relative)
        (source / "infra/nixos/lease_host_steps.py").write_text("# stand-in for the host-steps driver\n")
        return source

    def private(self, path, text, mode=0o600):
        path.write_text(text)
        path.chmod(mode)

    def make_prepare_layout(self):
        R = self.R
        self.private(R / "provider-token", PLANTED["token"])
        self.private(R / "host-operator-ed25519", PLANTED["hostkey"])
        self.private(R / "host-operator-ed25519.pub", "ssh-ed25519 " + "B" * 68 + "\n", 0o644)
        self.private(R / "deploy-key.sec", PLANTED["deploy"])
        self.private(R / "deploy-key.pub", "deploy:pub\n", 0o644)
        self.private(R / "spare-key.sec", PLANTED["spare"])
        self.private(R / "spare-key.pub", "spare:pub\n", 0o644)
        self.private(R / "escrow.age", PLANTED["escrow"])
        self.private(R / "run-ca.pem", "-----BEGIN CERTIFICATE-----\n", 0o644)
        self.private(R / "sftp-client.pub", "ssh-ed25519 " + "C" * 68 + "\n", 0o644)
        self.private(R / "lease-inputs.json", json.dumps({"wombRevision": REV, "disk": "/dev/sda"}), 0o644)
        self.private(R / "lease-inputs.nix", "{ }\n", 0o644)
        (R / "secrets/hosts/app").mkdir(parents=True, mode=0o700)
        self.private(R / "secrets/hosts/app/ssh_host_ed25519_key.pub", "ssh-ed25519 " + "D" * 68 + "\n", 0o644)
        (R / "host-stage").mkdir(mode=0o700)
        self.private(R / "host-stage/ssh_host_ed25519_key", PLANTED["hostkey"] + "-stage")
        (R / "sftp").mkdir(mode=0o700)
        self.private(R / "sftp/sftp-host-key", PLANTED["hostkey"] + "-sftp")

    def make_store(self):
        self.store = self.tmp / "nix/store"
        (self.store / f"{STORE_HASH}-terrace-kexec-tarball").mkdir(parents=True)
        self.archive = self.store / f"{STORE_HASH}-terrace-kexec-tarball/nixos-kexec-installer-x86_64-linux.tar.gz"
        self.archive.write_bytes(b"kexec archive bytes")
        install = self.store / f"{'k' * 32}-lease-install.json"
        install.write_text(json.dumps({"schema": 1, "role": "app", "device": "/dev/sda", "system": SYSTEM,
                                       "disko": DISKO, "installer": INSTALLER}))
        variants = self.store / f"{'l' * 32}-lease-variants.json"
        variants.write_text(json.dumps(VARIANTS))
        (self.R / "lease").symlink_to(install)
        (self.R / "variants").symlink_to(variants)

    def stage(self):
        def bun(argv, timeout, *, label, cwd=None, **_):
            modules = Path(cwd) / "node_modules/@pulumi"
            for name in ("hcloud", "pulumi"):
                (modules / name).mkdir(parents=True)
            return 0, b""
        runner = type("R", (), {"run": staticmethod(bun)})()
        self.assertEqual(driver.stage_project(self.R, self.source, "/fake/bun", runner), apply.fingerprint_source(
            lambda path: (self.source / "infra/cloud" / path).read_bytes()))

    def config(self, **changes):
        b = str(self.bin)
        values = dict(run_directory=self.R, source=self.source, python=sys.executable, revision=REV,
                      manifest_sha256=self.manifest, ssh_keygen=b + "/ssh-keygen", nix=b + "/nix",
                      nix_store=b + "/nix-store", sudo=str(self.sbin / "sudo"), kexec_archive=self.archive,
                      kexec_sha256=hashlib.sha256(self.archive.read_bytes()).hexdigest(), ssh_cidr="198.51.100.9/32",
                      unit_path=self.unit_path, child_path=f"{b}:/usr/bin:/bin", rclone=b + "/rclone",
                      restic=b + "/restic", sops=b + "/sops", terrace_secrets=b + "/terrace-secrets",
                      expect_baseline=COUNTS, min_free_bytes=0, store_dir=str(self.store), user=USER)
        values.update(changes)
        return driver.Config(**values)

    def plan(self, cfg=None, start=FIXED):
        cfg = cfg or self.config()
        plan = driver.make_plan(cfg, self.tools, start)
        path = self.R / "lease-plan.json"
        if path.exists():
            path.unlink()
        lease.write_private(path, plan)
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def drive(self, cfg=None, now=FIXED):
        cfg = cfg or self.config()
        digest = self.plan(cfg)
        self.tools.calls.clear()
        d = driver.Driver(cfg, self.tools, out=self.out, err=self.err, now=lambda: now, sleep=lambda _: None)
        self.driver = d
        self.code = d.run(digest)
        return self.code

    def labels(self):
        return [label for label, _ in self.tools.calls]

    def py(self, *parts):
        return [sys.executable, *FLAGS, str(self.source.joinpath(*parts))]

    def unit(self, name, argv):
        return [str(self.sbin / "sudo"), "-n", SYSTEMD_RUN, "--quiet", "--collect", "--wait", "--pipe",
                f"--unit=terrace-cloud-{RUN}-{name}.service", "--uid=" + USER, "--service-type=exec",
                "--property=KillMode=control-group", "--property=RuntimeMaxSec=230", "--property=TimeoutStopSec=10s",
                "--property=UMask=0077", "--property=NoNewPrivileges=yes", "--setenv=PATH=" + self.unit_path, *argv]

    def assert_teardown_complete(self):
        self.assertEqual(self.labels()[-len(TEARDOWN_LABELS):], TEARDOWN_LABELS)


def wait_for(path, seconds=30):
    deadline = time.monotonic() + seconds
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)


def normalize(argv):
    text = json.dumps(argv)
    text = re.sub(r"audit-[0-9]+", "audit-<NS>", text)
    text = re.sub(r'"--run", "(?!' + RUN + r')[0-9a-f]{32}"', '"--run", "<FRESH>"', text)
    return json.loads(text)


PLAN_LABELS = ["plan-host-steps-list", "plan-kexec-eval", "plan-store-validity", "plan-store-roots",
               "plan-store-roots", "idle-units", "idle-units"]
RUN_LABELS = PLAN_LABELS + [
    "idle-units", "idle-units", "0.6a", "0.8a", "0.8b", "1.1a", "1.1b", "1.1c", "1.2a", "1.2b", "1.3b", "1.3c", "1.3d",
    "1.4", "1.5a", "1.5b", "1.5c", "1.5d", "1.6a", "1.6b", "1.7a", "1.7c", "2.0", "1.7b", "2.1-6"]
TEARDOWN_LABELS = [*["7.1-wait"] * 5, "7.1", *["7.1-show"] * 5, "7.3", "7.4", *["7.5-show"] * 5, "7.6",
                   *["7.6-show"] * 2, "idle-units", "idle-units"]
NOT_ARMED_LABELS = ["idle-units", "idle-units"]


class HappyPath(Harness):
    def test_exact_call_sequence_with_arguments(self):
        self.assertEqual(self.drive(), driver.EXIT_PASS, self.err.getvalue())
        R, T, S = str(self.R), str(self.R / "provider-token"), self.source
        b = str(self.bin)
        creds = ["--directory", R, "--credential-file", T]
        lease_tool, timer_tool = self.py("infra/cloud/rehearsal_lease.py"), self.py("infra/cloud/rehearsal_timer.py")
        apply_tool = self.py("infra/cloud/rehearsal_apply.py")
        kexec = self.py("infra/nixos/stock_kexec.py") + [R, "original", "app"]
        availability = lease_tool + ["availability", *creds, "--server-type", "cpx42", "--location", "nbg1"]
        binding = apply_tool + ["binding", "original", *creds, "--role", "app"]
        expires = str(int(FIXED) + 14400)
        idle = [[SYSTEMCTL, "list-units", "--plain", "--no-legend", "terrace-cloud-*", "terrace-lease-sftp-*"],
                [SYSTEMCTL, "--user", "list-units", "--plain", "--no-legend", "terrace-cloud-*", "terrace-lease-sftp-*"]]

        def show(label, unit):
            return (label, [SYSTEMCTL, "show", unit, "--property=ActiveState", "--value"])
        writers = [f"terrace-cloud-{RUN}-{u}.service" for u in WRITERS]
        expected = [
            ("plan-host-steps-list", self.py("infra/nixos/lease_host_steps.py") + ["list"]),
            ("plan-kexec-eval", [b + "/nix", "eval", "--raw", "--offline", "--impure", "--file",
                                 str(S / "infra/nixos/kexec-installer.nix"), "archive.outPath"]),
            ("plan-store-validity", [b + "/nix-store", "--check-validity", SYSTEM, DISKO, INSTALLER,
                                     *(VARIANTS[n] for n in ("v1", "release", "v2", "v3", "v4", "v5"))]),
            ("plan-store-roots", [b + "/nix-store", "--query", "--roots", os.path.realpath(self.R / "lease")]),
            ("plan-store-roots", [b + "/nix-store", "--query", "--roots", os.path.realpath(self.R / "variants")]),
            ("idle-units", idle[0]), ("idle-units", idle[1]),
            ("idle-units", idle[0]), ("idle-units", idle[1]),
            ("0.6a", [b + "/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "terrace-lease-bootstrap", "-f",
                      R + "/operator-ed25519"]),
            ("0.8a", availability),
            ("0.8b", lease_tool + ["prepare", "--directory", R + "/preflight", "--credential-file", T,
                                   "--run", "<FRESH>", "--expires", str(int(FIXED) + 1800)]),
            ("1.1a", lease_tool + ["prepare", *creds, "--run", RUN, "--expires", expires]),
            ("1.1b", timer_tool + ["arm", *creds]),
            ("1.1c", timer_tool + ["ready", *creds]),
            ("1.2a", self.unit("foundation-preview", apply_tool + [
                "preview", "foundation", *creds, "--source-sha", self.source_sha])),
            ("1.2b", self.unit("foundation-apply", apply_tool + [
                "create", "foundation", *creds, "--review-sha",
                hashlib.sha256((self.R / "foundation/review.json").read_bytes()).hexdigest(),
                "--source-sha", self.source_sha])),
            ("1.3b", availability),
            ("1.3c", self.unit("original-preview", apply_tool + [
                "preview", "original", *creds, "--source-sha", self.source_sha])),
            ("1.3d", self.unit("original-apply", apply_tool + [
                "create", "original", *creds, "--review-sha",
                hashlib.sha256((self.R / "original/review.json").read_bytes()).hexdigest(),
                "--source-sha", self.source_sha])),
            ("1.4", binding),
            ("1.5a", kexec + ["--pin-proof"]),
            ("1.5b", kexec + ["--dispatch", str(self.archive), hashlib.sha256(b"kexec archive bytes").hexdigest()]),
            ("1.5c", kexec + ["--verify-ram"]),
            ("1.5d", kexec + ["--inspect-target", "320"]),
            ("1.6a", self.py("infra/nixos/lease_install_plan.py") + [
                R, "original", "app", "--outputs", R + "/lease", "--host-stage", R + "/host-stage",
                "--host-public", R + "/secrets/hosts/app/ssh_host_ed25519_key.pub"]),
            ("1.6b", self.py("infra/nixos/rescue_install.py") + [
                R, "original", "app", "--install-approved-sha",
                hashlib.sha256((self.R / "original-app-install.json").read_bytes()).hexdigest()]),
            ("1.7a", self.unit("original-app-apply", self.py("infra/cloud/rehearsal_provider_actions.py") + [
                "boot-installed", "original", "app", *creds])),
            ("1.7c", binding),
            ("2.0", self.py("infra/nixos/lease_host_steps.py") + ["pin", R, "--address", ADDRESS]),
            ("1.7b", self.py("infra/cloud/rehearsal_lease_driver.py") + [
                "wait-ssh", ADDRESS, "--run-directory", R, "--ssh", "ssh", "--seconds", "300"]),
            ("2.1-6", self.py("infra/nixos/lease_host_steps.py") + [
                "run", R, "--address", ADDRESS, "--evidence", R + "/host-evidence", "--variants", R + "/variants",
                "--rclone", b + "/rclone", "--restic", b + "/restic", "--sops", b + "/sops",
                "--terrace-secrets", b + "/terrace-secrets", "--nix", b + "/nix"]),
            *(show("7.1-wait", unit) for unit in writers),
            ("7.1", [str(self.sbin / "sudo"), "-n", SYSTEMCTL, "stop", *writers]),
            *(show("7.1-show", unit) for unit in writers),
            ("7.3", lease_tool + ["cleanup", *creds]),
            ("7.4", lease_tool + ["prepare", "--directory", R + "/audit-<NS>", "--credential-file", T, "--run",
                                  "<FRESH>", "--expires", str(int(FIXED) + 900)]),
            *(show("7.5-show", unit) for unit in writers),
            ("7.6", timer_tool + ["disarm", *creds]),
            show("7.6-show", f"terrace-cloud-{RUN}.timer"), show("7.6-show", f"terrace-cloud-{RUN}.service"),
            ("idle-units", idle[0]), ("idle-units", idle[1]),
        ]
        self.assertEqual([(label, normalize(argv)) for label, argv in self.tools.calls], expected)

    def test_children_get_only_the_stated_environment(self):
        self.drive()
        expected = {"PATH": f"{self.bin}:/usr/bin:/bin", "HOME": None, "USER": USER, "LOGNAME": USER,
                    "LANG": "C.UTF-8", "TZ": "UTC", "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
        for env in self.tools.envs:
            self.assertEqual(set(env), set(expected))
            self.assertEqual({k: v for k, v in env.items() if k != "HOME"},
                             {k: v for k, v in expected.items() if k != "HOME"})

    def test_pass_closes_the_lease_and_deletes_material(self):
        self.assertEqual(self.drive(), driver.EXIT_PASS)
        closing = json.loads((self.R / "lease-closed.json").read_text())
        self.assertEqual((closing["exit"], closing["failedStep"], closing["state"]["timer"], closing["problems"]),
                         (0, None, "disarmed", []))
        for name in ("provider-token", *SECRETS, "sftp", "host-steps"):
            self.assertFalse(os.path.lexists(self.R / name), name)
        self.assertFalse((self.leases / (RUN + ".open")).exists())
        self.assertTrue((self.R / "driver/SHA256SUMS").exists())
        self.assertIn("2.1-6 passed exit 0", (self.R / "driver/steps.log").read_text())
        inputs = json.loads((self.R / "original-input.json").read_text())
        self.assertEqual({k: inputs[k] for k in ("roles", "appType", "location", "image", "sshKeyId", "firewallId")},
                         {"roles": ["app"], "appType": "cpx42", "location": "nbg1", "image": "debian-13",
                          "sshKeyId": 12, "firewallId": 11})
        foundation = json.loads((self.R / "foundation-input.json").read_text())
        self.assertEqual(foundation["sshCidrs"], ["198.51.100.9/32"])
        self.assertEqual(inputs["bootstrapOperatorPublicKey"], foundation["sshPublicKey"])

    def test_no_retry_anywhere(self):
        self.drive()
        self.assertEqual(self.labels(), RUN_LABELS + TEARDOWN_LABELS)
        for label in RUN_LABELS[len(PLAN_LABELS) + 2:] + ["7.1", "7.3", "7.4", "7.6"]:
            self.assertEqual(self.labels().count(label), 1, label)


class Secrets(Harness):
    def assert_no_planted(self):
        texts = [json.dumps(self.tools.calls), json.dumps(self.tools.envs), self.out.getvalue(), self.err.getvalue()]
        for path in self.R.rglob("*"):
            if path.is_file() and not path.is_symlink() and "secrets" not in path.parts and "sftp" not in path.parts \
                    and path.name not in ("provider-token", "operator-ed25519", "host-operator-ed25519",
                                          "deploy-key.sec", "spare-key.sec", "escrow.age",
                                          "original-app-bootstrap-nonce", "ssh_host_ed25519_key", "passphrase.json"):
                texts.append(path.read_text(errors="replace"))
        joined = "\n".join(texts)
        for value in self.planted:
            self.assertNotIn(value, joined)

    def test_no_secret_in_argv_env_logs_or_receipts_on_pass(self):
        self.drive()
        self.assert_no_planted()

    def test_no_secret_on_failure_or_escalation(self):
        self.tools.fail["1.6b"] = 1
        self.tools.fail["7.3"] = 1
        self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        self.assert_no_planted()


class Demonstration(Harness):
    """`--applications`: the full profile on the larger server (docs/production-demo.md)."""

    DEVICE = f"/nix/store/{'v' * 32}-terrace-lease-device"

    def setUp(self):
        super().setUp()
        self.prepared(device=self.DEVICE)
        (self.R / "device/documenso-functional").mkdir(parents=True, mode=0o700)
        self.private(self.R / "device/documenso-functional/credentials.json", PLANTED["hostkey"] + "-people")
        Path(os.path.realpath(self.R / "variants")).write_text(json.dumps({"v0": SYSTEM, "update": VARIANTS["v1"]}))

    def prepared(self, **more):
        self.private(self.R / "lease-inputs.json", json.dumps({"wombRevision": REV, "disk": "/dev/sda", **more}), 0o644)

    def config(self, **changes):
        return super().config(**({"applications": True, "location": "hel1"} | changes))

    def call(self, label):
        return next(argv for name, argv in self.tools.calls if name == label)

    def test_a_whole_run_rents_the_larger_server_and_leaves_nothing(self):
        self.assertEqual(self.drive(), driver.EXIT_PASS, self.err.getvalue())
        self.assertEqual(self.call("0.8a")[-4:], ["--server-type", "cx53", "--location", "hel1"])
        cohort = json.loads((self.R / "original-input.json").read_text())
        self.assertEqual((cohort["appType"], cohort["location"]), ("cx53", "hel1"))
        self.assertEqual(self.call("1.1a")[-1], str(int(FIXED) + 18000))
        self.assertEqual(self.call("1.6b")[-1], "--large-system")
        self.assert_teardown_complete()
        self.assertFalse((self.R / "device").exists())
        self.assertFalse((self.R / "provider-token").exists())

    def test_the_plan_names_the_server_its_cost_and_its_window(self):
        plan = driver.make_plan(self.config(), self.tools, FIXED)
        text = driver.render_plan(plan, "0" * 64)
        self.assertIn("Server: cx53 in hel1", text)
        self.assertIn("(now+18000 at arming)", text)
        self.assertEqual((plan["cost"]["serverType"], plan["window"]["worstCaseSeconds"]), ("cx53", 20400))
        self.assertIn(["list", "--applications"], [argv[-2:] for _, argv in self.tools.calls])
        self.assertIn(self.DEVICE, self.call("plan-store-validity"))
        bounds = {step["id"]: step["boundSeconds"] for step in plan["steps"]}
        self.assertEqual((bounds["1.6b"], bounds["2.1-6"]), (4500, 11700))
        # The step outlasts the longest copy it allows.
        self.assertGreater(bounds["1.6b"], rescue_install.LARGE_COPY_SECONDS + 500)
        # The host steps keep nearly all of their time when the install took all of its own.
        self.assertGreater(18000 - bounds["1.6b"] - driver.TEARDOWN_RESERVE - driver.MARGIN, bounds["2.1-6"])

    def test_another_server_type_reaches_every_step_and_the_digest(self):
        usual = driver.make_plan(self.config(), self.tools, FIXED)
        plan = driver.make_plan(self.config(server_type="cpx62"), self.tools, FIXED)
        self.assertEqual({k for k in plan["inputs"] if plan["inputs"][k] != usual["inputs"][k]}, {"serverType", "serverDiskGb"})
        self.assertEqual((plan["inputs"]["serverType"], plan["inputs"]["serverDiskGb"], plan["cost"]["serverType"]), ("cpx62", 640, "cpx62"))
        self.assertIn("Server: cpx62 in hel1", driver.render_plan(plan, "0" * 64))
        self.assertEqual(self.drive(self.config(server_type="cpx62")), driver.EXIT_PASS, self.err.getvalue())
        for step in ("0.8a", "1.3b"):
            self.assertEqual(self.call(step)[-4:], ["--server-type", "cpx62", "--location", "hel1"])
        self.assertEqual(self.call("1.5d")[-2:], ["--inspect-target", "640"])
        self.assertEqual(json.loads((self.R / "original-input.json").read_text())["appType"], "cpx62")

    def test_the_profile_lease_refuses_another_type(self):
        self.prepared()
        with self.assertRaisesRegex(driver.Refused, "demonstration only"):
            driver.make_plan(self.config(applications=False, server_type="cpx62"), self.tools, FIXED)

    def test_every_allowed_type_meets_the_profile_and_stays_cheap(self):
        budget = (Path(driver.__file__).parent / "budget.ts").read_text()
        for name, server in driver.DEMONSTRATION_TYPES.items():
            self.assertGreaterEqual(server.memory_gb, 18)
            self.assertGreaterEqual(server.disk_gb, 40)
            self.assertIn(f"  {name}: {round(server.list_monthly_usd * 100)},", budget)
            self.assertLess(driver.applications_shape(name).cost["expectedUsd"], 2)
        self.assertEqual(driver.Config.server_type, "cx53")

    def test_the_prepared_material_must_be_for_this_kind_of_lease(self):
        for changes, inputs in (({"applications": False}, {"device": self.DEVICE}), ({}, {})):
            self.prepared(**inputs)
            with self.assertRaisesRegex(driver.Refused, "the other kind of lease"):
                driver.make_plan(self.config(**changes), self.tools, FIXED)
        self.prepared(device=self.DEVICE)
        shutil.rmtree(self.R / "device")
        with self.assertRaisesRegex(driver.Refused, "device/ missing"):
            driver.make_plan(self.config(), self.tools, FIXED)

    def test_the_update_variants_are_refused(self):
        Path(os.path.realpath(self.R / "variants")).write_text(json.dumps(VARIANTS))
        with self.assertRaisesRegex(driver.Refused, "G6: variants"):
            driver.make_plan(self.config(), self.tools, FIXED)


class FailureAtEveryStep(Harness):
    def run_failing(self, step):
        if not step.internal:
            self.tools.fail[step.id] = 3 if step.host else 1
            return self.drive()
        original = getattr(driver.Driver, step.internal)
        setattr(driver.Driver, step.internal, lambda self: (_ for _ in ()).throw(driver.Failed("injected")))
        try:
            return self.drive()
        finally:
            setattr(driver.Driver, step.internal, original)

    def test_each_step_failure_stops_and_tears_down(self):
        steps = driver.run_steps(self.config())
        ids = [s.id for s in steps]
        for index, step in enumerate(steps):
            with self.subTest(step=step.id):
                self.setUp()
                code = self.run_failing(step)
                labels = self.labels()[len(PLAN_LABELS):]
                self.assertFalse(set(ids[index + 1:]) & set(labels), labels)
                if index > ids.index("1.1a"):
                    self.assert_teardown_complete()
                    self.assertEqual(code, driver.EXIT_ESCALATE if step.host else driver.EXIT_STEP_FAILED)
                else:
                    self.assertNotIn("7.3", labels)
                    self.assertEqual(labels[-2:], NOT_ARMED_LABELS)
                    self.assertEqual(code, driver.EXIT_STEP_FAILED)
                    for name in ("provider-token", *SECRETS):
                        self.assertFalse(os.path.lexists(self.R / name), name)  # (iii) deleted before "clean"
                for label in set(labels) - {"idle-units", "7.1-wait", "7.1-show", "7.5-show", "7.6-show"}:
                    self.assertEqual(labels.count(label), 1, label)

    def test_each_after_guard_failure_stops_and_tears_down(self):
        for step in [s for s in driver.run_steps(self.config()) if s.after]:
            with self.subTest(step=step.id):
                self.setUp()
                original = getattr(driver.Driver, step.after)
                setattr(driver.Driver, step.after, lambda self, output: (_ for _ in ()).throw(driver.Failed("guard")))
                try:
                    code = self.drive()
                finally:
                    setattr(driver.Driver, step.after, original)
                self.assertEqual(self.labels()[-1], "idle-units")
                if step.id == "0.8b":
                    self.assertNotIn("1.1a", self.labels())
                    self.assertNotIn("7.3", self.labels())
                else:
                    self.assertIn("7.3", self.labels())
                self.assertEqual(code, driver.EXIT_STEP_FAILED)

    def test_preflight_drift_from_the_stated_baseline_stops_before_arming(self):
        self.preflight_baseline = dict(BASELINE, servers={})
        self.assertEqual(self.drive(), driver.EXIT_STEP_FAILED)
        self.assertNotIn("1.1a", self.labels())
        self.assertIn("drift", json.loads((self.R / "driver/receipts/0.8b.json").read_text())["error"])

    def test_lease_baseline_must_equal_the_preflight(self):
        # Two reads that disagree are for a person: the final audit compares them, so the timer stays armed.
        self.lease_baseline = dict(BASELINE, ssh_keys={})
        self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        self.assertNotIn("1.1b", self.labels())
        self.assertIn("7.3", self.labels())
        self.assertNotIn("7.6", self.labels())

    def test_prepare_that_wrote_its_manifest_then_failed_is_torn_down(self):
        self.tools.fail["1.1a"] = 1
        self.tools.after_fail.add("1.1a")
        self.assertEqual(self.drive(), driver.EXIT_STEP_FAILED)
        self.assert_teardown_complete()
        self.assertNotIn("1.1b", self.labels())

    def test_host_steps_exit_codes_keep_their_meaning(self):
        for exit_code, expected in ((1, driver.EXIT_STEP_FAILED), (2, driver.EXIT_STEP_FAILED),
                                    (3, driver.EXIT_ESCALATE), (4, driver.EXIT_STEP_FAILED),
                                    (124, driver.EXIT_ESCALATE), (-9, driver.EXIT_ESCALATE)):
            with self.subTest(exit=exit_code):
                self.setUp()
                self.tools.fail["2.1-6"] = exit_code
                self.assertEqual(self.drive(), expected)
                receipt = json.loads((self.R / "driver/receipts/2.1-6.json").read_text())
                self.assertEqual(receipt["hostExitMeaning"],
                                 driver.HOST_EXIT_MEANING.get(exit_code, "no status or killed: unverified"))
                self.assertIn("7.6", self.labels())  # the provider side is still verified and disarmed

    def test_host_steps_unverified_keeps_local_state_and_deletes_secrets(self):
        self.tools.fail["2.1-6"] = 3
        self.tools.after_fail.add("2.1-6")
        self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        for name in ("provider-token", *SECRETS):
            self.assertFalse(os.path.lexists(self.R / name), name)
        self.assertTrue((self.R / "sftp").is_dir())
        self.assertTrue((self.R / "host-steps").is_dir())
        self.assertIn("timer terrace-cloud-", self.err.getvalue())
        self.assertIn("disarmed", self.err.getvalue())
        self.assertIn("rehearsal_sftp.py status", self.err.getvalue())

    def test_a_failed_sftp_stop_escalates_and_keeps_the_endpoint_directory(self):
        self.sftp_left_running = True
        self.tools.fail["7.2"] = 1
        self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        self.assertIn("7.2", self.labels())
        self.assertTrue((self.R / "sftp").is_dir())
        self.assertFalse((self.R / "provider-token").exists())
        self.assertIn("SFTP endpoint is not verified stopped", self.err.getvalue())

    def test_a_crashing_child_is_a_failure(self):
        self.tools.fail["1.5b"] = -9
        self.assertEqual(self.drive(), driver.EXIT_STEP_FAILED)
        self.assertNotIn("1.5c", self.labels())
        self.assertIn("7.3", self.labels())

    def test_driver_crash_still_tears_down(self):
        original = driver.Driver.after_binding
        driver.Driver.after_binding = lambda self, output: 1 / 0
        try:
            self.assertEqual(self.drive(), driver.EXIT_STEP_FAILED)
        finally:
            driver.Driver.after_binding = original
        self.assert_teardown_complete()

    def test_deadline_guard_stops_before_a_step_that_cannot_finish(self):
        cfg = self.config()
        digest = self.plan(cfg)
        self.tools.calls.clear()
        clock = {"now": FIXED}
        d = driver.Driver(cfg, self.tools, out=self.out, err=self.err, now=lambda: clock["now"], sleep=lambda _: None)
        original = self.tools.effect

        def late(label, argv):
            result = original(label, argv)
            if label == "1.5d":
                clock["now"] = FIXED + 14400 - 1500 - 2000  # 2000 s left before the reserve; install needs 2700
            return result
        self.tools.effect = late
        self.assertEqual(d.run(digest), driver.EXIT_STEP_FAILED)
        self.assertIn("1.6a", self.labels())
        self.assertNotIn("1.6b", self.labels())
        self.assertIn("deadline", json.loads((self.R / "driver/receipts/1.6b.json").read_text())["error"])


class Memory(Harness):
    """The driver's own steps fail early when others leave this user too little memory (user_memory)."""

    def short_after(self, label, message="this user's memory on the builder is short; the largest is PID 9 (hog). Nothing was stopped."):
        cfg = self.config()
        digest = self.plan(cfg)
        self.tools.calls.clear()
        d = driver.Driver(cfg, self.tools, out=self.out, err=self.err, now=lambda: FIXED, sleep=lambda _: None)
        d.memory = driver.user_memory.Watch(1, [], interval=0, sleep=lambda _: None,
                                            probe=lambda *_: message if label in self.labels() else None)
        self.assertEqual(d.run(digest), driver.EXIT_STEP_FAILED)

    def error(self, step):
        return json.loads((self.R / f"driver/receipts/{step}.json").read_text())["error"]

    def test_a_shortage_before_a_step_stops_it_and_tears_down_once(self):
        self.short_after("1.5d")
        self.assertNotIn("1.6a", self.labels())
        self.assertIn("PID 9 (hog)", self.error("1.6a"))
        self.assert_teardown_complete()

    def test_a_shortage_during_a_step_stops_its_child(self):
        self.tools.real["1.6b"] = [sys.executable, "-c", "import time; time.sleep(60)"]
        started = time.monotonic()
        self.short_after("1.6b")
        self.assertLess(time.monotonic() - started, 30)
        self.assertIn("PID 9 (hog). The step was stopped; no other process was.", self.error("1.6b"))
        self.assert_teardown_complete()

    def test_a_bounded_writer_unit_is_not_cut_short(self):
        # Its writers run outside this user's limit: a shortage there neither stops the step nor refuses it.
        unit = next(step for step in driver.run_steps(self.config()) if step.unit)
        self.tools.real[unit.id] = [sys.executable, "-c", "import time; time.sleep(1)"]
        inside, seen = [], []
        original = self.tools.run

        def run(argv, timeout, **options):
            if options["label"] != unit.id:
                return original(argv, timeout, **options)
            inside.append(True)
            poll = options["interrupted"]

            def watched():
                seen.append(poll())
                return seen[-1]
            result = original(argv, timeout, **{**options, "interrupted": watched})
            inside.clear()
            return result
        self.tools.run = run
        cfg = self.config()
        digest = self.plan(cfg)
        d = driver.Driver(cfg, self.tools, out=self.out, err=self.err, now=lambda: FIXED, sleep=lambda _: None)
        d.memory = driver.user_memory.Watch(1, [], interval=0, sleep=lambda _: None,
                                            probe=lambda *_: "short. Nothing was stopped." if inside else None)
        self.assertEqual(d.run(digest), 0, self.err.getvalue())
        self.assertGreater(len(seen), 1)
        self.assertNotIn(True, seen)


class Interrupts(Harness):
    def interrupt(self, label, sig=signal.SIGTERM):
        self.tools.signal_at[label] = sig
        return self.drive()

    def test_signal_handler_never_raises(self):
        d = driver.Driver(self.config(), self.tools, out=self.out, err=self.err)
        for _ in range(3):
            self.assertIsNone(d.on_signal(signal.SIGTERM, None))
        self.assertTrue(d.interrupted)
        self.assertEqual(d.signals, [signal.SIGTERM] * 3)
        self.assertEqual((self.out.getvalue(), self.err.getvalue()), ("", ""))  # the handler writes nothing

    def test_interrupt_before_anything_is_armed(self):
        self.assertEqual(self.interrupt("0.8a", signal.SIGINT), driver.EXIT_INTERRUPTED)
        self.assertNotIn("7.3", self.labels())
        self.assertNotIn("0.8b", self.labels())
        self.assertFalse((self.leases / (RUN + ".open")).exists())
        self.assertTrue((self.R / "lease-closed.json").exists())
        self.assertFalse((self.R / "provider-token").exists())

    def test_interrupt_at_every_armed_phase_tears_down(self):
        for label, sig in (("1.1b", signal.SIGHUP), ("1.1c", signal.SIGTERM), ("1.2b", signal.SIGINT),
                           ("1.3d", signal.SIGTERM), ("1.5c", signal.SIGHUP), ("1.6b", signal.SIGINT),
                           ("1.7a", signal.SIGTERM), ("2.1-6", signal.SIGTERM)):
            with self.subTest(label=label):
                self.setUp()
                self.assertEqual(self.interrupt(label, sig), driver.EXIT_INTERRUPTED)
                labels = self.labels()
                self.assertEqual(labels[labels.index(label) + 1], "7.1-wait")
                self.assert_teardown_complete()
                self.assertTrue((self.R / "lease-closed.json").exists())

    def test_signal_during_teardown_is_ignored(self):
        self.tools.fail["1.5a"] = 1
        self.tools.signal_at["7.3"] = signal.SIGTERM
        self.assertEqual(self.drive(), driver.EXIT_STEP_FAILED)
        self.assert_teardown_complete()
        self.assertEqual(self.driver.signals, [signal.SIGTERM])
        self.assertIn("signals received", self.err.getvalue())

    def test_writer_unit_finishes_before_it_is_stopped(self):
        states = iter([b"active\n"] * 7 + [b"inactive\n"] * 100)
        self.tools.overrides["7.1-wait"] = lambda argv: (0, next(states))
        self.tools.signal_at["1.3d"] = signal.SIGTERM
        self.assertEqual(self.drive(), driver.EXIT_INTERRUPTED)
        labels = self.labels()
        self.assertGreater(labels[:labels.index("7.1")].count("7.1-wait"), 5)

    def test_a_writer_unit_that_never_ends_is_stopped_after_its_bound(self):
        self.tools.overrides["7.1-wait"] = lambda argv: (0, b"active\n")
        clock = {"now": FIXED}

        def tick():
            clock["now"] += 1
            return clock["now"]
        cfg = self.config()
        digest = self.plan(cfg)
        self.tools.calls.clear()
        self.tools.fail["1.5a"] = 1
        d = driver.Driver(cfg, self.tools, out=self.out, err=self.err, now=tick, sleep=lambda _: None)
        self.assertEqual(d.run(digest), driver.EXIT_STEP_FAILED)
        self.assertIn("7.1", self.labels())
        self.assertIn("7.3", self.labels())


class RealChildren(Harness):
    """Steps handed to the REAL Runner, with bounds scaled down (the plan keeps the real ones)."""

    def scaled(self):
        return self.config(bound_scale=0.005)

    def test_a_step_child_past_its_bound_is_stopped(self):
        self.tools.real["1.5c"] = ["/bin/sh", "-c", "sleep 30"]
        started = time.monotonic()
        self.assertEqual(self.drive(self.scaled()), driver.EXIT_STEP_FAILED)
        self.assertLess(time.monotonic() - started, 20)
        receipt = json.loads((self.R / "driver/receipts/1.5c.json").read_text())
        self.assertEqual((receipt["stoppedBy"], receipt["childGone"]), ("bound", True))
        self.assert_teardown_complete()

    def test_cleanup_past_its_bound_escalates(self):
        self.tools.real["7.3"] = ["/bin/sh", "-c", "sleep 40"]
        self.tools.fail["1.5a"] = 1
        started = time.monotonic()
        self.assertEqual(self.drive(self.scaled()), driver.EXIT_ESCALATE)
        self.assertLess(time.monotonic() - started, 20)
        self.assertNotIn("7.6", self.labels())

    def test_host_steps_trapping_sigterm_report_through_two_signals(self):
        # The host steps get SIGTERM, take a moment for their clean-up and report 3; a second signal changes nothing.
        ready = self.tmp / "ready"
        self.tools.real["2.1-6"] = ["/bin/sh", "-c", f"trap 'sleep 1.5; exit 3' TERM; touch {ready}; sleep 60 & wait"]

        def signals():
            wait_for(ready)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.5)  # the child is now in its 1.5 s clean-up
            os.kill(os.getpid(), signal.SIGINT)
        timer = threading.Thread(target=signals)
        original = self.tools.run

        def run(argv, timeout, **kwargs):
            if kwargs["label"] == "2.1-6":
                timer.start()
            return original(argv, timeout, **kwargs)
        self.tools.run = run
        cfg = self.config(bound_scale=1.0)
        self.assertEqual(self.drive(cfg), driver.EXIT_ESCALATE)
        self.assertEqual(self.driver.host_exit, 3)
        self.assertEqual(self.driver.signals, [signal.SIGTERM, signal.SIGINT])
        self.assert_teardown_complete()

    def test_host_steps_that_ignore_sigterm_are_killed_and_escalate(self):
        self.tools.real["2.1-6"] = ["/bin/sh", "-c", "trap '' TERM; while :; do sleep 0.1; done"]
        self.tools.signal_at["1.7c"] = signal.SIGTERM  # interrupted already: the host step never starts
        self.assertEqual(self.drive(self.scaled()), driver.EXIT_INTERRUPTED)
        self.setUp()
        ready = self.tmp / "ready"
        self.tools.real["2.1-6"] = ["/bin/sh", "-c", f"trap '' TERM; touch {ready}; while :; do sleep 0.1; done"]
        timer = threading.Thread(target=lambda: (wait_for(ready), os.kill(os.getpid(), signal.SIGTERM)))
        original = self.tools.run

        def run(argv, timeout, **kwargs):
            if kwargs["label"] == "2.1-6":
                timer.start()
            return original(argv, timeout, **kwargs)
        self.tools.run = run
        self.assertEqual(self.drive(self.config(bound_scale=0.005)), driver.EXIT_ESCALATE)
        self.assertEqual(self.driver.host_exit, -signal.SIGKILL)


class TeardownFailure(Harness):
    def assert_left_armed(self):
        self.assertEqual(self.code, driver.EXIT_ESCALATE)
        self.assertNotIn("7.6", self.labels())  # never disarmed
        self.assertTrue((self.R / "provider-token").exists())  # kept for recovery
        self.assertTrue((self.R / "rehearsal_lease.py").exists() or "0.6b" not in self.labels())
        for name in SECRETS:
            self.assertFalse(os.path.lexists(self.R / name), name)  # not needed by recovery
        self.assertTrue((self.leases / (RUN + ".open")).exists())
        self.assertFalse((self.R / "lease-closed.json").exists())
        self.assertIn("ARMED (read active now)", self.err.getvalue())
        self.assertIn("resume-teardown", self.err.getvalue())
        self.assertIn("Kept on purpose", self.err.getvalue())

    def test_cleanup_failure_leaves_the_timer_armed(self):
        self.tools.fail["1.4"] = 1
        self.tools.fail["7.3"] = 1
        self.drive()
        self.assert_left_armed()
        self.assertNotIn("7.4", self.labels())

    def test_unresolved_dispatch_after_a_failed_create_escalates(self):
        self.tools.fail["1.3d"] = 1
        self.tools.fail["7.3"] = 1  # the real cleanup exits 1 while a dispatch is unresolved
        self.drive()
        self.assert_left_armed()
        self.assertIn("unresolved dispatch", self.err.getvalue())

    def test_inventory_mismatch_leaves_the_timer_armed(self):
        self.audit_baseline = dict(BASELINE, servers={})
        self.drive()
        self.assert_left_armed()
        self.assertIn("7.4", self.labels())
        self.assertNotIn("7.5-show", self.labels())  # stops at the inventory, before the audit
        self.assertIn("independent inventory does not equal the baseline", self.err.getvalue())

    def test_final_audit_failure_leaves_the_timer_armed(self):
        self.absence_reads = 2
        self.drive()
        self.assert_left_armed()
        self.assertFalse(json.loads(next((self.R / "driver").glob("final-audit.json")).read_text())["absence"])

    def test_final_audit_reads_the_writer_units(self):
        self.tools.overrides["7.5-show"] = lambda argv: (0, b"active\n")
        self.drive()
        self.assert_left_armed()

    def test_disarm_failure_escalates_with_the_timer_state_unknown(self):
        self.tools.fail["7.6"] = 1
        self.drive()
        self.assertEqual(self.code, driver.EXIT_ESCALATE)
        self.assertTrue((self.R / "provider-token").exists())
        self.assertIn("NOT verified: disarm failed", self.err.getvalue())

    def test_timer_not_read_inactive_after_disarm_escalates(self):
        self.tools.overrides["7.6-show"] = lambda argv: (1, b"")
        self.drive()
        self.assertEqual(self.code, driver.EXIT_ESCALATE)
        self.assertIn("could not be read inactive", self.err.getvalue())

    def test_unit_read_failure_or_empty_output_is_unknown(self):
        for answer in ((1, b"inactive\n"), (0, b""), (0, b"activating\n")):
            with self.subTest(answer=answer):
                self.setUp()
                self.tools.overrides["7.1-show"] = lambda argv, answer=answer: answer
                self.drive()
                self.assertEqual(self.code, driver.EXIT_ESCALATE)
                self.assertNotIn("7.3", self.labels())

    def test_receipt_write_failure_does_not_skip_cleanup(self):
        original = lease.write_private

        def failing(path, value):
            if "receipts" in str(path):
                raise OSError(28, "No space left on device")
            return original(path, value)
        lease.write_private = failing
        try:
            self.tools.fail["1.5a"] = 1
            self.assertEqual(self.drive(), driver.EXIT_STEP_FAILED)
        finally:
            lease.write_private = original
        self.assert_teardown_complete()

    def test_closing_write_failure_still_escalates_with_recovery_text(self):
        original = lease.write_private

        def failing(path, value):
            if Path(path).name.startswith(("closing", "lease-closed")):
                raise OSError(28, "No space left on device")
            return original(path, value)
        lease.write_private = failing
        try:
            self.tools.fail["1.4"] = 1
            self.tools.fail["7.3"] = 1
            self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        finally:
            lease.write_private = original
        self.assertIn("ESCALATE", self.err.getvalue())

    def test_abort_or_refresher_errors_do_not_skip_teardown(self):
        for name in ("abort_current", "stop_refresher"):
            with self.subTest(name=name):
                self.setUp()
                self.tools.fail["1.5a"] = 1
                target = self.tools if name == "abort_current" else driver.Driver
                original = getattr(target, name)

                def broken(*args, original=original, name=name):
                    if name == "abort_current" or args[0].teardown_running:
                        raise PermissionError(1, "Operation not permitted")
                    return original(*args)
                setattr(target, name, broken)
                try:
                    self.drive()
                finally:
                    setattr(target, name, original)
                self.assertIn("7.3", self.labels())
                self.assertIn("7.6", self.labels())

    def test_deletion_continues_after_a_failure(self):
        original = driver.remove_inside

        def flaky(run, relative):
            if relative == "deploy-key.sec":
                raise driver.Failed("read-only")
            return original(run, relative)
        driver.remove_inside = flaky
        try:
            self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        finally:
            driver.remove_inside = original
        self.assertTrue((self.R / "deploy-key.sec").exists())
        for name in ("provider-token", "spare-key.sec", "escrow.age", "secrets"):
            self.assertFalse(os.path.lexists(self.R / name), name)
        self.assertIn("deploy-key.sec", self.err.getvalue())

    def test_main_net_falls_back_to_the_fixed_text(self):
        args = ["run", "--run-directory", str(self.R), "--revision", REV, "--source-manifest-sha256", "0" * 64,
                "--kexec-archive", "/x", "--kexec-archive-sha256", "0" * 64, "--ssh-cidr", "198.51.100.9/32",
                "--unit-path", "/x", "--expect-baseline", "servers=1", "--ssh-keygen", "/x", "--nix", "/x",
                "--nix-store", "/x", "--rclone", "/x", "--restic", "/x", "--sops", "/x", "--terrace-secrets", "/x",
                "--approved-plan-sha", "0" * 64]
        originals = driver.Driver.run, driver.recovery_text
        driver.Driver.run = lambda self, sha: (_ for _ in ()).throw(RuntimeError("boom"))
        driver.recovery_text = lambda cfg, summary: (_ for _ in ()).throw(KeyError("x"))
        try:
            lease.write_private(self.R / "lease.json", {"schema": 1})
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(driver.main(args, runner=self.tools), driver.EXIT_ESCALATE)
            self.assertIn("full recovery text could not be built", err.getvalue())
        finally:
            driver.Driver.run, driver.recovery_text = originals

    def test_main_maps_an_error_after_the_start_to_escalate(self):
        args = ["run", "--run-directory", str(self.R), "--revision", REV, "--source-manifest-sha256", "0" * 64,
                "--kexec-archive", "/x", "--kexec-archive-sha256", "0" * 64, "--ssh-cidr", "198.51.100.9/32",
                "--unit-path", "/x", "--expect-baseline", "servers=1", "--ssh-keygen", "/x", "--nix", "/x",
                "--nix-store", "/x", "--rclone", "/x", "--restic", "/x", "--sops", "/x", "--terrace-secrets", "/x",
                "--approved-plan-sha", "0" * 64]
        original = driver.Driver.run
        driver.Driver.run = lambda self, sha: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(driver.main(args, runner=self.tools), driver.EXIT_INPUTS)
            lease.write_private(self.R / "lease.json", {"schema": 1})
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(driver.main(args, runner=self.tools), driver.EXIT_ESCALATE)
            self.assertIn("ESCALATE", err.getvalue())
        finally:
            driver.Driver.run = original

    def test_resume_teardown_after_escalation(self):
        self.tools.fail["1.4"] = 1
        self.tools.fail["7.3"] = 1
        self.drive()
        del self.tools.fail["7.3"]
        self.tools.calls.clear()
        cfg = self.config()
        code = driver.resume_teardown(cfg, self.tools, out=self.out, err=self.err, sleep=lambda _: None)
        self.assertEqual(code, driver.EXIT_PASS, self.err.getvalue())
        self.assertEqual(self.labels(), TEARDOWN_LABELS)
        self.assertFalse((self.R / "provider-token").exists())
        self.assertTrue((self.R / "lease-closed.json").exists())
        self.assertFalse((self.leases / (RUN + ".open")).exists())

    def receipt_of_an_escalated_run(self):
        """What platform/production-demo-server writes after a run whose teardown was not verified."""
        receipt = {"schema": 1, "kind": "production-demonstration", "passed": False, "exit": 3,
                   "teardown": {"closed": False, "inventoryEqual": False, "absent": False},
                   "steps": [{"step": "6", "status": "passed"}]}
        lease.write_private(self.R / "receipt.json", receipt)
        return receipt

    def resume(self, **options):
        return driver.resume_teardown(self.config(), self.tools, out=self.out, err=self.err, sleep=lambda _: None,
                                      **options)

    def test_resume_restates_the_receipt_and_keeps_the_earlier_result(self):
        self.tools.fail["7.3"] = 1
        self.assertEqual(self.drive(), driver.EXIT_ESCALATE, self.err.getvalue())
        earlier = self.receipt_of_an_escalated_run()
        self.assertEqual(self.resume(), driver.EXIT_ESCALATE)  # still failing: the receipt is not touched
        self.assertEqual(json.loads((self.R / "receipt.json").read_text()), earlier)
        del self.tools.fail["7.3"]
        self.assertEqual(self.resume(), driver.EXIT_PASS, self.err.getvalue())
        receipt = json.loads((self.R / "receipt.json").read_text())
        self.assertEqual((receipt["passed"], receipt["exit"], receipt["teardown"]),
                         (True, 0, {"closed": True, "inventoryEqual": True, "absent": True}))
        self.assertEqual(receipt["teardownHistory"], [{key: earlier[key] for key in ("passed", "exit", "teardown")}])
        self.assertEqual((receipt["steps"], receipt["resumedTeardown"]["verifiedBy"]), (earlier["steps"], "teardown"))
        self.assertTrue((self.R / receipt["resumedTeardown"]["evidence"] / "final-audit.json").exists())
        self.assertEqual((self.R / "receipt.json").stat().st_mode & 0o777, 0o600)

    def test_a_resumed_teardown_does_not_turn_a_failed_run_into_a_pass(self):
        self.tools.fail["1.4"] = 1
        self.tools.fail["7.3"] = 1
        self.drive()
        self.receipt_of_an_escalated_run()
        del self.tools.fail["7.3"]
        self.assertEqual(self.resume(), driver.EXIT_PASS, self.err.getvalue())
        receipt = json.loads((self.R / "receipt.json").read_text())
        self.assertEqual((receipt["passed"], receipt["exit"], receipt["teardown"]["absent"]), (False, 1, True))

    def test_the_restated_verdict_follows_the_runs_own_closing(self):
        passed = {"failedStep": None, "interrupted": False, "hostStepsExit": 0, "problems": []}
        unit = "a terrace-cloud-* or terrace-lease-sftp-* unit is still loaded on this machine"
        cases = [(passed, (True, 0)), ({**passed, "problems": [unit]}, (True, 0)),
                 ({**passed, "failedStep": "1.4"}, (False, 1)), ({**passed, "hostStepsExit": 2}, (False, 1)),
                 ({**passed, "hostStepsExit": None}, (False, 1)), ({**passed, "interrupted": True}, (False, 4)),
                 ({**passed, "problems": ["step 3: the child or its process group could not be verified gone"]},
                  (False, 1)),
                 ({**passed, "problems": ["the binding refresher did not stop"]}, (False, 1)),
                 ({**passed, "problems": ["host steps ended with 0 (pass); their forwards are not verified stopped"]},
                  (False, 1)),
                 (None, (False, 137))]
        earlier = {"passed": False, "exit": 9, "teardown": {}}
        lease.write_private(self.R / "lease-closed.json", {})
        (self.R / "driver").mkdir(mode=0o700, exist_ok=True)
        for closing, verdict in cases:
            with self.subTest(closing=closing):
                for name in ("receipt.json", "driver/closing-1.json"):
                    (self.R / name).unlink(missing_ok=True)
                if closing is not None:
                    lease.write_private(self.R / "driver/closing-1.json", closing)
                lease.write_private(self.R / "receipt.json", {
                    "kind": "production-demonstration", "passed": False, "exit": 137, "teardown": {},
                    "teardownHistory": [earlier]})
                restating = driver.Driver(self.config(), self.tools, out=self.out, err=self.err)
                self.assertTrue(restating.restate_receipt(False))
                receipt = json.loads((self.R / "receipt.json").read_text())
                self.assertEqual((receipt["passed"], receipt["exit"]), verdict)
                self.assertEqual(receipt["teardownHistory"],
                                 [earlier, {"passed": False, "exit": 137, "teardown": {}}])

    def test_a_lease_that_is_not_closed_leaves_the_receipt_alone(self):
        earlier = self.receipt_of_an_escalated_run()
        restating = driver.Driver(self.config(), self.tools, out=self.out, err=self.err)
        self.assertFalse(restating.restate_receipt(False))
        self.assertEqual(json.loads((self.R / "receipt.json").read_text()), earlier)

    def test_an_unreadable_receipt_is_reported_and_left_alone(self):
        self.tools.fail["7.3"] = 1
        self.drive()
        lease.write_private(self.R / "receipt.json", {"kind": "production-demonstration"})
        del self.tools.fail["7.3"]
        self.assertEqual(self.resume(), driver.EXIT_PASS)
        self.assertIn("receipt.json could not be rewritten", self.err.getvalue())
        self.assertEqual(json.loads((self.R / "receipt.json").read_text()), {"kind": "production-demonstration"})

    def test_resume_delete_after_person_check(self):
        self.tools.fail["1.3d"] = 1
        self.tools.fail["7.3"] = 1
        self.sftp_left_running = True
        (self.R / "sftp/sftp-listener.json").write_text("{}")
        self.drive()
        cfg = self.config()
        self.tools.overrides["resume-load"] = lambda argv: (0, b"loaded\n")
        self.assertEqual(driver.resume_teardown(cfg, self.tools, delete_after_person_check=True, out=self.out,
                                                err=self.err), driver.EXIT_ESCALATE)
        self.assertTrue((self.R / "provider-token").exists())
        self.receipt_of_an_escalated_run()
        self.tools.overrides["resume-load"] = lambda argv: (0, b"not-found\n")
        self.audit_baseline = dict(BASELINE, servers={})
        self.assertEqual(driver.resume_teardown(cfg, self.tools, delete_after_person_check=True, out=self.out,
                                                err=self.err), driver.EXIT_ESCALATE)
        self.assertTrue((self.R / "provider-token").exists())
        self.audit_baseline = BASELINE
        self.tools.calls.clear()
        self.assertEqual(driver.resume_teardown(cfg, self.tools, delete_after_person_check=True, out=self.out,
                                                err=self.err), driver.EXIT_PASS)
        self.assertIn("7.2", self.labels())
        self.assertNotIn("7.6", self.labels())
        self.assertFalse((self.R / "provider-token").exists())
        self.assertFalse((self.R / "sftp").exists())
        self.assertTrue(list(self.R.glob("lease-closed*.json")))
        self.assertFalse((self.leases / (RUN + ".open")).exists())
        receipt = json.loads((self.R / "receipt.json").read_text())
        self.assertEqual((receipt["passed"], receipt["teardown"], receipt["resumedTeardown"]["verifiedBy"]),
                         (False, {"closed": True, "inventoryEqual": True, "absent": False}, "person check"))


class Deletion(Harness):
    def test_nothing_outside_the_run_directory_is_deleted(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep").write_text("keep")
        sibling = self.leases / ("d" * 32)
        sibling.mkdir(mode=0o700)
        (sibling / "provider-token").write_text("other run")
        (sibling / "lease-closed.json").write_text("{}")
        (self.leases / "notes").write_text("keep")
        (self.R / "secrets/escape").symlink_to(outside / "keep")
        (self.R / "sftp/escape-dir").symlink_to(outside)
        (self.R / "host-stage/escape").symlink_to(outside)
        self.assertEqual(self.drive(), driver.EXIT_PASS)
        self.assertEqual((outside / "keep").read_text(), "keep")
        self.assertEqual((sibling / "provider-token").read_text(), "other run")
        self.assertTrue((self.leases / "notes").exists())
        self.assertTrue(self.source.joinpath("infra/cloud/rehearsal_lease.py").exists())

    def test_remove_inside_refuses_paths_out_of_the_run_directory(self):
        for bad in ("../x", "/etc/passwd", "a/../../x"):
            with self.subTest(bad=bad), self.assertRaises(driver.Failed):
                driver.remove_inside(self.R, bad)
        (self.tmp / "target").mkdir()
        (self.tmp / "target/file").write_text("x")
        (self.R / "foundation").symlink_to(self.tmp / "target")
        with self.assertRaises(driver.Failed):
            driver.remove_inside(self.R, "foundation/file")
        self.assertTrue((self.tmp / "target/file").exists())


class Refusals(Harness):
    def refused(self, pattern, cfg=None, start=FIXED):
        with self.assertRaisesRegex(driver.Refused, pattern):
            driver.make_plan(cfg or self.config(), self.tools, start)

    def at(self, text):
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()

    def test_window_boundaries(self):
        for start in ("2026-12-01 03:45:00", "2026-12-01 17:45:00", "2026-12-01 12:00:00"):
            with self.subTest(start=start):
                driver.make_plan(self.config(), self.tools, self.at(start))
        for start in ("2026-12-01 03:44:59", "2026-12-01 17:45:01", "2026-12-01 23:00:00", "2026-12-01 02:00:00",
                      "2026-12-31 22:30:00", "2026-12-01 03:12:00", "2026-11-30 20:00:00"):
            with self.subTest(start=start):
                self.refused("G7", start=self.at(start))

    def test_window_arithmetic(self):
        def span(a, b):
            return driver.window_conflicts(datetime.fromisoformat(a + "+00:00"), datetime.fromisoformat(b + "+00:00"))
        self.assertEqual(span("2026-12-01T03:45:00", "2026-12-01T22:25:00"), [])
        self.assertEqual(len(span("2026-12-01T03:44:59", "2026-12-01T04:00:00")), 1)
        self.assertEqual(len(span("2026-12-01T22:24:00", "2026-12-01T22:26:00")), 1)
        self.assertEqual(len(span("2026-12-31T23:59:00", "2027-01-01T00:01:00")), 1)  # across midnight and the year
        self.assertEqual(len(span("2026-12-01T03:09:00", "2026-12-01T03:20:00")), 2)  # both spans
        self.assertEqual(span("2026-12-01T03:10:00", "2026-12-01T03:15:00"), [])  # the gap between them

    def arm_at(self, text):
        self.setUp()
        cfg = self.config()
        digest = self.plan(cfg)
        self.tools.calls.clear()
        d = driver.Driver(cfg, self.tools, out=self.out, err=self.err, now=lambda: self.at(text), sleep=lambda _: None)
        d.start = lambda approved: driver.make_plan(cfg, self.tools, FIXED)  # approved earlier, started late
        return d.run(digest)

    def test_window_rechecked_at_arming_including_the_timer_cleanup_tail(self):
        # Lease plus the timer's own cleanup: 15900 s. 18:00:00 + 15900 s = 22:25:00 (touches the block: allowed).
        self.assertEqual(self.arm_at("2026-12-01 18:00:00"), driver.EXIT_PASS)
        self.assertEqual(self.arm_at("2026-12-01 18:00:01"), driver.EXIT_STEP_FAILED)
        self.assertNotIn("1.1a", self.labels())
        self.assertNotIn("7.3", self.labels())

    def test_kexec_archive_refusals(self):
        diagnostic = self.store / f"{STORE_HASH}-terrace-kexec-tarball-diagnostic"
        diagnostic.mkdir()
        (diagnostic / "nixos-kexec-installer-x86_64-linux.tar.gz").write_bytes(b"x")
        self.refused("G5", self.config(kexec_archive=diagnostic / "nixos-kexec-installer-x86_64-linux.tar.gz"))
        renamed = self.tmp / "stock-kexec-network-diagnostic.tar.gz"
        renamed.symlink_to(self.archive)  # the genuine bytes and store path, under a diagnostic name
        self.refused("G5: kexec archive refused", self.config(kexec_archive=renamed))
        other = self.store / f"{'z' * 32}-terrace-kexec-tarball"
        other.mkdir()
        (other / "nixos-kexec-installer-x86_64-linux.tar.gz").write_bytes(b"kexec archive bytes")
        self.refused("G5: the kexec archive is not", self.config(kexec_archive=other / "nixos-kexec-installer-x86_64-linux.tar.gz"))
        self.refused("G5: kexec archive digest", self.config(kexec_sha256="0" * 64))
        self.tools.fail["plan-kexec-eval"] = 1
        self.refused("G5: could not evaluate")

    def test_store_path_refusals(self):
        self.tools.fail["plan-store-validity"] = 1
        self.tools.overrides["plan-store-validity-path"] = lambda argv: (1 if argv[-1] == VARIANTS["v3"] else 0, b"")
        self.refused(r"G6: prestaged store paths missing or not valid .*: variant v3 " + re.escape(VARIANTS["v3"])
                     + r"\. Build `install` and `variants`")
        self.tools.overrides["plan-store-validity-path"] = lambda argv: (1 if argv[-1] in (SYSTEM, DISKO) else 0, b"")
        self.refused(r": V0 system \(install\) .*; Disko script \(install\) ")
        del self.tools.fail["plan-store-validity"], self.tools.overrides["plan-store-validity-path"]
        self.refused("is not called nix-store", self.config(nix_store=str(self.bin / "nix")))
        # The set check fails but every single path checks out: still refused, and the singles ran with the bound tool.
        self.tools.fail["plan-store-validity"] = 1
        self.tools.overrides["plan-store-validity-path"] = lambda argv: (0, b"")
        self.refused(r"G6: .*none singly; the set check failed")
        singles = [argv for label, argv in self.tools.calls if label == "plan-store-validity-path"]
        self.assertTrue(singles and all(argv[0] == str(self.bin / "nix-store") and argv[1] == "--check-validity"
                                        for argv in singles))
        del self.tools.fail["plan-store-validity"], self.tools.overrides["plan-store-validity-path"]

    def test_a_link_named_nix_store_to_the_multicall_binary_is_accepted(self):
        links = self.tmp / "links"
        links.mkdir()
        (links / "nix-store").symlink_to(self.bin / "nix")
        plan = driver.make_plan(self.config(nix_store=str(links / "nix-store")), self.tools, FIXED)
        self.assertEqual(plan["inputs"]["tools"]["nix_store"]["path"], str(links / "nix-store"))
        self.tools.overrides["plan-store-roots"] = lambda argv: (0, b"/elsewhere -> x\n")
        self.refused("G6: lease is not a GC root")
        del self.tools.overrides["plan-store-roots"]
        bad = self.store / f"{'m' * 32}-lease-variants.json"
        bad.write_text(json.dumps(dict(VARIANTS, v0=VARIANTS["v1"])))
        self.refused("G6: variants", self.config(variants=bad))

    def test_open_lease_refusals(self):
        (self.leases / ("e" * 32 + ".open")).write_text("x")
        self.refused("another lease is open")
        (self.leases / ("e" * 32 + ".open")).unlink()
        other = self.leases / ("f" * 32)
        other.mkdir(mode=0o700)
        (other / "lease.json").write_text("{}")
        self.refused("not closed")
        (other / "lease-closed.json").write_text("{}")
        driver.make_plan(self.config(), self.tools, FIXED)
        (self.leases / (RUN + ".open")).write_text("x")
        self.refused("own open pointer")
        (self.leases / (RUN + ".open")).unlink()
        lease.write_private(self.R / "lease.json", {})
        self.refused("already exists")

    def test_other_input_refusals(self):
        outside = self.tmp / "token"
        outside.write_text(PLANTED["token"])
        outside.chmod(0o600)
        self.refused("credential file must be a 0600 copy directly inside", self.config(credential_file=outside))
        (self.R / "provider-token").chmod(0o644)
        self.refused("credential")
        (self.R / "provider-token").chmod(0o600)
        self.refused("manifest", self.config(manifest_sha256="0" * 64))
        self.refused("ssh-cidr", self.config(ssh_cidr="0.0.0.0/0"))
        self.refused("free", self.config(min_free_bytes=1 << 62))
        self.refused("absolute path", self.config(nix="nix"))
        self.refused("child-path", self.config(child_path="relative/bin"))
        self.refused("unit-path", self.config(unit_path=str(self.tmp / "no-such-dir")))
        self.tools.overrides["idle-units"] = lambda argv: (0, b"terrace-cloud-x.timer loaded active waiting\n")
        self.refused("not idle")
        del self.tools.overrides["idle-units"]
        (self.source / "infra/nixos/lease_host_steps.py").unlink()
        self.refused("lease_host_steps.py", self.config(manifest_sha256=driver.tree_manifest(self.source)))

    def test_refuses_root(self):
        driver.running_as_root = lambda: True
        self.refused("root")
        self.assertEqual(driver.resume_teardown(self.config(), self.tools, out=self.out, err=self.err),
                         driver.EXIT_INPUTS)

    def test_unexpected_input_error_exits_2_with_nothing_started(self):
        cfg = self.config()
        digest = self.plan(cfg)
        (self.R / "lease-inputs.json").write_text("{not json")
        d = driver.Driver(cfg, self.tools, out=self.out, err=self.err, now=lambda: FIXED)
        self.assertEqual(d.run(digest), driver.EXIT_INPUTS)
        self.assertFalse((self.leases / (RUN + ".open")).exists())
        self.assertFalse((self.R / "driver").exists())

    def test_queue_check_is_reported_whether_or_not_supplied(self):
        plan = driver.make_plan(self.config(), self.tools, FIXED)
        queue = [c for c in plan["checks"] if c["check"] == "heavy queue"][0]
        self.assertEqual(queue["result"], "NOT MADE")
        self.assertIn("not made", driver.render_plan(plan, "0" * 64))
        q = str(self.bin / "queue-idle")
        plan = driver.make_plan(self.config(queue_command=q), self.tools, FIXED)
        self.assertEqual([c for c in plan["checks"] if c["check"] == "heavy queue"][0]["detail"],
                         f"supplied: {q} exit 0")
        self.tools.fail["idle-queue"] = 1
        self.refused("heavy-queue check", self.config(queue_command=q))

    def test_run_refuses_an_unapproved_or_changed_plan(self):
        cfg = self.config()
        digest = self.plan(cfg)
        d = driver.Driver(cfg, self.tools, out=self.out, err=self.err, now=lambda: FIXED)
        self.assertEqual(d.run("0" * 64), driver.EXIT_INPUTS)
        changed = self.config(ssh_cidr="198.51.100.10/32")
        d = driver.Driver(changed, self.tools, out=self.out, err=self.err, now=lambda: FIXED)
        self.assertEqual(d.run(digest), driver.EXIT_INPUTS)
        self.assertFalse((self.leases / (RUN + ".open")).exists())

    def changed_between_plan_and_run(self, change):
        cfg = self.config()
        digest = self.plan(cfg)
        undo = change()
        try:
            d = driver.Driver(cfg, self.tools, out=self.out, err=self.err, now=lambda: FIXED)
            return d.run(digest)
        finally:
            undo()

    def test_plan_digest_binds_steps_teardown_tools_and_host_steps(self):
        def steps():
            original = driver.run_steps

            def changed(cfg):
                result = original(cfg)
                result[0].bound += 1
                return result
            driver.run_steps = changed
            return lambda: setattr(driver, "run_steps", original)

        def teardown():
            original = driver.TEARDOWN
            driver.TEARDOWN = original[:-1]
            return lambda: setattr(driver, "TEARDOWN", original)

        def tool():
            (self.bin / "restic").write_text("#!/bin/sh\nexit 1\n")
            return lambda: None

        def host_list():
            self.tools.overrides["plan-host-steps-list"] = lambda argv: (0, HOST_LIST + b"7  something new\n")
            return lambda: self.tools.overrides.pop("plan-host-steps-list")
        for name, change in (("steps", steps), ("teardown", teardown), ("tool", tool), ("host steps", host_list)):
            with self.subTest(name=name):
                self.setUp()
                self.assertEqual(self.changed_between_plan_and_run(change), driver.EXIT_INPUTS)
                self.assertIn("changed since the plan", self.err.getvalue())

    def test_plan_lists_every_step_with_its_fields(self):
        plan = driver.make_plan(self.config(), self.tools, FIXED)
        self.assertEqual([s["id"] for s in plan["steps"]], [s.id for s in driver.run_steps(self.config())])
        for step in plan["steps"]:
            self.assertTrue(all(step[key] for key in ("command", "guard", "expected", "evidence", "stop")), step)
        text = driver.render_plan(plan, "f" * 64)
        for needle in ("cap 5.0 USD", "expiry", "--approved-plan-sha " + "f" * 64, "systemd-run",
                       "RuntimeMaxSec=230", "--server-type cpx42 --location nbg1", "servers=1, primary_ips=2, ssh_keys=1",
                       SYSTEM, DISKO, INSTALLER, VARIANTS["v5"], "throwaway SFTP endpoint and reverse forward",
                       "Runs as root", "Exit codes", "sha256"):
            self.assertIn(needle, text)
        self.assertNotIn(PLANTED["token"], text)


class Units(Harness):
    def test_bounded_units_match_what_the_tools_require(self):
        cfg = self.config()
        for step in [s for s in driver.run_steps(cfg) if s.unit]:
            argv = driver.bounded_unit(cfg, step.unit, list(step.command))
            tool = Path(step.command[4]).name
            if tool == "rehearsal_provider_actions.py":
                scope, kind = f"{step.command[6]}-{step.command[7]}", "create"
            else:
                scope, kind = step.command[6], step.command[5]
            seen = {}

            class FakePath:
                def __init__(self, _path):
                    pass

                def read_text(self):
                    return "0::/system.slice/" + step.unit + "\n"
            properties = {"--property=KillMode=control-group": ("KillMode", "control-group"),
                          "--service-type=exec": ("Type", "exec"),
                          "--property=RuntimeMaxSec=230": ("RuntimeMaxUSec", "3min 50s"),
                          "--property=TimeoutStopSec=10s": ("TimeoutStopUSec", "10s")}
            granted = dict(properties[a] for a in argv if a in properties)
            original_path, original_read = apply.Path, apply.timer.read_properties
            apply.Path = FakePath
            apply.timer.read_properties = lambda unit, expected: seen.update(unit=unit) or {
                key: (str(os.getpid()) if key == "MainPID" else granted.get(key)) for key in expected}
            try:
                apply.require_run_unit(RUN, scope, kind)
            finally:
                apply.Path, apply.timer.read_properties = original_path, original_read
            self.assertEqual(seen["unit"], step.unit, step.id)


HEX64 = re.compile(r"[a-f0-9]{64}")
IPV4 = re.compile(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}")

PARSERS = {"rehearsal_lease.py": lease.build_parser, "rehearsal_apply.py": apply.build_parser,
           "rehearsal_timer.py": rehearsal_timer.build_parser,
           "rehearsal_provider_actions.py": rehearsal_provider_actions.build_parser,
           "rehearsal_sftp.py": rehearsal_sftp.build_parser, "stock_kexec.py": stock_kexec.build_parser,
           "lease_install_plan.py": lease_install_plan.build_parser, "rescue_install.py": rescue_install.build_parser,
           "lease_host_steps.py": lease_host_steps.parser, "rehearsal_lease_driver.py": driver.parser}


def parse_with(tool, argv):
    """Parse argv with the tool's real parser; a parse error becomes a message instead of an exit."""
    error = io.StringIO()
    try:
        with contextlib.redirect_stderr(error):
            return PARSERS[tool]().parse_args(argv), None
    except SystemExit:
        return None, error.getvalue().strip().splitlines()[-1]


def contract_problems(tool, args, unit=None, run=RUN, now=FIXED):
    """What a tool's code requires although its argument parser does not. Returns the broken rules."""
    broken = []

    def need(condition, rule):
        if not condition:
            broken.append(f"{tool}: {rule}")
    if tool == "rehearsal_apply.py":
        if args.action in ("preview", "create"):
            need(HEX64.fullmatch(args.source_sha or ""), f"{args.action} needs --source-sha (64 hex): operate() refuses it")
            suffix = "apply" if args.action == "create" else "preview"
            need(unit == f"terrace-cloud-{run}-{args.phase}-{suffix}.service",
                 f"{args.action} {args.phase} must run in the unit require_run_unit names")
        if args.action == "create":
            need(HEX64.fullmatch(args.review_sha or ""), "create needs --review-sha (64 hex): the reviewed digest")
        if args.action == "binding":
            need(args.role in lease.ROLES, "binding needs --role: observe_server refuses a missing role")
            need(unit is None, "binding reads only and needs no bounded writer unit")
    elif tool == "rehearsal_lease.py":
        if args.action == "availability":
            need(args.server_type and args.location, "availability needs --server-type and --location")
        if args.action == "prepare":
            need(args.run, "prepare needs --run")
            need(args.expires is not None and now + 300 < args.expires <= now + 21600,
                 "prepare needs --expires between 5 minutes and 6 hours ahead")
    elif tool == "rehearsal_provider_actions.py":
        need(unit == f"terrace-cloud-{run}-{args.phase}-{args.role}-apply.service",
             "the action must run in the unit require_run_unit names (<phase>-<role>-apply)")
    elif tool == "rehearsal_sftp.py":
        if args.action == "prepare":
            need(args.ssh_keygen and args.client_public_key, "prepare needs --ssh-keygen and --client-public-key")
        if args.action == "start":
            need(args.rclone, "start needs --rclone")
        if args.action == "watch":
            need(args.unit and args.limit_bytes, "watch needs --unit and --limit-bytes")
    elif tool == "stock_kexec.py":
        if args.dispatch:
            need(HEX64.fullmatch(args.dispatch[1]) and os.path.isabs(args.dispatch[0]),
                 "--dispatch needs an absolute archive path and its 64-hex sha256")
        if args.inspect_target is not None:
            need(args.inspect_target > 0, "--inspect-target needs a positive disk size in GB")
    elif tool == "rescue_install.py":
        if args.install_approved_sha is not None:
            need(HEX64.fullmatch(args.install_approved_sha), "--install-approved-sha needs the 64-hex plan digest")
    elif tool == "lease_host_steps.py":
        if args.command in ("pin", "run"):
            need(IPV4.fullmatch(args.address), "--address must be a dotted IPv4 address")
        if args.command == "run":
            need(not (args.steps and args.end), "--to goes with --from, not --steps")
    elif tool == "rehearsal_lease_driver.py":
        need(args.command == "wait-ssh" and IPV4.fullmatch(args.address) and args.seconds > 0 and args.ssh,
             "only `wait-ssh ADDRESS --run-directory D --ssh S --seconds N` is a child command, with an IPv4 address")
    return broken


class ToolContracts(Harness):
    """Every command the driver builds must meet the real argument contract of the tool it runs (lease 7 stopped at
    step 1.2a because a preview carried no --source-sha, which only the tool's code required)."""

    def values(self):
        return dict(address=ADDRESS, source_sha=self.source_sha, review_foundation="a" * 64, review_original="b" * 64,
                    install_sha="c" * 64, expires=str(int(FIXED) + driver.LEASE_SECONDS),
                    preflight_run="d" * 32, preflight_expires=str(int(FIXED) + 1800))

    def check(self, cfg, argv):
        """Strip sudo/systemd-run and the interpreter prefix, parse with the tool's own parser, apply the rules.
        Returns the tool's file name, or None when argv runs something that is not one of our Python tools."""
        unit = None
        if argv[0] == cfg.sudo and len(argv) > 2 and Path(argv[2]).name == "systemd-run":
            unit = next(part[len("--unit="):] for part in argv if part.startswith("--unit="))
            argv = argv[argv.index(cfg.python):]
        if argv[0] != cfg.python:
            return None
        self.assertEqual(tuple(argv[1:4]), tuple(driver.PYTHON_FLAGS), argv)
        tool, rest = Path(argv[4]).name, argv[5:]
        self.assertIn(tool, PARSERS, f"{tool} runs in a step but has no registered parser: add it to PARSERS")
        args, error = parse_with(tool, rest)
        self.assertIsNone(error, f"{tool} {' '.join(rest)}: {error}")
        self.assertEqual(contract_problems(tool, args, unit), [], " ".join(rest))
        return tool

    def test_every_step_that_runs_one_of_our_tools_meets_its_contract(self):
        cfg = self.config()
        seen = set()
        for step in driver.run_steps(cfg):
            if step.internal:
                continue
            argv = [part.format_map(self.values()) for part in step.command]
            self.assertFalse(any("{" in part for part in argv), step.id)
            if step.unit:
                argv = driver.bounded_unit(cfg, step.unit, argv)
            with self.subTest(step=step.id):
                tool = self.check(cfg, argv)
                if tool:
                    seen.add(tool)
        self.assertEqual(seen, set(PARSERS) - {"rehearsal_sftp.py"})  # the SFTP stop is a teardown call

    def test_every_call_of_a_real_run_meets_its_contract(self):
        self.sftp_left_running = True  # step 7.2 then runs rehearsal_sftp.py too
        self.assertEqual(self.drive(), driver.EXIT_PASS, self.err.getvalue())
        cfg = self.config()
        tools = set()
        for label, argv in self.tools.calls:
            with self.subTest(label=label):
                tool = self.check(cfg, argv)
                if tool:
                    tools.add(tool)
        self.assertEqual(tools, set(PARSERS))

    def test_the_old_preview_argv_breaks_the_contract(self):
        cfg = self.config()
        step = next(s for s in driver.run_steps(cfg) if s.id == "1.2a")
        old = [part for part in step.command if part not in ("--source-sha", "{source_sha}")]
        self.assertEqual(old[5:], ["preview", "foundation", "--directory", str(self.R), "--credential-file",
                                   str(self.R / "provider-token")])
        args, error = parse_with("rehearsal_apply.py", old[5:])
        self.assertIsNone(error)  # argparse accepts it, as it did on 2026-12-01
        self.assertEqual(len(contract_problems("rehearsal_apply.py", args, step.unit)), 1)

    def test_each_rule_catches_its_violation(self):
        creds = ["--directory", "/r", "--credential-file", "/r/t"]
        preview_unit = f"terrace-cloud-{RUN}-foundation-preview.service"
        for argv, tool, unit in (
                (["preview", "foundation", *creds], "rehearsal_apply.py", preview_unit),
                (["preview", "foundation", *creds, "--source-sha", "xyz"], "rehearsal_apply.py", preview_unit),
                (["preview", "foundation", *creds, "--source-sha", "1" * 64], "rehearsal_apply.py", "other.service"),
                (["create", "foundation", *creds, "--source-sha", "1" * 64], "rehearsal_apply.py",
                 f"terrace-cloud-{RUN}-foundation-apply.service"),
                (["binding", "original", *creds], "rehearsal_apply.py", None),
                (["availability", *creds, "--location", "nbg1"], "rehearsal_lease.py", None),
                (["prepare", *creds, "--run", RUN], "rehearsal_lease.py", None),
                (["prepare", *creds, "--expires", "1"], "rehearsal_lease.py", None),
                (["/r", "original", "app", "--dispatch", "/a", "nothex"], "stock_kexec.py", None),
                (["/r", "original", "app", "--inspect-target", "0"], "stock_kexec.py", None),
                (["/r", "original", "app", "--install-approved-sha", "nothex"], "rescue_install.py", None),
                (["run", "/r", "--address", "host", "--evidence", "/e", "--variants", "/v", "--rclone", "r",
                  "--restic", "r", "--sops", "s", "--terrace-secrets", "t"], "lease_host_steps.py", None),
                (["run", "/r", "--address", ADDRESS, "--evidence", "/e", "--variants", "/v", "--rclone", "r",
                  "--restic", "r", "--sops", "s", "--terrace-secrets", "t", "--steps", "2.1", "--to", "3.1"],
                 "lease_host_steps.py", None),
                (["boot-installed", "original", "app", *creds], "rehearsal_provider_actions.py", None),
                (["start", "--directory", "/r"], "rehearsal_sftp.py", None),
                (["wait-ssh", "host", "--run-directory", "/r"], "rehearsal_lease_driver.py", None)):
            with self.subTest(argv=argv):
                args, error = parse_with(tool, argv)
                self.assertIsNone(error, error)
                self.assertTrue(contract_problems(tool, args, unit), argv)

    def test_a_parse_error_is_reported_not_raised(self):
        args, error = parse_with("rehearsal_apply.py", ["preview", "foundation", "--directory", "/r"])
        self.assertIsNone(args)
        self.assertIn("--credential-file", error)


class WriterUnitStop(Harness):
    """Step 7.1 is judged by what `systemctl show` reads after the stop, not by the stop's exit code."""

    def shows(self, **by_unit):
        """Answer every 7.1 read with the ActiveState named for the unit (suffix), default `inactive`."""
        def answer(argv):
            for suffix, active in by_unit.items():
                if argv[2].endswith(suffix + ".service"):
                    return 0, active.encode() + b"\n"
            return 0, b"inactive\n"
        self.tools.overrides["7.1-show"] = answer

    def test_units_that_are_not_loaded_pass_although_the_stop_exited_5(self):
        self.tools.fail["7.1"] = 5
        self.assertEqual(self.drive(), driver.EXIT_PASS, self.err.getvalue())
        self.assertIn("[7.1] passed: stop bounded writer units", self.out.getvalue())
        self.assertNotIn("[7.1] FAILED", self.out.getvalue())
        self.assertIn("7.1 passed exit 5", (self.R / "driver/steps.log").read_text())
        self.assertEqual(json.loads((self.R / "driver/receipts/7.1.json").read_text())["exit"], 5)

    def test_units_read_inactive_or_failed_pass(self):
        self.shows(**{"foundation-apply": "failed"})
        self.tools.fail["7.1"] = 1
        self.assertEqual(self.drive(), driver.EXIT_PASS, self.err.getvalue())
        self.assertIn("[7.1] passed", self.out.getvalue())

    def test_a_unit_still_active_fails_the_step_and_escalates_whatever_the_stop_exited(self):
        for answer in ("active", "activating", "deactivating", "reloading"):
            for code in (0, 5):
                with self.subTest(answer=answer, code=code):
                    self.setUp()
                    self.shows(**{"original-apply": answer})
                    if code:
                        self.tools.fail["7.1"] = code
                    self.drive()
                    self.assertEqual(self.code, driver.EXIT_ESCALATE)
                    self.assertIn("[7.1] FAILED", self.out.getvalue())
                    self.assertNotIn("7.3", self.labels())
                    self.assertIn("a bounded writer unit is not verified inactive", self.err.getvalue())

    def test_an_unreadable_or_malformed_state_fails_the_step(self):
        for answer in ((1, b"inactive\n"), (0, b""), (0, b"Not Found\n")):
            with self.subTest(answer=answer):
                self.setUp()
                self.tools.overrides["7.1-show"] = lambda argv, answer=answer: answer
                self.drive()
                self.assertEqual(self.code, driver.EXIT_ESCALATE)
                self.assertIn("[7.1] FAILED", self.out.getvalue())
                self.assertNotIn("7.3", self.labels())

    def test_a_stop_that_failed_for_another_reason_than_not_loaded_is_noted(self):
        for code, noted in ((0, False), (5, False), (1, True), (255, True)):
            with self.subTest(code=code):
                self.setUp()
                if code:
                    self.tools.fail["7.1"] = code
                self.assertEqual(self.drive(), driver.EXIT_PASS, self.err.getvalue())
                self.assertIn("[7.1] passed", self.out.getvalue())
                note = f"stop command exited {code}; units read inactive"
                self.assertEqual(note in self.out.getvalue(), noted)
                self.assertEqual(note in (self.R / "driver/steps.log").read_text(), noted)

    def test_no_note_when_the_units_do_not_read_inactive(self):
        self.shows(**{"original-apply": "active"})
        self.tools.fail["7.1"] = 1
        self.drive()
        self.assertIn("[7.1] FAILED", self.out.getvalue())
        self.assertNotIn("units read inactive", self.out.getvalue())
        self.assertNotIn("units read inactive", (self.R / "driver/steps.log").read_text())

    def test_a_state_that_cannot_be_read_because_the_check_raised_is_not_verified(self):
        real = driver.Driver.units_stopped

        def units_stopped(me, units, label):
            if label == "7.1-show":
                raise RuntimeError("boom")
            return real(me, units, label)
        with mock.patch.object(driver.Driver, "units_stopped", units_stopped):
            self.drive()
        self.assertIn("[7.1] FAILED", self.out.getvalue())
        self.assertEqual(self.code, driver.EXIT_ESCALATE)
        self.assertNotIn("7.3", self.labels())

    def test_a_stop_child_not_verified_gone_fails_the_step_even_if_the_units_read_inactive(self):
        outcome = driver.Outcome(0, b"", None, False)
        real = driver.Driver.run_child
        with mock.patch.object(driver.Driver, "run_child", autospec=True,
                               side_effect=lambda me, argv, bound, **kw: outcome if argv[1:3] == ["-n", SYSTEMCTL]
                               else real(me, argv, bound, **kw)):
            self.drive()
        self.assertIn("[7.1] FAILED", self.out.getvalue())
        self.assertEqual(self.code, driver.EXIT_ESCALATE)


class FinalAuditLog(Harness):
    def test_step_7_5_has_a_line_in_the_step_log(self):
        self.assertEqual(self.drive(), driver.EXIT_PASS)
        lines = (self.R / "driver/steps.log").read_text().splitlines()
        self.assertIn("7.5 passed final audit", lines)
        steps = [line.split()[0] for line in lines if re.match(r"[0-9]\.[0-9a-z-]+ (passed|failed)", line)]
        for step in ("7.1", "7.3", "7.4", "7.5", "7.6"):
            self.assertIn(step, steps)
        self.assertLess(steps.index("7.4"), steps.index("7.5"))
        self.assertLess(steps.index("7.5"), steps.index("7.6"))

    def test_a_failed_final_audit_is_logged_as_failed(self):
        self.absence_reads = 2
        self.drive()
        self.assertIn("7.5 failed final audit", (self.R / "driver/steps.log").read_text())


class PreviewArguments(Harness):
    def test_the_plan_shows_the_source_digest_on_both_previews_and_both_creates(self):
        plan = driver.make_plan(self.config(), self.tools, FIXED)
        commands = {step["id"]: step["command"] for step in plan["steps"]}
        for step in ("1.2a", "1.2b", "1.3c", "1.3d"):
            self.assertIn("--source-sha '{source_sha}'", commands[step], step)
        self.assertNotIn("--review-sha", commands["1.2a"] + commands["1.3c"])
        self.assertNotIn("source_sha", " ".join(v for k, v in commands.items() if k not in ("1.2a", "1.2b", "1.3c", "1.3d")))

    def test_the_source_digest_is_known_before_the_first_preview_and_equals_the_staged_one(self):
        self.drive()
        for label in ("1.2a", "1.3c"):
            argv = next(argv for call, argv in self.tools.calls if call == label)
            self.assertEqual(argv[argv.index("--source-sha") + 1], self.source_sha)
            self.assertLess(self.labels().index(label), self.labels().index("1.2b" if label == "1.2a" else "1.3d"))


class WaitSsh(Harness):
    """Step 1.7b: only an SSH login under the pinned installed host key ends the wait."""

    def clock(self):
        state = {"now": 0.0, "starts": []}
        return state, (lambda: state["now"]), (lambda seconds: state.update(now=state["now"] + seconds))

    def pin(self):
        (self.R / "host-known-hosts").write_text(f"{ADDRESS} ssh-ed25519 AAAA\n")

    def test_the_attempt_is_the_host_steps_own_pinned_ssh_and_succeeds_at_once(self):
        self.pin()
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            return subprocess.CompletedProcess(argv, 0)
        state, monotonic, sleep = self.clock()
        self.assertEqual(driver.wait_ssh(self.R, ADDRESS, "/x/ssh", 300, run=run, monotonic=monotonic, sleep=sleep), 0)
        argv, kw = calls[0]
        self.assertEqual(argv[0], "/x/ssh")
        self.assertEqual(argv[-2:], [f"operator@{ADDRESS}", "true"])
        self.assertEqual(argv[1:-2], lease_host_steps.pinned_ssh_options(self.R, 22))
        for option in ("StrictHostKeyChecking=yes", f"UserKnownHostsFile={self.R / 'host-known-hosts'}",
                       "GlobalKnownHostsFile=/dev/null", "BatchMode=yes", "HostKeyAlgorithms=ssh-ed25519"):
            self.assertIn(option, argv)
        self.assertIn(str(self.R / "host-operator-ed25519"), argv)
        self.assertEqual(kw["stdin"], subprocess.DEVNULL)  # ssh must never wait on, or read, this process's input
        self.assertEqual(kw["timeout"], 30)  # one attempt cannot outlast ConnectTimeout by much
        self.assertEqual(kw["stdout"], subprocess.DEVNULL)  # nothing of ssh is shown or kept
        self.assertEqual(kw["stderr"], subprocess.DEVNULL)

    def test_a_host_still_booting_or_the_ram_installer_only_fails_attempts_at_least_7_seconds_apart(self):
        self.pin()
        starts = []
        state, monotonic, sleep = self.clock()

        def run(argv, **kw):
            starts.append(state["now"])
            state["now"] += 0.4  # a refused connection or a host key mismatch ends quickly
            return subprocess.CompletedProcess(argv, 255 if len(starts) < 4 else 0)
        seconds = driver.wait_ssh(self.R, ADDRESS, "ssh", 300, run=run, monotonic=monotonic, sleep=sleep)
        self.assertEqual(len(starts), 4)
        self.assertEqual(seconds, 21)
        self.assertTrue(all(b - a >= 7 for a, b in zip(starts, starts[1:])), starts)

    def test_no_answer_by_the_bound_fails_and_never_hammers(self):
        self.pin()
        starts = []
        state, monotonic, sleep = self.clock()

        def run(argv, **kw):
            starts.append(state["now"])
            raise subprocess.TimeoutExpired(argv, 30)
        self.assertIsNone(driver.wait_ssh(self.R, ADDRESS, "ssh", 300, run=run, monotonic=monotonic, sleep=sleep))
        self.assertLessEqual(len(starts), 300 // 7 + 1)
        self.assertGreater(len(starts), 30)

    def test_nothing_is_tried_without_the_pin_or_with_a_bad_address(self):
        called = []
        with self.assertRaises(Exception):
            driver.wait_ssh(self.R, ADDRESS, "ssh", 5, run=lambda *a, **k: called.append(1))
        self.pin()
        with self.assertRaises(Exception):
            driver.wait_ssh(self.R, "host; x", "ssh", 5, run=lambda *a, **k: called.append(1))
        self.assertEqual(called, [])

    def test_a_missing_or_unrunnable_ssh_fails_at_once_naming_the_cause(self):
        self.pin()
        state, monotonic, sleep = self.clock()
        with self.assertRaisesRegex(driver.Failed, "ssh could not be started .FileNotFoundError."):
            driver.wait_ssh(self.R, ADDRESS, str(self.tmp / "no-such-ssh"), 300, monotonic=monotonic, sleep=sleep)
        self.assertEqual(state["now"], 0.0)  # no waiting
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = driver.main(["wait-ssh", ADDRESS, "--run-directory", str(self.R), "--ssh", str(self.tmp / "none")])
        self.assertEqual(code, driver.EXIT_STEP_FAILED)
        self.assertIn("ssh could not be started", out.getvalue())

    def test_any_other_subprocess_error_fails_that_attempt_only(self):
        self.pin()
        state, monotonic, sleep = self.clock()
        answers = iter([subprocess.SubprocessError("odd"), subprocess.CompletedProcess([], 0)])

        def run(argv, **kw):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer
        self.assertEqual(driver.wait_ssh(self.R, ADDRESS, "ssh", 300, run=run, monotonic=monotonic, sleep=sleep), 7)

    def test_the_command_exit_codes(self):
        out = io.StringIO()
        for answer, code in ((3, driver.EXIT_PASS), (None, driver.EXIT_STEP_FAILED)):
            with mock.patch.object(driver, "wait_ssh", return_value=answer), contextlib.redirect_stdout(out):
                self.assertEqual(driver.main(["wait-ssh", ADDRESS, "--run-directory", str(self.R)]), code)

    def test_the_step_waits_after_the_pin_and_the_binding_check(self):
        ids = [step.id for step in driver.run_steps(self.config())]
        self.assertEqual(ids[ids.index("1.7a"):ids.index("2.1-6") + 1], ["1.7a", "1.7c", "2.0", "1.7b", "2.1-6"])
        step = next(s for s in driver.run_steps(self.config()) if s.id == "1.7b")
        self.assertIn("wait-ssh", step.command)
        self.assertNotIn("wait-tcp", step.command)
        self.assertEqual(step.bound, 360)  # the 300 s wait plus one attempt's worth of margin


class PlanTimeInputs(Harness):
    """Inputs a tool refuses only after a server exists are refused by the plan instead."""

    def refusal(self, **changes):
        with self.assertRaises(driver.Refused) as caught:
            driver.make_plan(self.config(**changes), self.tools, FIXED)
        return str(caught.exception)

    def test_the_kexec_archive_is_passed_as_its_resolved_file(self):
        link = self.archive.parent / "link.tar.gz"
        link.symlink_to(self.archive)
        cfg = self.config(kexec_archive=link)
        driver.make_plan(cfg, self.tools, FIXED)  # a link to the right store file is a valid input
        step = next(s for s in driver.run_steps(cfg) if s.id == "1.5b")
        self.assertEqual(step.command[step.command.index("--dispatch") + 1], str(self.archive))
        fd = os.open(step.command[step.command.index("--dispatch") + 1], os.O_RDONLY | os.O_NOFOLLOW)
        os.close(fd)

    def test_rclone_must_match_the_sftp_helpers_own_pattern(self):
        self.rclone_pattern.stop()  # the real pattern: a store path
        self.assertIn("--rclone must be the store path", self.refusal())
        self.assertIs(driver.rehearsal_sftp.RCLONE, rehearsal_sftp.RCLONE)  # the helper's pattern, not a copy
        self.assertTrue(rehearsal_sftp.RCLONE.fullmatch(f"/nix/store/{'a' * 32}-rclone-1.68.2/bin/rclone"))

    def test_the_bare_names_must_resolve_on_the_child_path_and_each_is_named(self):
        self.bare_names.stop()
        only = self.tmp / "only"
        only.mkdir()
        for name in driver.CHILD_COMMANDS:
            if name not in ("ssh", "curl"):
                (only / name).write_text("#!/bin/sh\n")
                (only / name).chmod(0o755)
        text = self.refusal(child_path=str(only))
        self.assertIn("ssh, curl", text)
        self.assertNotIn("bash", text)
        self.assertEqual(driver.missing_on_path(str(only)), ["ssh", "curl"])
        self.assertEqual(driver.CHILD_COMMANDS, ("sudo", "ssh", "ssh-keygen", "nix", "bash", "curl"))

    def real_rclone(self, path):
        """Plan with the REAL rclone pattern; resolve_tool is stood in for the one store path that cannot exist here."""
        self.rclone_pattern.stop()
        original = driver.resolve_tool
        fake = lambda value, store: ({"path": value, "real": value} if value == path else original(value, store))
        with mock.patch.object(driver, "resolve_tool", side_effect=fake):
            return driver.make_plan(self.config(rclone=path), self.tools, FIXED)

    def test_the_real_rclone_pattern_refuses_near_misses_and_accepts_a_store_path(self):
        good = f"/nix/store/{'a' * 32}-rclone-1.68.2/bin/rclone"
        for bad in (good + "/extra", good + "x", "/run/current-system/sw/bin/rclone", "x" + good,
                    f"/nix/store/{'a' * 31}-rclone-1.68.2/bin/rclone", f"/nix/store/{'a' * 32}-rclone-beta/bin/rclone"):
            with self.subTest(path=bad):
                with self.assertRaisesRegex(driver.Refused, "--rclone must be the store path"):
                    self.real_rclone(bad)
        self.assertEqual(self.real_rclone(good)["inputs"]["tools"]["rclone"]["path"], good)

    def test_a_file_that_is_not_executable_does_not_count_as_a_command(self):
        self.bare_names.stop()
        only = self.tmp / "only"
        only.mkdir()
        for name in driver.CHILD_COMMANDS:
            (only / name).write_text("#!/bin/sh\n")
            (only / name).chmod(0o755 if name != "bash" else 0o644)
        self.assertEqual(driver.missing_on_path(str(only)), ["bash"])
        self.assertIn("does not resolve bash", self.refusal(child_path=str(only)))

    def test_curl_is_needed_on_the_path_only_when_no_absolute_curl_is_given(self):
        self.bare_names.stop()
        only = self.tmp / "only"
        only.mkdir()
        for name in driver.CHILD_COMMANDS:
            if name != "curl":
                (only / name).write_text("#!/bin/sh\n")
                (only / name).chmod(0o755)
        for name in driver.UNIT_COMMANDS:
            (only / name).write_text("#!/bin/sh\n")
            (only / name).chmod(0o755)
        self.assertIn("does not resolve curl", self.refusal(child_path=str(only), unit_path=str(only)))
        cfg = self.config(child_path=str(only), unit_path=str(only), curl=str(self.bin / "ssh-keygen"))
        self.assertTrue(driver.make_plan(cfg, self.tools, FIXED))
        step = next(s for s in driver.run_steps(cfg) if s.id == "2.1-6")
        self.assertIn("--curl", step.command)

    def test_the_unit_path_must_resolve_pulumi_node_and_the_nodejs_language_host(self):
        self.bare_names.stop()
        stubs = self.tmp / "child-stubs"  # every required child command, so only the unit path can be refused
        stubs.mkdir()
        for name in driver.CHILD_COMMANDS:
            (stubs / name).write_text("#!/bin/sh\n")
            (stubs / name).chmod(0o755)
        only = self.tmp / "unit-only"
        only.mkdir()
        (only / "pulumi").write_text("#!/bin/sh\n")
        (only / "pulumi").chmod(0o755)
        (only / "node").write_text("#!/bin/sh\n")  # not executable
        text = self.refusal(child_path=str(stubs), unit_path=str(only))
        self.assertIn("--unit-path does not resolve node, pulumi-language-nodejs", text)
        self.assertEqual(driver.missing_on_path(str(only), driver.UNIT_COMMANDS), ["node", "pulumi-language-nodejs"])
        self.assertEqual(driver.UNIT_COMMANDS, ("pulumi", "node", "pulumi-language-nodejs"))

    def test_the_run_directory_must_be_its_own_real_path(self):
        alias = self.tmp / "alias"
        alias.symlink_to(self.leases)
        self.assertIn("reached through a link", self.refusal(run_directory=alias / RUN))
        self.assertTrue(driver.make_plan(self.config(), self.tools, FIXED))


class RealValidators(Harness):
    """The first refusal checks of the real tool, run on what the driver itself wrote and passed (no network)."""

    def first_refusals(self, phase, argv):
        R = self.R
        config = apply.parse_json(lease.read_private(R / f"{phase}-input.json", 65536))
        if config["run"] != RUN or config["phase"] != phase:
            raise lease.Rejected("phase input rejected")
        probe_only, single_app = "probeOnly" in config, "roles" in config
        roles = [] if phase == "foundation" else list(lease.cohort_roles(config, phase))
        if single_app and roles != ["app"]:
            raise lease.Rejected("single-host cohort roles rejected")
        shape = {"probe_only": probe_only, "single_app": single_app}
        self.assertTrue(apply.phase_targets(phase, RUN, **shape))
        apply.bootstrap_material(R, phase, config, **shape)
        staged = apply.source_sha(R / "project" / "rehearsal-create")
        self.assertEqual(argv[argv.index("--source-sha") + 1], staged)  # operate()'s "does not match reviewed bytes"

    def test_the_inputs_the_driver_writes_pass_the_first_checks_of_the_real_preview(self):
        checked = []
        for label, phase in (("1.2a", "foundation"), ("1.3c", "original")):
            def hook(argv, label=label, phase=phase):
                inner = argv[argv.index(self.py("infra/cloud/rehearsal_apply.py")[0]):]
                self.first_refusals(phase, inner)
                checked.append(phase)
                return self.tools.effect(label, argv)
            self.tools.overrides[label] = hook
        self.assertEqual(self.drive(), driver.EXIT_PASS, self.err.getvalue())
        self.assertEqual(checked, ["foundation", "original"])

    def test_the_nonce_and_proof_the_driver_writes_pass_the_real_proof_reader(self):
        seen = []

        def hook(argv):
            digest = json.loads((self.R / "original-input.json").read_text())["bootstrapProofs"]["app"]["nonceSha256"]
            seen.append(rescue_install.proof_nonce(self.R, "original-app", digest))
            return self.tools.effect("1.3c", argv)
        self.tools.overrides["1.3c"] = hook
        self.assertEqual(self.drive(), driver.EXIT_PASS, self.err.getvalue())
        self.assertEqual(len(seen), 1)


class Refresher(Harness):
    def test_binding_refresh_failure_stops_the_running_step(self):
        cfg = self.config(refresh_seconds=0.05)
        self.tools.hang.add("1.6b")
        self.tools.fail["1.4-refresh"] = 1
        self.assertEqual(self.drive(cfg), driver.EXIT_STEP_FAILED)
        # The failed refresh stops whichever binding consumer is running when it lands (1.5a to 1.6b).
        failed = [json.loads(path.read_text()) for path in (self.R / "driver/receipts").glob("1.[56]*.json")]
        failed = [r for r in failed if r["status"] == "failed"]
        self.assertEqual(len(failed), 1)
        self.assertIn("binding refresh failed", failed[0]["error"])
        self.assertNotIn("1.7a", self.labels())
        self.assertIn("7.3", self.labels())

    def test_a_refresher_that_raises_is_a_failed_refresh(self):
        cfg = self.config(refresh_seconds=0.05)
        self.tools.hang.add("1.6b")
        original = driver.Driver.run_child

        def raising(this, argv, bound, *, label, **kwargs):
            if label == "1.4-refresh":
                raise OSError("cannot start the binding child")
            return original(this, argv, bound, label=label, **kwargs)
        driver.Driver.run_child = raising
        try:
            self.assertEqual(self.drive(cfg), driver.EXIT_STEP_FAILED)
        finally:
            driver.Driver.run_child = original
        failed = [json.loads(path.read_text()) for path in (self.R / "driver/receipts").glob("1.[56]*.json")]
        self.assertIn("binding refresh failed", [r for r in failed if r["status"] == "failed"][0]["error"])
        self.assertNotIn("1.7a", self.labels())

    def test_refresher_runs_only_around_the_binding_consumers(self):
        cfg = self.config(refresh_seconds=0.01)
        original = self.tools.effect

        def slow(label, argv):
            if label in ("1.5a", "1.6b", "1.7a", "2.1-6"):
                time.sleep(0.1)
            return original(label, argv)
        self.tools.effect = slow
        self.assertEqual(self.drive(cfg), driver.EXIT_PASS)
        labels = self.labels()
        refreshes = [i for i, label in enumerate(labels) if label == "1.4-refresh"]
        self.assertTrue(refreshes)
        self.assertGreater(min(refreshes), labels.index("1.4"))
        self.assertLess(max(refreshes), labels.index("1.7a"))


class Verification(Harness):
    """Children that cannot be verified gone, teardown children that raise, and the last-resort nets."""

    def test_teardown_child_not_verified_gone_escalates_and_never_disarms(self):
        self.tools.overrides["7.3"] = lambda argv: driver.Outcome(0, b"", None, False)
        self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        self.assertNotIn("7.4", self.labels())
        self.assertNotIn("7.6", self.labels())
        self.assertIn("[7.3] FAILED", self.out.getvalue())

    def test_stop_child_not_verified_gone_escalates_although_the_rest_verifies(self):
        self.tools.overrides["7.1"] = lambda argv: driver.Outcome(0, b"", None, False)
        self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        self.assertIn("7.6", self.labels())
        self.assertIn("7.1: its child could not be verified gone", self.err.getvalue())

    def test_host_steps_child_not_verified_gone_escalates(self):
        def host(argv):
            self.tools.effect("2.1-6", argv)
            return driver.Outcome(0, b"", None, False)
        self.tools.overrides["2.1-6"] = host
        self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        self.assertFalse(self.driver.host_verified)

    def test_leftover_child_not_settled_escalates(self):
        self.tools.settle = lambda seconds: False
        self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        self.assertIn("not verified gone", self.err.getvalue())

    def test_a_teardown_child_that_raises_is_never_read_as_success(self):
        for label, absent in (("7.3", "7.4"), ("7.4", "7.5-show"), ("7.6", "7.6-show")):
            with self.subTest(label=label):
                self.setUp()
                original = driver.Driver.run_child

                def raising(this, argv, bound, *, label, original=original, target=label, **kwargs):
                    if label == target:
                        raise RuntimeError("child could not be started")
                    return original(this, argv, bound, label=label, **kwargs)
                driver.Driver.run_child = raising
                try:
                    self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
                finally:
                    driver.Driver.run_child = original
                self.assertNotIn(absent, self.labels())
                self.assertNotEqual(self.driver.state["timer"], "disarmed")
                self.assertTrue((self.R / "provider-token").exists())

    def test_teardown_that_raises_still_escalates(self):
        original = driver.Driver.teardown
        driver.Driver.teardown = lambda self: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        finally:
            driver.Driver.teardown = original
        self.assertIn("teardown raised unexpectedly", self.err.getvalue())

    def test_recovery_text_that_raises_falls_back_to_the_fixed_text(self):
        original = driver.recovery_text
        driver.recovery_text = lambda cfg, summary: (_ for _ in ()).throw(KeyError("x"))
        try:
            self.tools.fail["1.4"] = 1
            self.tools.fail["7.3"] = 1
            self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
        finally:
            driver.recovery_text = original
        self.assertIn("full recovery text could not be built", self.err.getvalue())

    def test_every_child_runs_in_the_run_directory(self):
        self.drive()
        self.assertEqual(set(self.tools.cwds), {str(self.R)})

    def test_timer_state_is_reported_as_read(self):
        for answer, text in (((0, b"active\n"), "ARMED (read active now)"),
                             ((0, b"inactive\n"), "NOT armed (read inactive now)"),
                             ((1, b""), "UNKNOWN (its state could not be read)")):
            with self.subTest(answer=answer):
                self.setUp()
                self.lease_baseline = dict(BASELINE, ssh_keys={})  # fails at 1.1a, before arming
                # The service answers differently, so reading the wrong unit fails.
                other = (0, b"inactive\n") if answer == (0, b"active\n") else (0, b"active\n")
                self.tools.overrides["7.7-timer"] = (
                    lambda argv, answer=answer, other=other: answer if argv[2].endswith(".timer") else other)
                self.assertEqual(self.drive(), driver.EXIT_ESCALATE)
                self.assertNotIn("1.1b", self.labels())
                self.assertIn(text, self.err.getvalue())

    def test_resume_error_after_a_lease_exists_is_escalate(self):
        original = driver.resume_teardown
        driver.resume_teardown = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        try:
            lease.write_private(self.R / "lease.json", {"schema": 1})
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(driver.main(["resume-teardown", "--run-directory", str(self.R)], runner=self.tools),
                                 driver.EXIT_ESCALATE)
            self.assertIn("ESCALATE", err.getvalue())
        finally:
            driver.resume_teardown = original

    def test_person_check_refuses_while_a_writer_unit_is_active(self):
        self.tools.fail["1.3d"] = 1
        self.tools.fail["7.3"] = 1
        self.drive()
        self.tools.overrides["resume-units"] = lambda argv: (0, b"active\n")
        self.tools.calls.clear()
        self.assertEqual(driver.resume_teardown(self.config(), self.tools, delete_after_person_check=True,
                                                out=self.out, err=self.err), driver.EXIT_ESCALATE)
        self.assertNotIn("7.4", self.labels())
        self.assertTrue((self.R / "provider-token").exists())

    def test_plan_records_the_real_bounds(self):
        cfg = self.config(bound_scale=0.01)
        plan = driver.make_plan(cfg, self.tools, FIXED)
        self.assertEqual([s["boundSeconds"] for s in plan["steps"]], [s.bound for s in driver.run_steps(cfg)])
        self.assertIn(7200, [s["boundSeconds"] for s in plan["steps"]])

    def test_sudo_and_path_directories_are_bound_into_the_digest(self):
        def changed_sudo():
            (self.sbin / "sudo").write_text("#!/bin/sh\nexit 7\n")
            return lambda: None

        def other_sudo_path():
            other = self.tmp / "other-sudo"
            shutil.copy(self.sbin / "sudo", other)
            original = self.config
            self.config = lambda **changes: original(**{"sudo": str(other), **changes})
            return lambda: setattr(self, "config", original)

        def new_binary_in_child_path():
            (self.bin / "extra").write_text("#!/bin/sh\n")
            return lambda: None

        def new_binary_in_unit_path():
            (self.tmp / "node-bin" / "node").write_text("#!/bin/sh\n")
            return lambda: None
        for name, change in (("sudo contents", changed_sudo), ("sudo path", other_sudo_path),
                             ("child path", new_binary_in_child_path), ("unit path", new_binary_in_unit_path)):
            with self.subTest(name=name):
                self.setUp()
                cfg = self.config()
                digest = self.plan(cfg)
                undo = change()
                try:
                    d = driver.Driver(self.config(), self.tools, out=self.out, err=self.err, now=lambda: FIXED)
                    self.assertEqual(d.run(digest), driver.EXIT_INPUTS)
                finally:
                    undo()
                self.assertIn("changed since the plan", self.err.getvalue())


class FakeStat:
    def __init__(self, uid=0, mode=0o104511, ino=7, mtime=1_000_000_000, dev=1, gid=0, size=1234):
        self.st_uid, self.st_mode, self.st_ino, self.st_mtime_ns = uid, mode, ino, mtime
        self.st_dev, self.st_gid, self.st_size = dev, gid, size


class UnreadableTools(Harness):
    """A setuid wrapper (NixOS /run/wrappers/bin/sudo, mode 4511) cannot be read, so it cannot be hashed: it is bound
    by its file attributes, only when it and every directory on its resolved path are root-owned and not writable by
    group or others. Tests do not run as root: the unreadable file and its root ownership are stand-ins."""

    def unreadable(self, file_stat=None, directory_stat=None):
        sudo = os.path.realpath(self.sbin / "sudo")
        real_hash = driver.sha256_file
        stats = {"file": file_stat or FakeStat(), "dir": directory_stat or (lambda path: FakeStat(mode=0o40755))}

        def sha(path):
            if os.path.realpath(path) == sudo:
                raise PermissionError(13, "Permission denied")
            return real_hash(path)

        def status(path):
            if os.path.realpath(path) == sudo:
                return stats["file"]
            return stats["dir"](path)
        patches = [mock.patch.object(driver, "sha256_file", side_effect=sha),
                   mock.patch.object(driver, "file_status", side_effect=status)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return stats

    def test_root_owned_unreadable_tool_is_bound_by_its_attributes(self):
        self.unreadable()
        tool = driver.resolve_tool(str(self.sbin / "sudo"), str(self.tmp / "store"))
        self.assertNotIn("sha256", tool)
        self.assertEqual(tool["attributes"], {"device": 1, "inode": 7, "mode": oct(0o104511), "uid": 0, "gid": 0,
                                              "size": 1234, "mtimeNs": 1_000_000_000})
        line = driver.tool_line("sudo", tool)
        self.assertIn("bound by its FILE ATTRIBUTES, not its content", line)
        self.assertIn("cannot be read", line)
        text = driver.render_plan(driver.make_plan(self.config(), self.tools, FIXED), "f" * 64)
        self.assertIn(f"sudo: {os.path.realpath(self.sbin / 'sudo')} bound by its FILE ATTRIBUTES", text)

    def test_a_changed_inode_or_mtime_between_plan_and_run_refuses(self):
        for field, value in (("st_ino", 8), ("st_mtime_ns", 2_000_000_000), ("st_mode", 0o100511)):
            with self.subTest(field=field):
                self.setUp()
                stats = self.unreadable()
                cfg = self.config()
                digest = self.plan(cfg)
                setattr(stats["file"], field, value)
                d = driver.Driver(self.config(), self.tools, out=self.out, err=self.err, now=lambda: FIXED)
                self.assertEqual(d.run(digest), driver.EXIT_INPUTS)
                self.assertIn("changed since the plan", self.err.getvalue())

    def test_a_group_writable_directory_on_the_path_refuses(self):
        sbin = os.path.realpath(self.sbin)
        self.unreadable(directory_stat=lambda path: FakeStat(mode=0o40775 if os.path.realpath(path) == sbin else 0o40755))
        with self.assertRaises(driver.Refused) as caught:
            driver.resolve_tool(str(self.sbin / "sudo"), str(self.tmp / "store"))
        self.assertIn(f"the directory {sbin} on its resolved path", str(caught.exception))

    def test_a_bad_grandparent_or_world_writable_directory_refuses(self):
        for which, mode in (("grandparent", 0o40755), ("grandparent", 0o40757), ("parent", 0o40757)):
            with self.subTest(directory=which, mode=oct(mode)):
                self.setUp()
                sbin = Path(os.path.realpath(self.sbin))
                bad = sbin.parent if which == "grandparent" else sbin
                uid = 1000 if mode == 0o40755 else 0
                self.unreadable(directory_stat=lambda path, bad=bad, mode=mode, uid=uid:
                                FakeStat(uid=uid, mode=mode) if Path(os.path.realpath(path)) == bad else FakeStat(mode=0o40755))
                with self.assertRaises(driver.Refused) as caught:
                    driver.resolve_tool(str(self.sbin / "sudo"), str(self.tmp / "store"))
                self.assertIn(f"the directory {bad} on its resolved path", str(caught.exception))

    def test_a_world_writable_unreadable_file_refuses(self):
        self.unreadable(file_stat=FakeStat(mode=0o104517))
        with self.assertRaises(driver.Refused):
            driver.resolve_tool(str(self.sbin / "sudo"), str(self.tmp / "store"))

    def test_only_permission_denied_selects_the_attribute_form(self):
        sudo = os.path.realpath(self.sbin / "sudo")

        def missing(path):
            raise FileNotFoundError(2, "gone")
        with mock.patch.object(driver, "sha256_file", side_effect=missing), \
                mock.patch.object(driver, "file_status", return_value=FakeStat()):
            with self.assertRaises(FileNotFoundError):
                driver.resolve_tool(sudo, str(self.tmp / "store"))

    def test_a_changed_binding_is_named_in_the_refusal(self):
        stats = self.unreadable()
        digest = self.plan(self.config())
        stats["file"].st_ino = 99
        d = driver.Driver(self.config(), self.tools, out=self.out, err=self.err, now=lambda: FIXED)
        self.assertEqual(d.run(digest), driver.EXIT_INPUTS)
        self.assertIn("tools whose binding changed: sudo (attributes.inode)", self.err.getvalue())
        self.assertIn("make and approve the plan again", self.err.getvalue())

    def test_a_directory_owned_by_another_user_refuses(self):
        self.unreadable(directory_stat=lambda path: FakeStat(uid=1000, mode=0o40755))
        with self.assertRaises(driver.Refused):
            driver.resolve_tool(str(self.sbin / "sudo"), str(self.tmp / "store"))

    def test_an_unreadable_file_not_owned_by_root_or_group_writable_refuses(self):
        for stat_value in (FakeStat(uid=1000), FakeStat(mode=0o104531)):
            with self.subTest(mode=oct(stat_value.st_mode), uid=stat_value.st_uid):
                self.setUp()
                self.unreadable(file_stat=stat_value)
                with self.assertRaises(driver.Refused) as caught:
                    driver.resolve_tool(str(self.sbin / "sudo"), str(self.tmp / "store"))
                self.assertIn("cannot be read", str(caught.exception))
                self.assertIn(str(self.sbin / "sudo"), str(caught.exception))

    def test_a_readable_tool_is_still_hashed(self):
        tool = driver.resolve_tool(str(self.sbin / "sudo"), str(self.tmp / "store"))
        self.assertEqual(tool["sha256"], driver.sha256_file(os.path.realpath(self.sbin / "sudo")))
        self.assertNotIn("attributes", tool)


class UserManager(Harness):
    """`systemctl --user` needs XDG_RUNTIME_DIR, which the children's bare environment lacked (chain at 48a6819,
    2026-11-28: the plan's idle check refused with "units ... loaded (or systemctl could not tell)")."""

    refused = Refusals.refused

    def test_children_get_the_users_runtime_directory_bound_into_the_plan(self):
        env = self.config().child_env()
        self.assertEqual(env["XDG_RUNTIME_DIR"], f"/run/user/{os.getuid()}")
        plan = driver.make_plan(self.config(), self.tools, FIXED)
        self.assertEqual(plan["inputs"]["childEnvironment"]["XDG_RUNTIME_DIR"], f"/run/user/{os.getuid()}")
        idle = [env for (label, _), env in zip(self.tools.calls, self.tools.envs) if label == "idle-units"]
        self.assertTrue(idle and all(env["XDG_RUNTIME_DIR"] == f"/run/user/{os.getuid()}" for env in idle))

    def test_a_missing_or_foreign_runtime_directory_is_refused_by_name(self):
        for status, text in ((OSError(2, "missing"), "does not exist"),
                             (FakeStat(uid=os.getuid() + 1, mode=0o40700), "is not a private directory owned by this user"),
                             (FakeStat(uid=os.getuid(), mode=0o40755), "is not a private directory owned by this user"),
                             (FakeStat(uid=os.getuid(), mode=0o40750), "is not a private directory owned by this user"),
                             (FakeStat(uid=os.getuid(), mode=0o40705), "is not a private directory owned by this user"),
                             (FakeStat(uid=os.getuid(), mode=0o100600), "is not a private directory owned by this user")):
            with self.subTest(text=text), mock.patch.object(driver, "runtime_dir_status",
                                                            **({"side_effect": status} if isinstance(status, OSError)
                                                               else {"return_value": status})):
                self.refused(f"/run/user/{os.getuid()} " + text)
                self.assertNotIn("XDG_RUNTIME_DIR", self.config().child_env())

    def test_only_the_first_line_of_a_failed_listing_is_quoted_and_capped(self):
        long_line = "Failed " + "x" * 400
        self.tools.overrides["idle-units"] = lambda argv: (1, (long_line + "\nsecond line\n").encode())
        with self.assertRaises(driver.Refused) as caught:
            driver.make_plan(self.config(), self.tools, FIXED)
        message = str(caught.exception)
        self.assertIn(long_line[:200] + ")", message)
        self.assertNotIn(long_line[:201], message)
        self.assertNotIn("second line", message)

    def test_teardown_prints_why_its_unit_check_failed(self):
        d = driver.Driver(self.config(), self.tools, out=self.out, err=self.err, now=lambda: FIXED)
        self.tools.overrides["idle-units"] = lambda argv: (0, b"terrace-cloud-x-foundation-apply.service loaded active running x\n")
        self.assertFalse(d.local_units_clear())
        self.assertIn("builder not idle: system units of a lease are loaded: terrace-cloud-x-foundation-apply.service",
                      self.err.getvalue())

    def test_loaded_units_are_named_and_a_failed_listing_says_so(self):
        self.tools.overrides["idle-units"] = lambda argv: (0, b"terrace-lease-sftp-0123456789abcdef.service loaded active running x\n")
        self.refused(r"builder not idle: system units of a lease are loaded: terrace-lease-sftp-0123456789abcdef\.service$")
        self.tools.overrides["idle-units"] = lambda argv: ((1, b"Failed to connect to user scope bus via local transport\n")
                                                           if "--user" in argv else (0, b""))
        self.refused(r"`systemctl --user list-units` could not tell whether user units of a lease are loaded "
                     r"\(exit 1: Failed to connect to user scope bus via local transport\)")


class Draining(unittest.TestCase):
    def test_a_child_printing_on_sigterm_is_drained_and_reports_its_own_status(self):
        ready = Path(tempfile.mkdtemp()) / "ready"
        script = f"trap 'head -c 300000 /dev/zero; exit 0' TERM; touch {ready}; sleep 60 & wait"
        started = time.monotonic()
        outcome = driver.Runner().run(["/bin/sh", "-c", script], 60, label="t", grace=12,
                                      interrupted=lambda: ready.exists())
        self.assertEqual((outcome.code, outcome.reason, outcome.gone), (0, "interrupted", True))
        self.assertLess(time.monotonic() - started, 8)


class ScriptedGroup:
    """A fake killpg: scripted answers for the probe (signal 0) and for each real signal, on a fake clock."""

    def __init__(self, probe, on_signal=None):
        self.now = 0.0
        self.probe = probe            # callable(now, signals_sent) -> None (alive), or an exception to raise
        self.on_signal = on_signal or (lambda sig: None)
        self.sent = []                # (time, signal)

    def killpg(self, pgid, sig):
        if sig == 0:
            answer = self.probe(self.now, [s for _, s in self.sent])
            if answer is not None:
                raise answer
            return
        self.sent.append((round(self.now, 2), sig))
        answer = self.on_signal(sig)
        if answer is not None:
            raise answer

    def runner(self):
        return driver.Runner(killpg=self.killpg, monotonic=lambda: self.now, sleep=self.advance)

    def advance(self, seconds):
        self.now += seconds


class ExitedChild:
    pid = 4242
    returncode = 0

    def poll(self):
        return 0


EPERM = PermissionError(1, "Operation not permitted")
ESRCH = ProcessLookupError(3, "No such process")


class GroupStop(unittest.TestCase):
    """Runner.stop after the child has exited: probe 1 s, then SIGTERM and 3 s, then SIGKILL and 5 s."""

    def stop(self, group):
        return group.runner().stop(ExitedChild(), 1)

    def test_group_alive_answers(self):
        for answer, expected in ((None, True), (ESRCH, False), (EPERM, None)):
            group = ScriptedGroup(lambda now, sent, answer=answer: answer)
            self.assertIs(group.runner().group_alive(1), expected)

    def test_empty_group_is_gone_without_a_signal(self):
        group = ScriptedGroup(lambda now, sent: ESRCH)
        self.assertTrue(self.stop(group))
        self.assertEqual(group.sent, [])

    def test_permission_denied_probe_is_never_gone_and_the_bound_returns_not_gone(self):
        group = ScriptedGroup(lambda now, sent: EPERM, on_signal=lambda sig: EPERM)
        self.assertFalse(self.stop(group))
        self.assertEqual([sig for _, sig in group.sent], [signal.SIGTERM, signal.SIGKILL])
        self.assertAlmostEqual(group.sent[0][0], 1.0, delta=0.06)   # the 1 s observation stage first
        self.assertAlmostEqual(group.sent[1][0], 4.0, delta=0.11)   # then SIGTERM and 3 s
        self.assertAlmostEqual(group.now, 9.0, delta=0.2)           # then SIGKILL and 5 s, then not gone

    def test_a_live_group_that_never_empties_is_not_gone(self):
        group = ScriptedGroup(lambda now, sent: None)
        self.assertFalse(self.stop(group))
        self.assertEqual([sig for _, sig in group.sent], [signal.SIGTERM, signal.SIGKILL])

    def test_a_group_that_empties_during_observation_gets_no_signal(self):
        group = ScriptedGroup(lambda now, sent: ESRCH if now >= 0.5 else None)
        self.assertTrue(self.stop(group))
        self.assertEqual(group.sent, [])

    def test_a_group_that_empties_after_sigterm(self):
        group = ScriptedGroup(lambda now, sent: ESRCH if signal.SIGTERM in sent and now >= 2 else None)
        self.assertTrue(self.stop(group))
        self.assertEqual([sig for _, sig in group.sent], [signal.SIGTERM])

    def test_a_group_that_empties_only_after_sigkill(self):
        group = ScriptedGroup(lambda now, sent: ESRCH if signal.SIGKILL in sent and now >= 6 else None)
        self.assertTrue(self.stop(group))
        self.assertEqual([sig for _, sig in group.sent], [signal.SIGTERM, signal.SIGKILL])

    def test_permission_denied_that_clears_to_empty_is_gone(self):
        group = ScriptedGroup(lambda now, sent: EPERM if now < 0.5 else ESRCH)
        self.assertTrue(self.stop(group))

    def test_permission_denied_then_live_is_not_gone(self):
        group = ScriptedGroup(lambda now, sent: EPERM if now < 0.5 else None)
        self.assertFalse(self.stop(group))

    def test_no_such_group_at_the_signal_step_means_gone(self):
        group = ScriptedGroup(lambda now, sent: None, on_signal=lambda sig: ESRCH)
        self.assertTrue(self.stop(group))
        self.assertEqual([sig for _, sig in group.sent], [signal.SIGTERM])


class DirectoryIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.store = self.tmp / "store"
        self.store.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for name in ("a", "b"):
            (self.bin / name).write_text("12345")
            os.utime(self.bin / name, ns=(10 ** 18, 10 ** 18))
        (self.bin / "tool").symlink_to(self.bin / "a")

    def identity(self):
        return driver.directory_identity(str(self.bin), str(self.store))

    def assert_changes(self, change):
        before = self.identity()
        change()
        self.assertNotEqual(self.identity(), before)

    def test_unchanged_directory_is_stable(self):
        self.assertEqual(self.identity(), self.identity())

    def test_a_re_pointed_link_changes_it(self):
        def repoint():  # same name, same size, same mtime: only the target differs
            (self.bin / "tool").unlink()
            (self.bin / "tool").symlink_to(self.bin / "b")
        self.assert_changes(repoint)

    def test_a_size_change_changes_it(self):
        def grow():
            (self.bin / "a").write_text("123456")
            os.utime(self.bin / "a", ns=(10 ** 18, 10 ** 18))
        self.assert_changes(grow)

    def test_an_mtime_change_changes_it(self):
        self.assert_changes(lambda: os.utime(self.bin / "a", ns=(10 ** 18, 10 ** 18 + 1)))

    def test_a_rename_changes_it(self):
        def rename():  # the link keeps its target, size and mtime; only its name differs
            (self.bin / "tool").rename(self.bin / "tool2")
        self.assert_changes(rename)

    def test_a_store_directory_is_its_real_path(self):
        first, second = self.store / ("a" * 32 + "-path"), self.store / ("b" * 32 + "-path")
        for directory in (first, second):
            (directory / "bin").mkdir(parents=True)
        link = self.tmp / "profile"
        link.symlink_to(first / "bin")
        before = driver.directory_identity(str(link), str(self.store))
        self.assertEqual(before, {"real": os.path.realpath(first / "bin")})
        link.unlink()
        link.symlink_to(second / "bin")  # a profile switch
        self.assertEqual(driver.directory_identity(str(link), str(self.store)),
                         {"real": os.path.realpath(second / "bin")})


class LiveChild:
    """A child that never ends: poll() stays None whatever is sent."""
    pid = 4343
    returncode = None

    def poll(self):
        return None


class ChildThatSurvives(unittest.TestCase):
    def test_a_child_alive_after_sigterm_and_sigkill_is_not_gone(self):
        group = ScriptedGroup(lambda now, sent: None)
        self.assertFalse(group.runner().stop(LiveChild(), 30))
        self.assertEqual(group.sent, [(0.0, signal.SIGTERM), (30.0, signal.SIGKILL)])
        self.assertAlmostEqual(group.now, 40.0, delta=0.2)

    def test_through_run_the_surviving_child_is_a_leftover(self):
        started = time.monotonic()

        def killpg(pgid, sig):
            if sig == signal.SIGKILL:
                return  # the kill never lands, as for a child in uninterruptible sleep
            os.killpg(pgid, sig)
        runner = driver.Runner(killpg=killpg, monotonic=lambda: (time.monotonic() - started) * 50)
        ready = Path(tempfile.mkdtemp()) / "ready"
        outcome = runner.run(["/bin/sh", "-c", f"trap '' TERM; touch {ready}; sleep 30"], 30, label="t", grace=5,
                             interrupted=lambda: ready.exists())
        try:
            self.assertFalse(outcome.gone)
            self.assertEqual(len(runner.leftovers), 1)
            self.assertIsNone(runner.leftovers[0].poll())
        finally:
            for process in runner.leftovers:  # the test's own clean-up: really kill it now
                os.killpg(process.pid, signal.SIGKILL)
        self.assertLess(time.monotonic() - started, 10)
        self.assertTrue(runner.settle(10))


class StorePrefix(unittest.TestCase):
    def test_a_sibling_that_only_starts_with_the_store_path_is_not_store(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        store, sibling = tmp / "store", tmp / "store-evil"
        for directory in (store, sibling):
            directory.mkdir()
        (sibling / "tool").write_text("#!/bin/sh\n")
        (sibling / "tool").chmod(0o755)
        self.assertIn("entries", driver.directory_identity(str(sibling), str(store)))
        self.assertIn("sha256", driver.resolve_tool(str(sibling / "tool"), str(store)))


class RealRunner(unittest.TestCase):
    def test_bound_stops_the_child(self):
        started = time.monotonic()
        outcome = driver.Runner().run(["/bin/sh", "-c", "sleep 30"], 0.3, label="t", grace=1)
        self.assertEqual((outcome.reason, outcome.gone), ("bound", True))
        self.assertLess(time.monotonic() - started, 10)

    def test_interrupt_flag_stops_the_child_group(self):
        pid_file = Path(tempfile.mkdtemp()) / "pid"
        flag = {"set": False}
        threading.Timer(0.4, lambda: flag.update(set=True)).start()
        outcome = driver.Runner().run(["/bin/sh", "-c", f"sleep 30 & echo $! > {pid_file}; wait"], 20, label="t",
                                      grace=2, interrupted=lambda: flag["set"])
        self.assertEqual((outcome.reason, outcome.gone), ("interrupted", True))
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)

    def test_finished_child_with_a_grandchild_holding_the_pipe(self):
        started = time.monotonic()
        outcome = driver.Runner().run(["/bin/sh", "-c", "sleep 30 & echo done; exit 0"], 20, label="t", grace=1)
        self.assertEqual((outcome.code, outcome.reason, outcome.gone), (0, None, True))
        self.assertIn(b"done", outcome.output)
        self.assertLess(time.monotonic() - started, 8)

    def test_output_is_capped_while_reading(self):
        outcome = driver.Runner().run(["/bin/sh", "-c", "head -c 3000000 /dev/zero"], 20, label="t")
        self.assertEqual(outcome.code, 0)
        self.assertLessEqual(len(outcome.output), driver.OUTPUT_LIMIT)

    def test_exit_status_and_signal_deaths(self):
        self.assertEqual(tuple(driver.Runner().run(["/bin/sh", "-c", "echo hi; exit 3"], 5, label="t")), (3, b"hi\n"))
        self.assertEqual(driver.Runner().run(["/bin/sh", "-c", "kill -9 $$"], 5, label="t").code, -9)

    def test_a_child_that_cannot_be_signalled_is_not_called_gone(self):
        def denied(pgid, sig):
            if sig:
                raise PermissionError(1, "Operation not permitted")
            return os.killpg(pgid, sig)
        runner = driver.Runner(killpg=denied)
        outcome = runner.run(["/bin/sh", "-c", "sleep 2"], 0.3, label="t", grace=0.2)
        self.assertFalse(outcome.gone)
        self.assertTrue(runner.leftovers)
        self.assertTrue(runner.settle(10))

    def test_child_environment_is_exactly_what_is_passed(self):
        outcome = driver.Runner().run(["/usr/bin/env"], 5, label="t", env={"PATH": "/usr/bin:/bin", "TZ": "UTC"})
        self.assertEqual(sorted(outcome.output.decode().split()), ["PATH=/usr/bin:/bin", "TZ=UTC"])

    def test_manifest_is_stable_and_sensitive(self):
        root = Path(tempfile.mkdtemp())
        (root / "a").mkdir()
        (root / "a/f").write_text("1")
        (root / "l").symlink_to("a/f")
        first = driver.tree_manifest(root)
        self.assertEqual(first, driver.tree_manifest(root))
        (root / "a/f").chmod(0o755)
        self.assertNotEqual(first, driver.tree_manifest(root))
        self.assertEqual(subprocess.run([sys.executable, "-B", str(Path(driver.__file__)), "manifest", str(root)],
                                        capture_output=True, text=True, check=True).stdout.strip(),
                         driver.tree_manifest(root))


if __name__ == "__main__":
    unittest.main()
