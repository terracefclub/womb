"""Run both workflow checkpoints with encrypted Restic data over real OpenSSH SFTP."""

import json
from pathlib import Path
import shutil
import tempfile
import unittest

from rehearsal_pair_export import SftpPairExport, SftpSource
from test_rehearsal_pair_integrated import IntegratedPair, STEPS
from test_rehearsal_production_pair import inventory


def sftp_server():
    ssh = shutil.which("ssh")
    if not ssh:
        return None
    candidates = [Path(ssh).resolve().parent.parent / "libexec/sftp-server", Path("/usr/lib/openssh/sftp-server")]
    return next((path for path in candidates if path.is_file()), None)


class LocalSubsystem(SftpPairExport):
    """Substitute the SFTP subsystem for the SSH transport, without opening a network port."""

    def _run(self, call, argv, batch, deadline):
        role = argv[-1].split("-")[1]
        source = self.root.parent / "bundle/storage" / role
        batch = batch.replace(f"/repository/{role}/*", f"{source}/*")
        super()._run(call, ["sftp", "-D", str(sftp_server()), "-b", "-"], batch, deadline)


class ExportFixture(IntegratedPair):
    def receive(self, call, snapshots):
        sources = []
        for snap in snapshots:
            role = snap.host.role
            manifest = json.dumps({
                "schema": 1, "host": role, "tag": "terrace", "snapshotId": snap.snapshot_id,
                "configSha256": snap.repository_config_sha256, "escrowSha256": snap.escrow_sha256,
                "files": self.source_maps[role],
            }).encode()
            identity = self.directory / f"reader-{role}"
            if not identity.exists():
                identity.write_bytes(b"unused local subsystem identity")
                identity.chmod(0o600)
            sources.append(SftpSource(role, "storage.invalid", 22, f"tr-{role}-w-bbbbbbbb", f"/repository/{role}",
                                      b"storage.invalid ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwM\n", identity, manifest,
                                      (self.bundle / "escrow" / role).read_bytes()))
        return LocalSubsystem(sources, self.exports, storage_run="b"*32, now=lambda: self.at).receive(call, snapshots)


@unittest.skipUnless(shutil.which("restic") and shutil.which("sftp") and sftp_server(), "needs Restic and OpenSSH")
class TransferTest(unittest.TestCase):
    def test_two_fresh_encrypted_exports_and_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = ExportFixture(Path(tmp).resolve())
            result = fixture.execute()
            self.assertEqual(result["status"], "passed", result)
            self.assertEqual(tuple(fixture.reads), STEPS)
            self.assertFalse(fixture.exports.exists())
            self.assertFalse(any(fixture.reader.iterdir()))
            self.assertEqual(fixture.api.inventory(), inventory())


if __name__ == "__main__":
    unittest.main()
