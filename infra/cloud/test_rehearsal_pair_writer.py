"""Offline tests for the production pair writer and its independent approvals."""

from dataclasses import asdict, replace
import hashlib
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_pair_writer as writer
import rehearsal_production_pair as pair
from rehearsal_pair_install import lease_host_steps
from rehearsal_production_provider import ProductionProvider
from test_rehearsal_pair_install import PairFixture, in_store
from test_rehearsal_production_pair import RUN, file_hash, inventory
from test_rehearsal_production_provider import FullAdapter


class WriterRunner:
    """Pass exact dispatch argv to a fresh writer with synthetic systemd."""

    def __init__(self, fixture):
        self.fixture = fixture
        self.calls = []
        self.units = []
        self.lose_ack = None

    def identity(self, run, phase, action, *, user):
        unit = f"terrace-cloud-{run}-{phase}-{action}.service"
        assert user == self.fixture.writer.config.user and "--unit=" + unit in self.calls[-1]
        self.units.append(unit)
        return unit

    def run(self, argv, seconds, *, label, cwd, env, grace, interrupted):
        self.calls.append(argv)
        executable, *arguments = argv[argv.index("--") + 1:]
        flags = list(driver.PYTHON_FLAGS)
        assert executable == self.fixture.writer.config.python and arguments[:len(flags)] == flags
        script, source, pin, phase, action, deadline, *approval = arguments[len(flags):]
        assert Path(script) == self.fixture.writer.config.source / "infra/cloud/rehearsal_pair_writer.py"
        assert cwd == self.fixture.directory and 0 < seconds <= 240 and grace == 5
        assert label in ("create-original", "create-replacement")
        assert env == self.fixture.writer.config.child_env()
        child = writer.PairWriter(source, pin, self)
        try:
            child._child(phase, action, float(deadline), next(iter(approval), None), interrupted)
        except (lease.Rejected, OSError):
            return driver.Outcome(1, b"synthetic writer refused")
        return driver.Outcome(int(self.lose_ack == (phase, action)), b"")


