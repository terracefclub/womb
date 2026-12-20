"""Run both Mac witness checkpoints over real encrypted Restic and OpenSSH -D SFTP."""

import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import time

import rehearsal_pair_witness as witness
import rehearsal_pair_export as export
from test_rehearsal_pair_integrated import IntegratedPair
from test_rehearsal_pair_export_integration import sftp_server
from test_rehearsal_production_pair import inventory, pair


class LocalSubsystem(export.SftpPairExport):
    bundle = None
    def _run(self, call, argv, batch, deadline):
        role = argv[-1].split("-")[1]
        remote = self.bundle / "storage" / role
        batch = batch.replace(f"/repository/{role}/*", f"{remote}/*")
        super()._run(call, ["sftp", "-D", str(sftp_server()), "-b", "-"], batch, deadline)


class TestMacWitness(witness.MacWitness):
    bundle = None
    def _config(self, role, deadline):
        self._scope(deadline)
        with tempfile.TemporaryDirectory() as tmp:
            dest=Path(tmp)/"config"; batch=Path(tmp)/"batch"
            batch.write_text(f"get {self.bundle / 'storage' / role / 'config'} {dest}\n")
            result=__import__("subprocess").run(["sftp","-D",str(sftp_server()),"-b",str(batch)],
                stdin=__import__("subprocess").DEVNULL,stdout=__import__("subprocess").DEVNULL,
                stderr=__import__("subprocess").DEVNULL,timeout=max(1,int(deadline-self.monotonic())))
            if result.returncode: raise RuntimeError("synthetic SFTP config inspection failed")
            dest.chmod(0o600)
            return dest.read_bytes()


class WitnessFixture(IntegratedPair):
    def _op_readback(self, call, snapshots):
        if not hasattr(self, "mac"):
            mac_parent = self.directory.parent / "mac"; mac_parent.mkdir(mode=0o700)
            mac_dir = mac_parent / self.plan.run; mac_dir.mkdir(mode=0o700)
            pair.lease.write_private(mac_dir / pair.STARTED,
                {"run": self.plan.run, "approvedSha256": self.plan.approval_sha256()})
            reader_keys = {}; passwords = {}
            for role in pair.ROLE_DATA:
                key = mac_dir / ("reader-" + role); key.write_text("synthetic read identity " + role); key.chmod(0o600)
                reader_keys[role] = key
                password = mac_dir / ("password-" + role)
                guest_bytes = (self.bundle / "escrow" / role).read_bytes()
                password.touch(mode=0o600, exist_ok=False)
                password.write_bytes(guest_bytes + b"\n")
                passwords[role] = password
            digests = {item.host.role: item.repository_config_sha256 for item in snapshots}
            self.mac = TestMacWitness(mac_dir, "b"*32, "192.0.2.30",
                b"192.0.2.30 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwM\n",
                reader_keys, passwords, digests, self.plan, now=lambda: self.at)
            self.mac.bundle = self.bundle
        manifests = {}
        for snap in snapshots:
            role = snap.host.role
            manifests[role] = json.dumps({"schema": 1, "host": role, "tag": "terrace",
                "snapshotId": snap.snapshot_id, "configSha256": snap.repository_config_sha256,
                "escrowSha256": snap.escrow_sha256, "files": self.source_maps[role]},
                sort_keys=True, separators=(",", ":")).encode()
        try:
            request = witness.make_request(call, snapshots, manifests)
            with patch.object(witness.export, "SftpPairExport", LocalSubsystem):
                LocalSubsystem.bundle = self.bundle
                response = self.mac.readback(call.step, request, time.monotonic() + 60)
            result = witness.verify_response(call, snapshots, request, response)
        except BaseException as error:
            self.witness_error = type(error).__name__ + ": " + str(error)
            raise
        self.reads.append(call.step)
        return result


class RepositoryEscrowTest(unittest.TestCase):
    def test_decodes_exactly_one_optional_line_ending(self):
        with tempfile.TemporaryDirectory() as temp:
            password = Path(temp).resolve() / "password"
            password.touch(mode=0o600)
            token = b"a" * 64
            for suffix in (b"", b"\n"):
                with self.subTest(suffix=suffix):
                    password.write_bytes(token + suffix)
                    self.assertEqual(witness._repository_password(password), token)
            for raw in (token[:-1], token + b"\n\n", token + b"\r\n", b" " + token, token.upper()):
                with self.subTest(raw=raw):
                    password.write_bytes(raw)
                    with self.assertRaises(pair.lease.Rejected):
                        witness._repository_password(password)


@unittest.skipUnless(shutil.which("restic") and shutil.which("sftp") and sftp_server(),
                     "requires Restic and OpenSSH sftp-server test process")
class MacWitnessIntegrationTest(unittest.TestCase):
    def test_both_mac_witness_checkpoints_and_linux_ledgers(self):
        with tempfile.TemporaryDirectory() as temp:
            fixture = WitnessFixture(Path(temp).resolve())
            # Share the pair fixture's wall clock, but retain real I/O deadlines.
            witness_clock = SimpleNamespace(time=lambda: fixture.at, sleep=time.sleep)
            with patch.object(witness, "time", witness_clock):
                result = fixture.execute()
            self.assertEqual(result["status"], "passed", result)
            self.assertEqual(tuple(fixture.reads), ("check-before-retire", "check-before-restore"))
            self.assertTrue(fixture.mac.directory.joinpath(
                "production-pair-reader-check-before-restore-verified.json").is_file())
            self.assertTrue(fixture.directory.joinpath(
                "production-pair-reader-check-before-restore-verified.json").is_file())
            self.assertEqual(fixture.api.inventory(), inventory())


if __name__ == "__main__": unittest.main()
