"""Offline checks for the independent Mac observer's storage binding."""

from base64 import b64encode
import hashlib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rehearsal_lease as lease
import rehearsal_pair_observer as observer
import rehearsal_pair_review as review
import rehearsal_pair_session as session
import rehearsal_pair_storage_lease as storage
import rehearsal_production_pair as pair


def inventory():
    result = {kind: [] for kind in lease.INVENTORY}
    result["servers"].append({"id": 1, "name": "baseline", "labels": {}, "status": "running"})
    result["primary_ips"].append({"id": 2, "name": "baseline-ip", "labels": {}, "assignee_id": 1})
    result["ssh_keys"].append({"id": 3, "name": "baseline-key", "labels": {}})
    result["servers"].append({"id": 6, "name": "terrace-r-" + "b" * 32 + "-original-app",
                              "labels": {lease.LABEL: "b" * 32}, "status": "running"})
    result["primary_ips"].append({"id": 7, "name": "terrace-r-" + "b" * 32 + "-original-app-ip",
                                  "labels": {lease.LABEL: "b" * 32}, "assignee_id": 6, "ip": "8.8.8.8"})
    return result


def public_key():
    # OpenSSH ed25519 wire prefix + 32-byte test key material.
    wire = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + b"K" * 32
    return b"ssh-ed25519 " + b64encode(wire)


class ObserverStorageBindingTest(unittest.TestCase):
    def setUp(self):
        self.run = "b" * 32
        self.storage_run = "c" * 32
        self.host = "8.8.8.8"
        self.pin = self.host.encode() + b" " + public_key() + b"\n"
        self.material_key = public_key() + b"\n"
        self.base = inventory()
        original = {kind: [row for row in rows if row.get("labels", {}).get(lease.LABEL) != self.run]
                    for kind, rows in self.base.items()}
        self.baseline = lease.baseline_from(original)
        self.full_baseline = lease.baseline_from(self.base)
        self.plan = storage.StoragePlan(
            self.storage_run, self.run, "hel1", "nbg1", "cpx22", "8.8.8.8/32", "9.9.9.9/32",
            pair.digest(self.baseline), pair.digest("creator"), pair.digest("adapter"), "ssh-ed25519 test",
            pair.digest("nonce"), 2000000000, 2000001000,
        )
        self.operator = observer.MacOperator.__new__(observer.MacOperator)
        self.operator.storage = self.plan
        self.operator.baseline = self.baseline
        self.operator.api = SimpleNamespace(inventory=lambda: self.base)
        self.operator.storage_review = SimpleNamespace(accepted={"foundation": {}, "original": {}})

    def body(self):
        endpoint = SimpleNamespace(run=self.storage_run, server_id=6, ip_id=7, location="nbg1")
        storage_witness = SimpleNamespace(
            host_key_sha256=hashlib.sha256(self.pin).hexdigest(),
            paths=tuple(f"/srv/terrace-pair/{self.storage_run}/repository/{role}" for role in lease.ROLES),
        )
        return {
            "server_id": 6,
            "ip_id": 7,
            "host": self.host,
            "pin": self.pin.decode("ascii"),
            "materialized": {
                "hostKeyFingerprint": observer.public_key(self.material_key),
                "hostKeySha256": hashlib.sha256(self.material_key).hexdigest(),
            },
            "baseline_sha256": pair.digest(self.full_baseline),
            "storage_scope": session.storage_scope(self.plan, endpoint, storage_witness),
        }

    def test_offsite_recomputes_storage_scope_from_fresh_pin_and_exact_paths(self):
        owned = {kind: [] for kind in lease.DELETION_ORDER}
        owned["servers"] = [{"id": 6}]
        owned["primary_ips"] = [{"id": 7, "ip": self.host}]
        owned["firewalls"] = [{"id": 8}]
        owned["ssh_keys"] = [{"id": 9}]
        with (patch.object(observer.lease, "select_owned", return_value=(owned, False)),
              patch.object(observer.apply, "without_owned", return_value=self.baseline),
              patch.object(observer.apply, "verify_foundation"),
              patch.object(observer.apply, "verify_cohort")):
            pin, scope, baseline = self.operator._offsite(self.body())
        witness = SimpleNamespace(
            host_key_sha256=hashlib.sha256(self.pin).hexdigest(),
            paths=tuple(f"/srv/terrace-pair/{self.storage_run}/repository/{role}" for role in lease.ROLES),
        )
        endpoint = SimpleNamespace(run=self.storage_run, server_id=6, ip_id=7, location="nbg1")
        self.assertEqual(pin, self.pin)
        self.assertEqual(scope, session.storage_scope(self.plan, endpoint, witness))
        self.assertEqual(baseline, self.full_baseline)

    def test_offsite_rejects_changed_or_wrong_host_pin(self):
        for change in ("hostKeyFingerprint", "hostKeySha256", "host"):
            with self.subTest(change=change):
                body = self.body()
                if change == "host":
                    body["host"] = "8.8.4.4"
                else:
                    body["materialized"][change] = pair.digest("different pin")
                with patch.object(observer.lease, "select_owned", return_value=({k: [] for k in lease.DELETION_ORDER}, False)):
                    with self.assertRaises(pair.Refused):
                        self.operator._offsite(body)


if __name__ == "__main__":
    unittest.main()