class WriterFixture(FullAdapter):
    def __init__(self, root, ssh_keygen, fault=None):
        super().__init__(root, fault)
        self.approvals = root / "authority"
        self.approvals.mkdir(mode=0o700)
        self.key = root / "independent-reviewer"
        self.ssh_keygen = ssh_keygen
        self.keygen("-t", "ed25519", "-N", "", "-f", str(self.key))
        fixture_root = root / "install-fixture"
        fixture_root.mkdir()
        install = PairFixture(fixture_root)
        cfg = replace(install.config, run_directory=self.directory, credential_file=self.directory / "token",
                      python=sys.executable, ssh=ssh_keygen, ssh_keygen=ssh_keygen, sudo=ssh_keygen,
                      child_path=str(Path(ssh_keygen).parent), unit_path=str(Path(ssh_keygen).parent))
        code = Path(lease.__file__).read_bytes()
        src_lease = cfg.source / "infra/cloud/rehearsal_lease.py"
        src_lease.parent.mkdir(parents=True)
        src_lease.write_bytes(code)
        local_lease = self.directory / "rehearsal_lease.py"
        local_lease.write_bytes(code)
        local_lease.chmod(0o600)
        key_name = lease_host_steps.OPERATOR_KEY + ".pub"
        shutil.copyfile(install.path / key_name, self.directory / key_name)
        cfg.credential_file.write_bytes(b"synthetic-writer-token-12345\n")
        cfg.credential_file.chmod(0o600)
        digest = hashlib.sha256(cfg.credential_file.read_bytes().strip()).hexdigest()
        self.api.credential_sha256 = self.manifest["credentialSha256"] = digest

        cfg.manifest_sha256 = driver.tree_manifest(cfg.source)
        inputs = writer.PairInstaller(cfg, install.targets, None).production_inputs_sha256()
        self.plan = replace(self.plan, adapter_sha256=cfg.manifest_sha256, production_inputs_sha256=inputs)
        settings = {
            "schema": 1, "plan": asdict(self.plan), "approved_sha256": self.plan.approval_sha256(),
            "credential_sha256": digest, "pulumi_binary": ssh_keygen,
            "approval_public_key": self.key.with_suffix(".pub").read_text().strip(),
            "config": {name: str(getattr(cfg, name)) for name in writer.DRIVER_KEYS},
            "targets": {
                f"{phase}-{role}": {name: str(value) if isinstance(value, Path) else value
                                    for name, value in asdict(target).items()}
                for (phase, role), target in install.targets.items()
            },
        }
        self.config_path = self.approvals / "config.json"
        lease.write_private(self.config_path, settings)
        self.runner = WriterRunner(self)
        self.writer = writer.PairWriter(self.config_path, file_hash(self.config_path), self.runner)
        self.provider = self.production_provider(
            self.writer.authority(lambda: self.armed, self.api.inventory), self.api,
        )
        self.sessions = []
        self.expiry_checks = []

    def production_provider(self, authority, api):
        return ProductionProvider(authority, api, now=lambda: self.at,
                                  now_ns=lambda: self.at * 10**9, cleanup_delay=0)

    def api_session(self, directory, credential_file, credential_sha256, **kwargs):
        assert directory == self.directory and credential_file == self.writer.config.credential_file
        assert credential_sha256 == self.api.credential_sha256
        self.sessions.append(kwargs["deadline"])
        return self.api

    def timer_ready(self, directory, manifest, credential):
        assert directory == self.directory and manifest == self.manifest
        assert credential == self.writer.config.credential_file and self.armed
        self.expiry_checks.append(True)

    def keygen(self, *argv):
        subprocess.run([self.ssh_keygen, *argv], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=5, check=True)

    def sign(self, phase, sha, *, sign_phase=None, key=None):
        message = self.key.parent / f"{phase}.message"
        message.write_bytes(writer.approval_message(self.plan, sign_phase or phase, sha))
        self.keygen("-Y", "sign", "-f", str(key or self.key), "-n", writer.APPROVAL_NAMESPACE, str(message))
        signature = self.approvals / f"{phase}-approval.sig"
        message.with_suffix(".message.sig").replace(signature)
        signature.chmod(0o600)

    def create_phase(self, call, phase):
        review = self.writer.preview(call, phase)
        if phase != "foundation" or self.fault != "missing-approval":
            self.sign(phase, review, sign_phase="replacement" if self.fault == "wrong-phase" else None)
        return self.writer.apply(call, phase, review)

    def _op_create(self, call, phase):
        if phase == "original":
            foundation = {"run": RUN, "phase": "foundation", "sshPublicKey": self.operator,
                          "sshCidrs": ["192.0.2.4/32"]}
            lease.write_private(self.directory / "foundation-input.json", foundation)
            ids = self.create_phase(call, "foundation")
            base = {"run": RUN, "sshKeyId": ids["ssh_keys"][0], "firewallId": ids["firewalls"][0],
                    "location": "nbg1", "image": "debian-13", "appType": "cpx42", "relayType": "cpx22"}
        else:
            base = pair.private_json(self.directory, "original-input.json")
        lease.write_private(self.directory / f"{phase}-input.json", self.phase_input(phase, base))
        return self.create_phase(call, phase)

    def _op_preflight(self, call):
        approved = super()._op_preflight(call)
        return replace(approved, inventory=self.writer.preflight_inventory(call))

    def execute(self):
        with (patch.object(writer.transport, "ProviderTransport", side_effect=self.api_session),
              patch.object(writer.guard, "verify_writer_identity", side_effect=self.runner.identity),
              patch.object(writer.guard.timer, "check_ready", side_effect=self.timer_ready),
              patch.object(writer, "ProductionProvider", side_effect=self.production_provider)):
            state = pair.Workflow(self.directory, self.plan, self, now=lambda: self.at)
            return state.run(self.writer.approved_sha256)


