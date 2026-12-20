"""Offline boundary tests for paired pinned SFTP acquisition."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest

import rehearsal_pair_export as export
import rehearsal_production_pair as pair


class FakeCall:
    def __init__(self, root):
        self.plan = pair.Plan("a"*32, "a"*64, "b"*64, "c"*64, "d"*64,
                              "1"*64, "2"*64, "3"*64, 9999999999)
        self.directory = root / self.plan.run
        self.directory.mkdir(mode=0o700)
        self.step = "check-before-retire"
        self.timeout_seconds = 60
        self.deadline = 100.0
        self.interrupted = lambda: False
        self.monotonic = lambda: 1.0


class PairExportTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.root = Path(self.temp.name); self.root.chmod(0o700)
        self.ident = self.root / "id"; self.ident.write_bytes(b"synthetic key"); self.ident.chmod(0o600)
        self.sources = []
        self.snaps = []
        for i, role in enumerate(("app", "relay")):
            escrow = f"password-{role}".encode()
            cfg = hashlib.sha256(f"config-{role}".encode()).hexdigest()
            snapid = f"{i+1}" * 64
            manifest = json.dumps({"schema":1,"host":role,"tag":"terrace","snapshotId":snapid,
                "configSha256":cfg,"escrowSha256":hashlib.sha256(escrow).hexdigest(),
                "files":{"/var/lib/terrace-backup/dumps/created-at": "e"*64}}, separators=(",", ":")).encode()
            self.sources.append(export.SftpSource(role, "example.invalid", 22, f"tr-{role}-w-{'b'*8}", f"/repository/{role}",
                b"example.invalid ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwM\n", self.ident, manifest, escrow))
            host = pair.Host("original", role, i+1, i+11)
            self.snaps.append(pair.Snapshot(host, "2"*64, snapid, cfg,
                hashlib.sha256(escrow).hexdigest(), "f"*64, 100, 101))
        self.snapshots = tuple(self.snaps)
        self.call = FakeCall(self.root)
        self.adapter = export.SftpPairExport(self.sources, self.root, storage_run="b"*32, now=lambda: 102)

    def tearDown(self): self.temp.cleanup()

    def fake_run(self, call, argv, batch, deadline):
        self.assertIn("-oStrictHostKeyChecking=yes", argv)
        self.assertIn("-oIdentitiesOnly=yes", argv)
        self.assertIn("-oGlobalKnownHostsFile=/dev/null", argv)
        target = Path(batch.split()[-1].strip("'"))
        target.mkdir(parents=True, exist_ok=True)
        (target / "config").write_bytes(b"synthetic restic config")
        (target / "data").mkdir(mode=0o700)
        (target / "data" / "pack").write_bytes(b"synthetic pack")
        for p in target.rglob("*"): p.chmod(0o600 if p.is_file() else 0o700)

    def test_both_roles_use_fresh_pinned_copies_and_detached_metadata(self):
        self.adapter._run = self.fake_run
        got = self.adapter.receive(self.call, self.snapshots)
        self.assertEqual([e.snapshot.host.role for e in got], ["app", "relay"])
        self.assertNotEqual(got[0].export_id, got[1].export_id)
        self.assertNotEqual(got[0].repository, got[1].repository)
        self.assertTrue(all(e.repository.joinpath("config").is_file() for e in got))
        self.assertTrue(all(e.manifest.parent != e.repository for e in got))

    def test_refuses_extra_untrusted_host_key_before_network(self):
        self.adapter._run = lambda *args: self.fail("network call for ambiguous pin")
        for bad in (b"wrong.invalid ssh-ed25519 invalid\n", self.sources[0].known_hosts * 2, b"example.invalid ssh-ed25519 invalid\n"):
            self.adapter.sources = (export.SftpSource(**{**self.sources[0].__dict__, "known_hosts":bad}),self.sources[1])
            with self.assertRaises(pair.Refused): self.adapter.receive(self.call,self.snapshots)

    def test_rejects_escrow_mismatch_before_network(self):
        calls = []
        self.adapter._run = lambda *args: calls.append(args)
        bad = (self.sources[0], export.SftpSource(**{**self.sources[1].__dict__, "escrow": b"wrong"}))
        self.adapter.sources = bad
        with self.assertRaises(pair.Refused): self.adapter.receive(self.call, self.snapshots)
        self.assertEqual(len(calls), 0)

    def test_rejects_symlink_from_remote_export(self):
        def symlink(call, argv, batch, deadline):
            self.fake_run(call, argv, batch, deadline)
            target = Path(batch.split()[-1].strip("'"))
            (target / "evil").symlink_to("/etc/passwd")
        self.adapter._run = symlink
        with self.assertRaises(pair.Refused): self.adapter.receive(self.call, self.snapshots)

    def test_requires_separate_storage_lease_and_correct_username(self):
        self.adapter._run = self.fake_run
        for run in ("a" * 32, "c" * 32):
            self.adapter.storage_run = run
            with self.assertRaises(pair.Refused):
                self.adapter.receive(self.call, self.snapshots)

    def test_rejects_scope_and_byte_overrun(self):
        self.adapter._run = self.fake_run
        with self.assertRaises(pair.Refused): self.adapter.receive(self.call, self.snapshots[:1])
        self.adapter.max_bytes = 1
        with self.assertRaises(pair.Refused): self.adapter.receive(self.call, self.snapshots)


if __name__ == "__main__": unittest.main()
