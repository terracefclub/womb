"""Local synthetic validation for pair input preparation and creator staging."""

import hashlib
from pathlib import Path
import re
import shutil
import ssl
import tempfile
import unittest
from unittest.mock import patch

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_pair_inputs as inputs


PAIR = "a" * 32
STORAGE = "b" * 32


@unittest.skipUnless(shutil.which("nix"), "requires real Nix key generation")
class InputTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.private = self.root / "run"
        self.private.mkdir(mode=0o700)
        self.source = self.root / "archive"
        self.source.mkdir()
        project = self.source / "infra/cloud/rehearsal-create"
        project.mkdir(parents=True)
        source = Path(__file__).resolve().parent
        for name in (*apply.PARENT_FILES, "rehearsal_lease.py"):
            shutil.copyfile(source / name, project.parent / name)
        for name in apply.PROJECT_FILES:
            shutil.copyfile(source / "rehearsal-create" / name, project / name)
        self.scratch = self.root / "scratch"
        self.scratch.mkdir(mode=0o700)
        self.website = self.root / "website"
        self.website.mkdir()
        available = {}
        for artifact in ("web", "cms", "kexec"):
            path = self.root / artifact
            path.write_text("synthetic archive")
            available[artifact] = str(path)
        for index, role in enumerate(lease.ROLES, 1):
            path = self.private / f"{role}.password"
            path.write_bytes(str(index).encode() * 64 + b"\n")
            path.chmod(0o600)
        self.openssl = Path(shutil.which("openssl")).resolve()
        self.ssh = Path(shutil.which("ssh-keygen")).resolve()
        nix = Path(shutil.which("nix")).resolve()
        self.spec = {"source": str(self.source), "source_sha256": driver.tree_manifest(self.source),
                     "revision": "d" * 40, "scratch": str(self.scratch),
                     "credential_file": str(self.private / "future-token"), "web_archive": available["web"],
                     "cms_archive": available["cms"], "tfc_source": str(self.website),
                     "kexec_archive": available["kexec"], "kexec_sha256": "d" * 64,
                     "app_disk_gb": 80, "relay_disk_gb": 40, "nix": str(nix),
                     "sudo": "/run/wrappers/bin/sudo", "storage_run": STORAGE}

    def prepare(self):
        return inputs.prepare_inputs(self.private, PAIR, self.spec, driver.Runner(), openssl=self.openssl,
                                     ssh_keygen=self.ssh)

    def test_real_tls_and_key_preparation_from_private_password_files(self):
        prepared = self.prepare()
        receipt = self.private / inputs.RECEIPT
        self.assertEqual(inputs.load_prepared_inputs(self.private, inputs.sha_private(receipt)), prepared)
        with self.assertRaisesRegex(inputs.pair.Refused, "reviewed digest"):
            inputs.load_prepared_inputs(self.private, "0" * 64)
        self.assertEqual(prepared.pair_directory.name, PAIR)
        self.assertEqual(prepared.storage_directory.name, STORAGE)
        self.assertFalse((prepared.pair_directory / "rehearsal_lease.py").exists())
        self.assertTrue((prepared.storage_directory / "rehearsal_lease.py").is_file())
        self.assertFalse((self.private / "future-token").exists())
        self.assertEqual(prepared.stage_spec_sha256, inputs.sha_private(prepared.stage_spec))
        spec = lease.parse_json(lease.read_private(prepared.stage_spec, 65536))
        self.assertEqual(spec["source_sha256"], self.spec["source_sha256"])
        self.assertEqual(spec["run_ca_sha256"], inputs.sha_private(prepared.run_ca))
        self.assertEqual(len(set(spec["deploy_keys"])), 2)
        self.assertTrue(all(re.fullmatch(r"terrace-pair-[a-f0-9]{32}-(primary|spare):[A-Za-z0-9+/]{43}=", key)
                            for key in spec["deploy_keys"]))
        run = prepared.storage_directory
        nonce = lease.read_private(run / "original-relay-bootstrap-nonce", 65)
        self.assertEqual(hashlib.sha256(nonce).hexdigest(), prepared.storage_nonce_sha256)
        keys = (prepared.pair_bootstrap_public, prepared.storage_bootstrap_public, prepared.prewarm_host_key,
                prepared.pair_directory / "host-operator-ed25519.pub",
                *(role.writer_public for role in prepared.role_inputs.values()))
        self.assertEqual(len(set(inputs.approval_key(lease.read_private(path, 4096).decode().strip()) for path in keys)),
                         len(keys))
        self.assertEqual(inputs.sha_private(prepared.prewarm_host_key), prepared.prewarm_host_key_sha256)
        self.assertFalse(any(path.name.startswith(".prepare-") for path in prepared.run_ca.parent.iterdir()))
        self.assertFalse(any(b"PRIVATE KEY" in lease.read_private(path, 65536) for path in (
            prepared.stage_spec, prepared.secrets_inputs, self.private / inputs.RECEIPT,
        )))
        for role, expected in (("app", inputs.APP_NAMES), ("relay", inputs.RELAY_NAMES)):
            parsed = ssl._ssl._test_decode_cert(str(prepared.role_inputs[role].certificate))
            self.assertEqual(parsed["subjectAltName"], tuple(("DNS", name) for name in expected))
        with self.assertRaisesRegex(inputs.pair.Refused, "fresh run directories"):
            self.prepare()

    def test_rejects_bad_or_shared_password_before_creating_directories(self):
        app = self.private / "app.password"
        relay = self.private / "relay.password"
        for malformed in (b"missing-newline", app.read_bytes()):
            with self.subTest(length=len(malformed)):
                relay.write_bytes(malformed)
                with self.assertRaisesRegex(inputs.pair.Refused, "Restic passwords"):
                    self.prepare()
                self.assertFalse((self.private / PAIR).exists())
                self.assertFalse((self.private / STORAGE).exists())

    def test_storage_bun_stage_uses_the_reviewed_source_and_rejects_drift(self):
        prepared = self.prepare()
        expected = apply.fingerprint_source(lambda path: (self.source / "infra/cloud" / path).read_bytes())
        tool = self.ssh
        with patch.object(driver, "stage_project", return_value=expected) as stage:
            self.assertEqual(inputs.stage_storage_project(prepared, tool, None), expected)
            stage.assert_called_once()
            self.assertEqual(stage.call_args.args[:3], (prepared.storage_directory, self.source, str(tool)))
            self.assertIsNone(stage.call_args.args[3].runner)
        (self.source / "infra/cloud" / "rehearsal_lease.py").write_text("changed synthetic code")
        with self.assertRaisesRegex(inputs.pair.Refused, "creator stage scope"):
            inputs.stage_storage_project(prepared, tool, None)


if __name__ == "__main__":
    unittest.main()