class WriterTests(unittest.TestCase):
    def fixture(self, fault=None):
        ssh_keygen = shutil.which("ssh-keygen")
        self.assertIsNotNone(ssh_keygen, "the shell must supply OpenSSH signature tooling")
        self.enterContext(in_store())
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return WriterFixture(Path(directory.name).resolve(), ssh_keygen, fault)

    def test_signed_foundation_original_and_replacement_with_cleanup(self):
        fixture = self.fixture()
        result = fixture.execute()
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual(len(fixture.sessions), 7)
        self.assertGreater(len(fixture.expiry_checks), 6)
        self.assertEqual(len(fixture.runner.calls), 6)
        self.assertEqual(len(set(fixture.runner.units)), 6)
        self.assertEqual(fixture.api.inventory(), inventory())
        self.assertFalse(fixture.armed)

    def test_missing_signature_never_dispatches_an_apply(self):
        fixture = self.fixture("missing-approval")
        result = fixture.execute()
        self.assertEqual((result["status"], result["failedStep"]), ("failed", "create-original"), result)
        self.assertEqual(len(fixture.runner.calls), 1)
        self.assertFalse((fixture.directory / "foundation-dispatched.json").exists())
        self.assertEqual(fixture.api.inventory(), inventory())

    def test_signature_for_other_phase_never_dispatches_an_apply(self):
        fixture = self.fixture("wrong-phase")
        result = fixture.execute()
        self.assertEqual((result["status"], result["failedStep"]), ("failed", "create-original"), result)
        self.assertEqual(len(fixture.runner.calls), 1)

    def test_different_signing_key_and_changed_review_are_rejected(self):
        fixture = self.fixture()
        other = fixture.key.parent / "unapproved-key"
        fixture.keygen("-t", "ed25519", "-N", "", "-f", str(other))
        stage = fixture.directory / "foundation"
        stage.mkdir(mode=0o700)
        review = stage / "review.json"
        lease.write_private(review, {"example": True})
        digest = file_hash(review)
        fixture.sign("foundation", digest, key=other)
        with self.assertRaisesRegex(pair.Refused, "signature rejected"):
            fixture.writer._verified_approval("foundation", digest, time.monotonic() + 10)
        with self.assertRaisesRegex(pair.Refused, "preview bytes differ"):
            fixture.writer._verified_approval("foundation", "f" * 64, time.monotonic() + 10)

    def test_unresolved_apply_stops_replacement_and_keeps_expiry_armed(self):
        fixture = self.fixture("lost-original")
        result = fixture.execute()
        self.assertEqual((result["status"], result["failedStep"]), ("teardown-unverified", "create-original"), result)
        self.assertTrue(fixture.armed)
        self.assertTrue((fixture.directory / "original-dispatched.json").is_file())
        self.assertFalse((fixture.directory / "replacement-input.json").exists())
        self.assertEqual(fixture.api.inventory(), inventory())

    def test_lost_local_ack_is_a_failure_even_with_success_receipt(self):
        fixture = self.fixture()
        fixture.runner.lose_ack = ("foundation", "apply")
        result = fixture.execute()
        self.assertEqual((result["status"], result["failedStep"]), ("failed", "create-original"), result)
        self.assertTrue(fixture.writer._receipt("foundation", "apply").exists())
        self.assertFalse((fixture.directory / "original-input.json").exists())
        self.assertEqual(fixture.api.inventory(), inventory())

    def test_config_pin_drift_refuses_before_provider_activity(self):
        fixture = self.fixture()
        with fixture.config_path.open("a", encoding="ascii") as stream:
            stream.write(" ")
        with self.assertRaisesRegex(pair.Refused, "configuration pin rejected"):
            writer.PairWriter(fixture.config_path, fixture.writer.config_sha256, fixture.runner)
        self.assertEqual(fixture.runner.calls, [])
        self.assertEqual(fixture.sessions, [])

    def test_preflight_latency_budget_is_not_extended(self):
        fixture = self.fixture()
        now = time.monotonic()
        bound = pair.BOUNDS["preflight"]
        clock = [now]
        call = pair.Call(fixture.plan, fixture.directory, "preflight", bound, lambda: False,
                         now + bound, lambda: clock[0])

        class TooSlow:
            def inventory(self):
                clock[0] = now + writer.PRELAUNCH_ALLOWANCE
                return inventory()

        with patch.object(fixture.writer, "transport", return_value=TooSlow()) as session:
            with self.assertRaisesRegex(pair.Refused, "latency or inventory"):
                fixture.writer.preflight_inventory(call)
        self.assertEqual(session.call_args.args[0], now + writer.PRELAUNCH_ALLOWANCE)


if __name__ == "__main__":
    unittest.main()
