"""The rehearsal target caller against a fake SFTP host. No SSH connection."""

from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rehearsal_production_pair as pair
import rehearsal_storage_target as target

RUN = "0123456789abcdef0123456789abcdef"
KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwM"


class TargetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root.chmod(0o700)
        self.directory = self.root / RUN
        self.directory.mkdir(mode=0o700)
        self.admin = self.root / "admin"
        self.admin.write_bytes(b"synthetic")
        self.admin.chmod(0o600)
        self.operations = []

    def execute(self, endpoint, operation, payload, _timeout, _interrupted):
        self.operations.append(operation)
        if operation == "prepare":
            self.spec = payload
            return {"run": RUN, "host": endpoint.host, "roles": ["app", "relay"], "paths": list(payload["paths"]),
                    "writerKeys": True, "readerKeys": True, "chrooted": True, "verified": True}
        if self.operations.count("purge") > 1:
            raise pair.Refused("second purge")
        return {"run": RUN, "removed": True, "absent": True, "usersRemoved": True, "sshdConfigRemoved": True}

    def build(self, host="192.0.2.10", **options):
        endpoint = SimpleNamespace(run=RUN, host=host, expires_at=int(time.time()) + 3600, admin_identity=self.admin,
                                   known_hosts=f"{host} {KEY}\n".encode())
        plan = SimpleNamespace(run=RUN, expires_at=endpoint.expires_at)
        call = pair.Call(plan, self.directory, "test", 60, lambda: False, time.monotonic() + 60, time.monotonic)
        return target.RehearsalTarget(endpoint, self.directory, execute=self.execute, **options), call

    def test_target_file_is_what_the_rehearsal_accepts(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "platform/rehearsal"))
        import nix_migration

        for host, port, seen in (("192.0.2.10", 22, "192.0.2.10"), ("127.0.0.1", 24022, target.GUEST_GATEWAY)):
            with self.subTest(host=host):
                store, call = self.build(host, port=port)
                witness = store.prepare(call)
                public, identity = nix_migration.offsite_target(store.path)
                self.assertEqual((public["host"], public["port"], public["hostKey"]), (seen, port, KEY))
                self.assertEqual(public["user"], self.spec["users"][0])
                self.assertEqual(identity, store.keys["app", "writer"].read_bytes())
                self.assertEqual(stat.S_IMODE(store.path.stat().st_mode), 0o600)
                self.assertTrue(store.purge(call, witness, synthetic_only=True).purged)
                self.assertFalse(any(path.exists() for path in (store.path, *store.keys.values())))
                self.operations.clear()
                store.known_hosts.unlink()
                for path in store.keys.values():
                    path.with_suffix(".pub").unlink()

    def test_failed_purge_still_drops_the_local_keys(self):
        store, call = self.build()
        witness = store.prepare(call)
        self.operations.append("purge")
        with self.assertRaises(pair.Refused):
            store.purge(call, witness, synthetic_only=True)
        self.assertFalse(any(path.exists() for path in store.keys.values()))

    def test_failed_setup_leaves_no_key(self):
        store, call = self.build()
        with patch.object(store.sftp, "prepare", side_effect=pair.Refused("synthetic")), self.assertRaises(pair.Refused):
            store.prepare(call)
        self.assertFalse(any(path.exists() for path in (store.path, *store.keys.values())))

    def test_remote_host_cannot_use_a_test_port_and_a_directory_is_used_once(self):
        with self.assertRaises(pair.Refused):
            self.build(port=2222)
        self.build()
        with self.assertRaises(pair.Refused):
            self.build()

    def test_snapshots_are_counted_from_the_reader_listing(self):
        store, call = self.build()
        store.prepare(call)
        listing = "/repository/app/config\n" + "".join(f"/repository/app/snapshots/{digit * 64}\n" for digit in "ab")
        with patch.object(target.subprocess, "run", return_value=SimpleNamespace(stdout=listing.encode())) as run:
            self.assertEqual(store.snapshots(), 2)
        self.assertIn(str(store.keys["app", "reader"]), run.call_args.args[0])


class RehearsalTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root.chmod(0o700)
        self.store = SimpleNamespace(path=self.root / "target", snapshots=lambda: 2)

    def run_script(self, script, interrupted=lambda: False, seconds=20):
        facts = {}
        target.exercise(self.store, ["/bin/sh", "-c", script, "rehearsal"], self.root, time.monotonic() + seconds,
                        interrupted, facts)
        return facts

    def test_steps_and_independent_readback_are_required(self):
        message = "echo 'Nix migration rehearsal complete: 47 steps passed, all owned compute is off.'"
        self.assertEqual(self.run_script('test "$1" = --offsiteStore && ' + message), {"steps": 47, "snapshotsReadBack": 2})
        self.assertEqual(stat.S_IMODE((self.root / target.LOG).stat().st_mode), 0o600)
        (self.root / target.LOG).unlink()
        self.store.snapshots = lambda: 0
        with self.assertRaises(pair.Refused):
            self.run_script(message)

    def test_failure_or_a_silent_exit_is_rejected(self):
        for script in ("exit 1", "exit 0"):
            with self.subTest(script=script), self.assertRaises(pair.Refused):
                self.run_script(script)
            (self.root / target.LOG).unlink()

    def test_interruption_lets_the_rehearsal_clean_up(self):
        stop = threading.Event()
        timer = threading.Timer(1, stop.set)
        timer.start()
        self.addCleanup(timer.cancel)
        with self.assertRaises(InterruptedError):
            self.run_script(f"trap 'echo purged >{self.root}/purged; exit 1' TERM; while :; do sleep 0.1; done", stop.is_set)
        self.assertEqual((self.root / "purged").read_text(), "purged\n")


if __name__ == "__main__":
    unittest.main()
