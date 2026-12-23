"""Synthetic tests for the stock Debian SFTP host safety boundary."""

from dataclasses import dataclass
import base64
import tempfile
from pathlib import Path
import unittest

import rehearsal_pair_sftp_host as host
import rehearsal_production_pair as pair
# Runs the rehearsal target checks in the same CI step.
from test_rehearsal_storage_target import RehearsalTests, TargetTests  # noqa: F401


@dataclass(frozen=True)
class Endpoint:
    run: str = "0123456789abcdef0123456789abcdef"
    host: str = "storage.example.invalid"
    server_id: int = 7
    ip_id: int = 8
    location: str = "synthetic"
    admin_identity: str = "/tmp/admin-key"
    known_hosts: bytes = b"storage.example.invalid ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwM\n"
    expires_at: int = 9999999999


class Call:
    def __init__(self, plan):
        self.plan = plan; self.deadline = 50; self.timeout_seconds = 40
        self.monotonic = lambda: 1; self.interrupted = lambda: False


class HostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.admin = Path(self.tmp.name) / "admin"
        self.admin.write_bytes(b"synthetic private key"); self.admin.chmod(0o600)
        self.endpoint = Endpoint(admin_identity=str(self.admin))
        def pub(i):
            prefix = bytes.fromhex("0000000b7373682d6564323535313900000020")
            return b"ssh-ed25519 " + base64.b64encode(prefix + bytes([i]) * 32)
        self.writers = (host.WriterIdentity("app", pub(1)), host.WriterIdentity("relay", pub(2)))
        self.readers = (host.ReadOnlyIdentity("app", pub(3)), host.ReadOnlyIdentity("relay", pub(4)))
        self.plan = pair.Plan(self.endpoint.run, "a"*64,"b"*64,"c"*64,"d"*64,"1"*64,"2"*64,"3"*64,1000)
        self.call = Call(self.plan)
        self.invocations = []

    def tearDown(self): self.tmp.cleanup()

    def executor(self, endpoint, operation, payload, timeout, interrupted):
        self.invocations.append((operation, payload, timeout))
        if operation == "prepare":
            return {"run":payload["run"],"host":endpoint.host,"roles":["app","relay"],
                    "paths":list(payload["paths"]),"writerKeys":True,"readerKeys":True,"chrooted":True,"verified":True}
        return {"run":payload["spec"]["run"],"removed":True,"absent":True,
                "usersRemoved":True,"sshdConfigRemoved":True}

    def test_plan_separates_users_and_readonly_chroots(self):
        spec = host.plan(self.endpoint, self.writers, self.readers)
        self.assertEqual(len(set(spec["users"])), 2)
        self.assertTrue(all("/repository/" in p for p in spec["paths"]))
        self.assertNotEqual(spec["writerKeys"][0], spec["readerKeys"][0])

    def test_prepare_then_explicit_synthetic_only_purge(self):
        adapter = host.SftpHost(self.endpoint, self.writers, self.readers, self.executor, now=lambda: 100)
        witness = adapter.prepare(self.call)
        with self.assertRaises(pair.Refused): adapter.purge(self.call, witness, synthetic_only=False)
        purged = adapter.purge(self.call, witness, synthetic_only=True)
        self.assertTrue(purged.purged)
        self.assertEqual([row[0] for row in self.invocations], ["prepare", "purge"])

    def test_rejects_changed_run_and_mismatched_host_witness(self):
        adapter = host.SftpHost(self.endpoint, self.writers, self.readers, self.executor, now=lambda: 100)
        witness = adapter.prepare(self.call)
        altered = Call(pair.Plan("f"*32, "a"*64,"b"*64,"c"*64,"d"*64,"1"*64,"2"*64,"3"*64,1000))
        with self.assertRaises(pair.Refused): adapter.prepare(altered)
        bad = host.HostWitness(witness.run, "other.invalid", witness.host_key_sha256,
                               witness.roles, witness.paths, witness.verified_at, False)
        with self.assertRaises(pair.Refused): adapter.purge(self.call, bad, synthetic_only=True)

    def test_remote_helper_is_valid_python_and_disables_forwarding(self):
        compile(host.REMOTE_HELPER, "remote-helper", "exec")
        self.assertIn("internal-sftp {flag}-d /", host.REMOTE_HELPER)
        self.assertIn('(reader, "-R ")', host.REMOTE_HELPER)
        self.assertIn("AllowUsers root", host.REMOTE_HELPER)
        self.assertIn("DisableForwarding yes", host.REMOTE_HELPER)
        self.assertIn("sshd", host.REMOTE_HELPER)


if __name__ == "__main__": unittest.main()
