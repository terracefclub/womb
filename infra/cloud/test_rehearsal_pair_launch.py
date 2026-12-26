"""Offline construction checks for a fixed second-region pair launch plan."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import rehearsal_lease as lease
import rehearsal_pair_launch as launch
import rehearsal_pair_storage_lease as storage


TOKEN = b"synthetic-provider-token-123456"
NOW = 1797750390


class LaunchPlanTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / "operator"
        self.root.mkdir(mode=0o700)
        self.ssh_keygen = shutil.which("ssh-keygen")
        self.assertIsNotNone(self.ssh_keygen)
        self.keys = {}
        for name in ("approver", "reader-app", "reader-relay", "pair", "storage", "prewarm"):
            private = self.root / name
            subprocess.run([self.ssh_keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(private)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=5, check=True)
            private.chmod(0o600)
            private.with_suffix(".pub").chmod(0o600)
            self.keys[name] = " ".join(private.with_suffix(".pub").read_text().split()[:2])
        (self.root / "app.password").write_text("a" * 64 + "\n")
        (self.root / "relay.password").write_text("b" * 64 + "\n")
        for name in ("app.password", "relay.password"):
            (self.root / name).chmod(0o600)

        inventory = {kind: [] for kind in lease.INVENTORY}
        inventory["servers"].append({"id": 4, "name": "preserved", "labels": {}, "status": "running"})
        inventory["primary_ips"].append({"id": 5, "name": "preserved-ip", "labels": {}, "assignee_id": 4})
        self.inventory = inventory
        inputs = {"source_sha256": hashlib.sha256(b"source").hexdigest(),
                  "storage_run": "b" * 32,
                  "credential_file": str(self.root / "provider-token")}
        self.ready = {
            "prepared": hashlib.sha256(b"prepared receipt").hexdigest(),
            "warm": {
                "run": "a" * 32,
                "storageRun": "b" * 32,
                "mode": "prewarm",
                "launchable": False,
                "inputsSha256": hashlib.sha256((json.dumps(inputs, indent=2, sort_keys=True) + "\n").encode()).hexdigest(),
                "sourceSha256": hashlib.sha256(b"source").hexdigest(),
                "creatorSha256": hashlib.sha256(b"creator").hexdigest(),
                "hostKeySha256": hashlib.sha256((self.keys["prewarm"] + "\n").encode()).hexdigest(),
                "hostKeyFingerprint": launch.install.public_key((self.keys["prewarm"] + "\n").encode()),
                "stockOperatorFingerprint": launch.install.public_key((self.keys["pair"] + "\n").encode()),
            },
            "inputs": inputs,
            "pair_key": self.keys["pair"],
            "storage_key": self.keys["storage"],
            "prewarm_key": self.keys["prewarm"],
            "nonce": hashlib.sha256(b"nonce").hexdigest(),
        }
        self.assertRegex(self.ready["warm"]["hostKeyFingerprint"], r"^SHA256:[A-Za-z0-9+/]{43}$")
        self.assertRegex(self.ready["warm"]["stockOperatorFingerprint"], r"^SHA256:[A-Za-z0-9+/]{43}$")
        self.resolver = launch.observer.ReadOnly(TOKEN.decode())
        self.resolver.inventory = lambda: self.inventory

    def invoke(self, **changes):
        reader_cidr = changes.pop("reader_cidr", "9.9.9.9/32")
        ready = {**self.ready, **changes}
        with patch.object(storage.driver, "window_conflicts", return_value=False):
            return launch.operator(self.root, ready, TOKEN, self.inventory, "8.8.8.8/32", reader_cidr,
                                   now=lambda: NOW, resolver=self.resolver)

    def test_remote_provider_path_never_uses_mac_mounts(self):
        with patch.object(Path, "resolve", side_effect=AssertionError):
            self.assertTrue(launch.remote_credential("/home/operator/run/provider-token"))
            for bad in ("//home/provider-token", "/home/../provider-token", "/home//provider-token",
                        "/home/./provider-token", "/home/other", "a/provider-token", "/x\n/provider-token"):
                self.assertFalse(launch.remote_credential(bad))

    def test_builds_the_exact_approved_two_region_plan(self):
        result = self.invoke()
        self.assertIs(type(result), launch.observer.MacOperator)
        self.assertEqual(result.placement, launch.operations.Placement("8.8.8.8/32", "nbg1", "cpx42", "cpx22"))
        self.assertEqual((result.storage.pair_location, result.storage.location, result.storage.server_type),
                         ("nbg1", "hel1", "cpx22"))
        self.assertEqual((result.storage.pair_expires_at, result.storage.expires_at),
                         (NOW + 20095, NOW + 21595))
        self.assertEqual(result.version, "1.42.0")
        self.assertEqual(set(result.readers), {"app", "relay"})
        self.assertEqual(set(result.passwords), {"app", "relay"})

    def test_rejects_pin_replay_or_token_resolver_mismatch(self):
        with self.assertRaises(launch.pair.Refused):
            self.invoke(warm={**self.ready["warm"], "hostKeySha256": "0" * 64})
        with self.assertRaises(launch.pair.Refused):
            self.invoke(prewarm_key=self.keys["pair"])
        changed_inputs = {**self.ready["inputs"], "source_sha256": hashlib.sha256(b"other source").hexdigest()}
        with self.assertRaises(launch.pair.Refused):
            self.invoke(inputs=changed_inputs)
        other = launch.observer.ReadOnly((TOKEN + b"x").decode())
        with patch.object(storage.driver, "window_conflicts", return_value=False):
            with self.assertRaises(launch.pair.Refused):
                launch.operator(self.root, self.ready, TOKEN, self.inventory, "8.8.8.8/32", "9.9.9.9/32",
                                now=lambda: NOW, resolver=other)

    def test_rejects_shared_or_invalid_role_credentials(self):
        password = self.root / "relay.password"
        password.write_bytes((self.root / "app.password").read_bytes())
        with self.assertRaises(launch.pair.Refused):
            self.invoke()
        password.write_text("b" * 64 + "\n")
        password.chmod(0o600)
        same = self.invoke(reader_cidr="8.8.8.8/32")
        self.assertEqual(same.storage.builder_cidr, same.storage.reader_cidr)
        with self.assertRaises(launch.pair.Refused):
            self.invoke(reader_cidr="0.0.0.0/0")


# Runs the storage-only session and launcher checks in the same CI step.
from test_rehearsal_storage_session import EnvironmentTests, LaunchTests as StorageLaunchTests, SessionTests as StorageSessionTests  # noqa: E402,F401

if __name__ == "__main__":
    unittest.main()
