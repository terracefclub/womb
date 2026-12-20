"""Test the four host stages and private-stdin transport without credentials or network."""

import base64
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace

import rehearsal_pair_hosts_secrets as secrets
from rehearsal_lease_driver import Outcome
from test_rehearsal_pair_hold import RUN, pair


RECIPIENT = "age1" + "q" * 58


class FakeNativeTool:
    """Model the native store and keep exact calls available to inspect."""

    def __init__(self, tool):
        self.tool = tool
        self.calls = []
        self.key_created = 0
        self.values = {}
        self.non_tmpfs = False

    def run(self, argv, timeout, *, label, cwd, env, grace, interrupted):
        self.calls.append(argv)
        assert label == "prepare disposable host secrets" and timeout > 0
        if argv[0] == "stat":
            return Outcome(0, b"apfs\n" if self.non_tmpfs else b"tmpfs\n")
        assert env["TERRACE_SECRETS_SCRATCH"] == env["HOME"]
        store = Path(env["TERRACE_SECRETS_STORE"])
        if argv[0] == str(self.tool):
            args = argv[1:]
        elif argv[3:5] == ["-c", secrets.APP_USERS_STDIN]:
            assert argv[6] == str(self.tool)
            args = argv[7:]
            assert args == ["set", "app", "rehearsal/users-json", "--rehearsal"]
        else:
            assert argv[3:5] == ["-c", secrets.PRIVATE_STDIN]
            assert secrets.file_sha(Path(argv[5]), 65536) == argv[6]
            assert argv[8] == str(self.tool)
            args = argv[9:]
        if args[:2] == ["escrow", "create"]:
            self.write(Path(args[2]), "synthetic escrow fixture")
            self.write(store / "escrow.recipient", RECIPIENT + "\n")
            return Outcome(0, b"")
        assert env["TERRACE_ESCROW_RECIPIENT"] == RECIPIENT
        assert Path(env["SOPS_AGE_KEY_FILE"]) == cwd / secrets.ESCROW
        if args[:2] == ["host", "create"]:
            role = args[2]
            role_dir = store / "hosts" / role
            stage = Path(args[args.index("--stage") + 1])
            stage.mkdir(mode=0o700)
            role_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.key_created += 1
            encoded = base64.b64encode(secrets.rescue.KEY_PREFIX + bytes([self.key_created]) * 32).decode("ascii")
            public = f"ssh-ed25519 {encoded} fixture\n"
            self.write(stage / "ssh_host_ed25519_key", "synthetic fixture key")
            self.write(stage / "ssh_host_ed25519_key.pub", public)
            self.write(role_dir / "ssh_host_ed25519_key.pub", public)
            self.write(role_dir / "role", role + "\n")
            self.write(role_dir / "features", "\n")
            self.write(role_dir / "recipient", RECIPIENT + "\n")
            if "--replace" in args:
                original = cwd / "production-pair-original-secrets" / "hosts" / role
                assert secrets.file_sha(role_dir / "secrets.sops.json") == secrets.file_sha(original / "secrets.sops.json")
        else:
            role = args[1]
            role_dir = store / "hosts" / role
            ciphertext = role_dir / "secrets.sops.json"
            action = args[0]
            if action == "generate":
                assert "--original" not in args and not ciphertext.exists()
                self.write(ciphertext, "original encrypted fixture " + role)
            elif action == "set":
                self.values[role, args[2]] = argv[6]
            elif action == "rekey":
                self.write(ciphertext, "replacement encrypted fixture " + role)
                self.write(role_dir / "replacement", "replacement\n")
            else:
                assert action == "check" and ciphertext.exists()
        return Outcome(0, b"")

    @staticmethod
    def write(path, value):
        path.write_text(value)
        path.chmod(0o600)


class SecretsTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.run = self.root / RUN
        self.scratch = self.root / "scratch"
        self.run.mkdir(mode=0o700)
        self.scratch.mkdir(mode=0o700)
        self.tool = self.root / "terrace-secrets"
        self.tool.touch(mode=0o700)
        self.runner = FakeNativeTool(self.tool)
        self.inputs = self.root / "inputs.json"
        roles = {}
        for role in pair.lease.ROLES:
            roles[role] = {}
            for name in secrets.INPUTS:
                path = self.root / f"{role}-{name.replace('/', '_')}"
                self.runner.write(path, f"synthetic {role} {name}")
                roles[role][name] = str(path)
        pair.lease.write_private(self.inputs, {"schema": 1, "roles": roles})
        self.approved = secrets.file_sha(self.inputs)
        self.transfers = []

    def prepare(self):
        return secrets.prepare(self.run, self.scratch, self.tool, self.inputs, self.approved, self.runner)

    def stage(self):
        return secrets.PairHostSecrets(self.run, self.prepare(),
                                       lambda call, endpoint, path, digest: self.transfers.append((path, digest)))

    def test_generates_two_original_stores_and_two_rekeys_with_fresh_keys(self):
        stage = self.stage()
        records = stage.stages()
        self.assertEqual(set(records), set(secrets.PHASE_HOSTS))
        self.assertEqual(len({secrets.read_public(record.public) for record in records.values()}), 4)
        self.assertEqual(len(self.runner.values), 9)
        self.assertEqual(len({record.ciphertext_sha256 for record in records.values()}), 4)
        self.assertTrue(all(record.stage.parent == self.scratch / RUN for record in records.values()))
        self.assertRaises(pair.Refused, self.prepare)

    def test_private_scope_rejects_wrong_approval_before_timing_or_mutations(self):
        self.approved = "a" * 64
        with self.assertRaises(pair.Refused):
            self.prepare()
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(list(self.run.iterdir()), [])

    def test_refuses_stage_outside_tmpfs_before_native_secrets(self):
        self.runner.non_tmpfs = True
        with self.assertRaises(pair.Refused):
            self.prepare()
        self.assertEqual(len(self.runner.calls), 1)
        self.assertEqual(list(self.run.iterdir()), [])

    def test_delivers_only_the_approved_envelope_to_matching_installed_pin(self):
        stage = self.stage()
        for phase, role in secrets.PHASE_HOSTS:
            staged = stage.stages()[phase, role]
            pin = self.run / f"{phase}-{role}-known-hosts"
            parts = staged.public.read_text().split()
            self.runner.write(pin, f"127.0.0.1 {parts[0]} {parts[1]}\n")
            endpoint = SimpleNamespace(host=pair.Host(phase, role, 10, 11), address="127.0.0.1", pin=pin)
            step = "seed-and-check" if phase == "original" else f"restore-{role}"
            call = SimpleNamespace(directory=self.run, plan=SimpleNamespace(run=RUN), step=step, interrupted=lambda: False)
            stage.deploy_secrets(call, endpoint)
            self.assertEqual(self.transfers[-1], (staged.ciphertext, staged.ciphertext_sha256))
            staged.ciphertext.write_text("changed ciphertext")
            with self.assertRaises(pair.Refused):
                stage.deploy_secrets(call, endpoint)
            staged.ciphertext.write_text(f"{phase} encrypted fixture {role}")
        self.assertEqual(len(self.transfers), 4)

    def test_pin_mismatch_never_opens_input(self):
        stage = self.stage()
        pin = self.run / "fake-known-hosts"
        public = stage.stages()["replacement", "app"].public.read_text().split()
        self.runner.write(pin, f"127.0.0.1 {public[0]} {public[1]}\n")
        endpoint = SimpleNamespace(host=pair.Host("original", "app", 10, 11), address="127.0.0.1", pin=pin)
        call = SimpleNamespace(directory=self.run, plan=SimpleNamespace(run=RUN), step="seed-and-check",
                               interrupted=lambda: False)
        with self.assertRaises(pair.Refused):
            stage.deploy_secrets(call, endpoint)
        self.assertEqual(self.transfers, [])

    def test_private_stdin_uses_file_bytes_checks_digest_and_refuses_symlinks(self):
        source = self.root / "private"
        self.runner.write(source, "synthetic input")
        argv = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
        digest = secrets.file_sha(source)
        child = subprocess.run(secrets.private_stdin(argv, source, digest), capture_output=True, check=True)
        self.assertEqual(child.stdout, b"synthetic input")
        link = self.root / "linked"
        link.symlink_to(source)
        for path, expected in ((link, digest), (source, "e" * 64)):
            result = subprocess.run(secrets.private_stdin(argv, path, expected), capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, b"")


if __name__ == "__main__":
    unittest.main()
