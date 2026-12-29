import contextlib
import copy
import hashlib
import http.client
import io
import json
import os
import socket
import sys
import threading
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock
from urllib.error import HTTPError

import rehearsal_lease as lease


RUN = "a" * 32
PREFIX = "terrace-r-" + RUN


def resource(rid, name, owned=True, **fields):
    return {"id": rid, "name": name, "labels": {lease.LABEL: RUN} if owned else {}, **fields}


def inventory():
    result = {kind: [] for kind in lease.INVENTORY}
    result["servers"] = [resource(1, "existing", False, status="running")]
    result["primary_ips"] = [resource(2, "existing-ip", False, assignee_id=1)]
    result["ssh_keys"] = [resource(3, "existing-key", False)]
    return result


def write_reviewed_input(root, config, roles=None):
    """Write a reviewed, dispatched phase input. Without roles the review has the
    pre-single-host layout, which has no roles key."""
    phase = config["phase"]
    path = root / f"{phase}-input.json"
    review = root / phase / "review.json"
    dispatch = root / f"{phase}-dispatched.json"
    review.parent.mkdir(exist_ok=True)
    for file in (path, review, dispatch):
        file.unlink(missing_ok=True)
    lease.write_private(path, config)
    lease.write_private(review, {"probeOnly": config.get("probeOnly", False),
                                 **({} if roles is None else {"roles": roles}),
                                 "inputSha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    lease.write_private(dispatch, {"run": config["run"], "reviewSha256": hashlib.sha256(review.read_bytes()).hexdigest()})
    return path


def backup_receipt(servers):
    return {
        "run": RUN, "phase": "original", "verified": True, "servers": servers,
        "writersStopped": True, "idempotentBootstrap": True, "protocolAssertions": 200,
        "pvc": {"nodeUid": "abcdabcd-1234-1234-1234-123456789012",
                "volume": "pvc-01234567-1234-1234-1234-123456789012"},
        "replicas": [["kube-system", "local-path", 1]],
        "snapshots": {"gateway": "a" * 64, "relay": "b" * 64},
        "gatewaySignature": "c" * 64, "relaySignature": "d" * 64,
        "repositoryConfigSha256": "e" * 64,
        "inputSha256": {key: hashlib.sha256(key.encode()).hexdigest() for key in (
            "ca.pem", "app-cert.pem", "app-key.pem", "relay-cert.pem", "relay-key.pem", "repository-password")},
    }


def populate(data, phase, server_id, ip_id):
    name = PREFIX + "-" + phase + "-app"
    data["servers"].append(resource(server_id, name, volumes=[], private_net=[], load_balancers=[],
                                     public_net={"ipv4": {"id": ip_id}, "ipv6": None,
                                                 "firewalls": [{"id": 8}], "floating_ips": []}))
    data["primary_ips"].append(resource(ip_id, name + "-ip", assignee_id=server_id))


class FakeApi:
    def __init__(self, data):
        self.data = data
        self.deleted = []

    def inventory(self):
        return copy.deepcopy(self.data)

    def get(self, kind, rid):
        return next((copy.deepcopy(row) for row in self.data[kind] if row["id"] == rid), None)

    def delete(self, kind, rid):
        self.deleted.append((kind, rid))
        self.data[kind] = [row for row in self.data[kind] if row["id"] != rid]
        if kind == "servers":
            for row in self.data["primary_ips"]:
                if row.get("assignee_id") == rid:
                    row["assignee_id"] = None


class RehearsalLeaseTest(unittest.TestCase):
    def setUp(self):
        self.data = inventory()
        self.manifest = {"run": RUN, "baseline": lease.baseline_from(self.data)}
        populate(self.data, "original", 4, 5)
        self.data["firewalls"] = [resource(8, PREFIX + "-firewall", applied_to=[])]
        self.data["ssh_keys"].append(resource(9, PREFIX + "-key"))
        self.api = FakeApi(self.data)

    def clean(self, phase="final", known=None):
        return lease.clean(self.api, self.manifest, phase, known or {}, deadline=time.monotonic() + 2, delay=0)

    def test_retire_original_then_delete_replacement_and_shared_foundation(self):
        first = self.clean("original", {"servers": [4], "primary_ips": [5]})
        self.assertEqual(self.api.deleted, [("servers", 4), ("primary_ips", 5)])
        self.assertEqual(first["absenceReads"], 3)
        populate(self.data, "replacement", 6, 7)
        final = self.clean(known={"servers": [4, 6], "primary_ips": [5, 7]})
        self.assertEqual(self.api.deleted[2:], [("servers", 6), ("primary_ips", 7),
                                               ("firewalls", 8), ("ssh_keys", 9)])
        self.assertEqual(final["verifiedAbsent"]["servers"], [4, 6])
        self.assertEqual(lease.baseline_from(self.data), self.manifest["baseline"])

    def test_never_deletes_baseline_label_collision_or_foreign_attachment(self):
        self.data["servers"][0].update(name=PREFIX + "-original-relay", labels={lease.LABEL: RUN})
        self.data["servers"][1]["public_net"]["ipv4"]["id"] = 2
        with self.assertRaises(lease.Rejected):
            self.clean()
        self.assertEqual(self.api.deleted, [])

    def test_unknown_type_and_renamed_recorded_id_prevent_success(self):
        self.data["servers"][1].update(name="changed", labels={})
        self.data["primary_ips"][1].update(name="changed-ip", labels={})
        self.data["volumes"] = [resource(10, PREFIX + "-volume")]
        with self.assertRaises(lease.Rejected):
            self.clean(known={"servers": [4], "primary_ips": [5]})
        self.assertNotIn(("servers", 4), self.api.deleted)
        self.assertNotIn(("volumes", 10), self.api.deleted)

    def test_baseline_change_detected_after_owned_cleanup(self):
        self.data["primary_ips"][0]["assignee_id"] = None
        with self.assertRaises(lease.Rejected):
            self.clean()
        self.assertEqual(self.api.deleted, [("servers", 4), ("primary_ips", 5),
                                           ("firewalls", 8), ("ssh_keys", 9)])

    def test_partial_create_without_attached_ip_and_unknown_extra_inventory(self):
        self.data["servers"][1]["public_net"]["ipv4"] = None
        self.data["primary_ips"][1]["assignee_id"] = None
        self.data["volumes"] = [resource(10, "unidentified", False)]
        with self.assertRaises(lease.Rejected):
            self.clean()
        self.assertEqual(self.api.deleted, [("servers", 4), ("primary_ips", 5),
                                           ("firewalls", 8), ("ssh_keys", 9)])

    def test_different_live_ids_block_retirement_but_not_final_cleanup(self):
        for known in ({"servers": [6], "primary_ips": [5]}, {"servers": [4], "primary_ips": [7]}):
            with self.assertRaisesRegex(lease.Rejected, "live originals"):
                self.clean("original", known)
            self.assertEqual(self.api.deleted, [])
        self.assertEqual(self.clean()["absenceReads"], 3)
        self.assertEqual(self.api.deleted, [("servers", 4), ("primary_ips", 5), ("firewalls", 8), ("ssh_keys", 9)])

    def test_renamed_live_peer_blocks_retirement_before_any_delete(self):
        populate(self.data, "original", 6, 7)
        self.data["servers"][-1].update(name="unrecognized", labels={})
        self.data["primary_ips"][-1]["name"] = PREFIX + "-original-relay-ip"
        with self.assertRaisesRegex(lease.Rejected, "live originals"):
            self.clean("original", {"servers": [4, 6], "primary_ips": [5, 7]})
        self.assertEqual(self.api.deleted, [])

    def test_retirement_can_resume_after_a_completed_delete(self):
        self.api.delete("servers", 4)
        self.assertEqual(self.clean("original", {"servers": [4], "primary_ips": [5]})["absenceReads"], 3)
        self.assertEqual(self.api.deleted, [("servers", 4), ("primary_ips", 5)])

    def test_original_retirement_rejects_early_replacement(self):
        populate(self.data, "replacement", 6, 7)
        with self.assertRaises(lease.Rejected):
            self.clean("original")
        self.assertEqual(self.api.deleted, [])

    def test_action_and_ambiguous_connection_are_settled_before_dependencies(self):
        delete = self.api.delete
        events = []

        def delayed_delete(kind, rid):
            if (kind, rid) == ("servers", 4):
                events.append("server-delete")
                if events.count("server-delete") == 1:
                    raise lease.Retryable
                delete(kind, rid)
                return 42
            self.assertIn("action-success", events)
            return delete(kind, rid)

        def action_status(rid):
            self.assertEqual(rid, 42)
            if "action-running" not in events:
                events.append("action-running")
                return "running"
            events.append("action-success")
            return "success"

        self.api.delete = delayed_delete
        self.api.action_status = action_status
        recorded = []
        receipt = lease.clean(self.api, self.manifest, "final", {}, deadline=time.monotonic() + 2,
                              delay=0, record_action=recorded.append)
        self.assertEqual(recorded, [42])
        self.assertEqual(receipt["actions"], {42: "success"})

    def test_private_exclusive_file_and_strict_reader(self):
        with tempfile.TemporaryDirectory() as name:
            directory = lease.private_directory(Path(name))
            path = directory / "lease.json"
            lease.write_private(path, {"schema": 1})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertIn(b'"schema": 1', lease.read_private(path, 1024))
            with self.assertRaises(FileExistsError):
                lease.write_private(path, {"schema": 2})
            symlink = directory / "symlink"
            symlink.symlink_to(path)
            with self.assertRaises(OSError):
                lease.read_private(symlink, 1024)
            os.chmod(path, 0o644)
            with self.assertRaises(lease.Rejected):
                lease.read_private(path, 1024)


class SingleHostCohortTest(unittest.TestCase):
    """The original-only `"roles": ["app"]` cohort: one installable app host."""

    CONFIG = {"run": RUN, "phase": "original", "roles": ["app"]}

    def setUp(self):
        self.data = inventory()
        # One pre-existing row of every other kind, so absence must preserve each.
        for rid, kind in enumerate(lease.INVENTORY[len(lease.DELETION_ORDER):], start=100):
            self.data[kind] = [resource(rid, "existing-" + kind, False)]
        self.manifest = {"run": RUN, "baseline": lease.baseline_from(self.data)}
        populate(self.data, "original", 4, 5)
        self.data["firewalls"] = [resource(8, PREFIX + "-firewall", applied_to=[])]
        self.data["ssh_keys"].append(resource(9, PREFIX + "-key"))
        self.api = FakeApi(self.data)

    def clean(self, phase="final", known=None):
        return lease.clean(self.api, self.manifest, phase, known or {}, deadline=time.monotonic() + 2, delay=0)

    def test_waits_for_the_provider_to_drop_a_deleted_server_from_the_firewall(self):
        firewall = self.data["firewalls"][0]
        firewall["applied_to"] = [{"type": "server", "server": {"id": 4}}]
        reads = []

        def get(kind, rid):
            if kind == "firewalls":
                reads.append(rid)
                if len(reads) == 3:
                    firewall["applied_to"] = []
            return FakeApi.get(self.api, kind, rid)

        self.api.get = get
        self.assertTrue(self.clean()["baselinePreserved"])
        self.assertGreater(len(reads), 3)  # the read that changed starts the round again
        self.assertEqual(self.data["firewalls"], [])

    def test_refuses_a_firewall_applied_to_anything_else(self):
        self.data["servers"] = self.data["servers"][:1]
        self.data["primary_ips"] = self.data["primary_ips"][:1]
        for entry in ({"type": "server", "server": {"id": 1}}, {"type": "label_selector", "label_selector": {"selector": "a"}}):
            self.data["firewalls"][0]["applied_to"] = [{"type": "server", "server": {"id": 4}}, entry]
            with self.assertRaisesRegex(lease.Rejected, "still applied"):
                self.clean()
        self.assertEqual(self.api.deleted, [])

    def test_a_firewall_that_never_clears_ends_at_the_deadline(self):
        self.data["firewalls"][0]["applied_to"] = [{"type": "server", "server": {"id": 4}}]
        with self.assertRaisesRegex(lease.Rejected, "deadline"):
            lease.clean(self.api, self.manifest, "final", {}, deadline=time.monotonic() + 0.2, delay=0.01)
        self.assertNotIn(("firewalls", 8), self.api.deleted)

    def stale(self, server_id=4, status=201, clears=True):
        """The provider keeps listing a server on the firewall after it left the server list."""
        firewall = self.data["firewalls"][0]
        firewall["applied_to"] = [{"type": "server", "server": {"id": server_id}}]
        calls, records = [], []

        def detach(firewall_id, server_ids):
            self.assertNotIn(server_id, [row["id"] for row in self.data["servers"]])
            calls.append((firewall_id, server_ids))
            if status != 201:
                return {"httpStatus": status, "response": "refused", "actions": []}
            if clears:
                firewall["applied_to"] = []
            return {"httpStatus": 201, "response": "{}", "actions": [77]}

        self.api.detach = detach
        self.api.action_status = lambda aid: "running" if aid == 77 else "success"  # never finishes
        return calls, records

    def clean_stale(self, records, detach_after=0, seconds=2, **extra):
        return lease.clean(self.api, self.manifest, "final", {}, deadline=time.monotonic() + seconds, delay=0.01,
                           detach_after=detach_after, record_detach=records.append, **extra)

    def test_detaches_the_runs_own_deleted_server_then_deletes_the_firewall(self):
        calls, records = self.stale()
        actions = []
        receipt = self.clean_stale(records, record_action=actions.append)  # detach action 77 is never waited for
        self.assertTrue(receipt["baselinePreserved"])
        self.assertEqual(calls, [(8, [4])])
        self.assertEqual(records, [{"firewall": 8, "servers": [4], "httpStatus": 201, "response": "{}", "actions": [77]}])
        self.assertNotIn(77, actions)
        self.assertIn(("firewalls", 8), self.api.deleted)
        self.assertIn(("ssh_keys", 9), self.api.deleted)

    def test_does_not_detach_before_the_retry_period(self):
        calls, records = self.stale()
        with self.assertRaisesRegex(lease.Rejected, "deadline elapsed .*still lists a deleted server"):
            self.clean_stale(records, detach_after=30, seconds=0.3)
        self.assertEqual((calls, records), ([], []))
        self.assertNotIn(("firewalls", 8), self.api.deleted)

    def test_refuses_to_detach_a_server_this_run_did_not_record(self):
        calls, records = self.stale(server_id=99)
        with self.assertRaisesRegex(lease.Rejected, "did not record as its own: 99"):
            self.clean_stale(records)
        self.assertEqual(calls, [])
        self.assertNotIn(("firewalls", 8), self.api.deleted)

    def test_does_not_detach_a_server_that_still_answers_by_its_id(self):
        calls, records = self.stale()
        ghost = next(row for row in self.data["servers"] if row["id"] == 4)
        self.api.get = lambda kind, rid: copy.deepcopy(ghost) if kind == "servers" and not any(
            row["id"] == rid for row in self.data["servers"]) else FakeApi.get(self.api, kind, rid)
        with self.assertRaisesRegex(lease.Rejected, "still answers by its ID"):
            self.clean_stale(records, seconds=0.3)
        self.assertEqual(calls, [])

    def test_a_refused_detach_is_recorded_asked_once_and_reported(self):
        calls, records = self.stale(status=422)
        with self.assertRaisesRegex(lease.Rejected, "detach request was answered HTTP 422"):
            self.clean_stale(records, seconds=0.3)
        self.assertEqual(len(calls), 1)
        self.assertEqual(records[0]["httpStatus"], 422)
        self.assertNotIn(("firewalls", 8), self.api.deleted)

    def test_the_detach_requires_the_runs_label_on_the_firewall(self):
        for labels in ({}, {lease.LABEL: "b" * 32}):
            firewall = {"id": 8, "labels": labels, "applied_to": [{"type": "server", "server": {"id": 4}}]}
            with self.assertRaisesRegex(lease.Rejected, "lease label"):
                lease.detach_deleted(None, RUN, firewall, {4})

    def test_a_resumed_cleanup_detaches_from_the_journal_and_records_the_answer(self):
        # As after the failed run: the server is long gone, only the run's own journal names it.
        self.data["servers"] = self.data["servers"][:1]
        self.data["primary_ips"] = self.data["primary_ips"][:1]
        calls, _ = self.stale()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lease.write_private(root / "final-owned-servers-4.json", {"kind": "servers", "id": 4})
            output = io.StringIO()
            with mock.patch.object(lease, "DETACH_AFTER_SECONDS", 0), contextlib.redirect_stdout(output):
                lines = []
                lease.cleanup_locked(self.api, self.manifest, root, "final", delay=0, note=lines.append)
            (record,) = [json.loads(path.read_text()) for path in root.glob("final-detach-*.json")]
            self.assertEqual((record["firewall"], record["servers"], record["httpStatus"]), (8, [4], 201))
            self.assertEqual((record["actions"], list(root.glob("final-action-77.json"))), ([77], []))
            self.assertEqual(output.getvalue(), "")  # stdout can be a protocol channel
            self.assertIn("HTTP 201", lines[0])
        self.assertEqual(calls, [(8, [4])])

    def test_the_retry_period_leaves_the_cleanup_time_to_finish(self):
        # After the wait there must be room to detach, delete the firewall and key, and read absence three times.
        self.assertLessEqual(lease.DETACH_AFTER_SECONDS + 120, lease.CLEANUP_SECONDS)

    def test_a_reader_that_is_gone_does_not_stop_the_cleanup(self):
        class Gone(io.StringIO):
            def write(self, _text):
                raise BrokenPipeError

        with contextlib.redirect_stdout(Gone()):
            lease.report("line")

    def test_shape_is_exact_and_original_only(self):
        self.assertEqual(lease.cohort_roles(self.CONFIG, "original"), ("app",))
        self.assertEqual(lease.cohort_roles({"run": RUN, "phase": "original"}, "original"), ("app", "relay"))
        self.assertEqual(lease.cohort_roles({"probeOnly": True}, "original"), ("relay",))
        for roles in (["relay"], ["app", "relay"], ["app", "app"], [], "app", ("app",), None, [["app"]]):
            with self.assertRaises(lease.Rejected):
                lease.cohort_roles({**self.CONFIG, "roles": roles}, "original")
        for phase in ("replacement", "foundation", "final"):
            with self.assertRaises(lease.Rejected):
                lease.cohort_roles(self.CONFIG, phase)
        with self.assertRaises(lease.Rejected):
            lease.cohort_roles({**self.CONFIG, "probeOnly": True}, "original")

    def test_review_binds_the_roles(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            write_reviewed_input(root, self.CONFIG, roles=["app"])
            self.assertEqual(lease.reviewed_roles(root, "original"), ("app",))
            for roles in (None, ["app", "relay"], ["relay"], []):
                write_reviewed_input(root, self.CONFIG, roles=roles)
                with self.assertRaisesRegex(lease.Rejected, "no longer matches"):
                    lease.reviewed_phase_input(root, "original")
            write_reviewed_input(root, {"run": RUN, "phase": "original"}, roles=["app"])
            with self.assertRaisesRegex(lease.Rejected, "no longer matches"):
                lease.reviewed_phase_input(root, "original")
            # The two existing shapes still read without a recorded roles key.
            write_reviewed_input(root, {"run": RUN, "phase": "original"})
            self.assertEqual(lease.reviewed_roles(root, "original"), ("app", "relay"))
            write_reviewed_input(root, {"run": RUN, "phase": "original", "probeOnly": True})
            self.assertEqual(lease.reviewed_roles(root, "original"), ("relay",))

    def test_cleanup_deletes_only_the_named_and_labelled_run_resources(self):
        receipt = self.clean(known={"servers": [4], "primary_ips": [5]})
        self.assertEqual(self.api.deleted, [("servers", 4), ("primary_ips", 5), ("firewalls", 8), ("ssh_keys", 9)])
        self.assertEqual(receipt["verifiedAbsent"], {"servers": [4], "primary_ips": [5],
                                                     "firewalls": [8], "ssh_keys": [9]})
        self.assertEqual((receipt["absenceReads"], receipt["baselinePreserved"]), (3, True))
        self.assertEqual(lease.baseline_from(self.data), self.manifest["baseline"])

    def test_ownership_needs_name_and_label_and_never_a_baseline_id(self):
        for change in ({"labels": {}}, {"name": PREFIX + "-original-other"},
                       {"labels": {lease.LABEL: "b" * 32}}):
            data = copy.deepcopy(self.data)
            data["servers"][1].update(change)
            owned, collisions = lease.select_owned(RUN, self.manifest["baseline"], data, "final")
            self.assertTrue(collisions)
            self.assertNotIn(4, [row["id"] for row in owned["servers"]])
            api = FakeApi(data)
            with self.assertRaises(lease.Rejected):
                lease.clean(api, self.manifest, "final", {"servers": [4]}, deadline=time.monotonic() + 2, delay=0)
            self.assertNotIn(("servers", 4), api.deleted)
        # Baseline rows given the run's exact name and label stay out of scope.
        for kind, name in (("servers", PREFIX + "-original-app"), ("primary_ips", PREFIX + "-original-app-ip"),
                           ("ssh_keys", PREFIX + "-key")):
            data = copy.deepcopy(self.data)
            data[kind][0].update(name=name, labels={lease.LABEL: RUN})
            _, collisions = lease.select_owned(RUN, self.manifest["baseline"], data, "final")
            self.assertTrue(collisions)
            api = FakeApi(data)
            with self.assertRaises(lease.Rejected):
                lease.clean(api, self.manifest, "final", {}, deadline=time.monotonic() + 2, delay=0)
            self.assertNotIn((kind, data[kind][0]["id"]), api.deleted)
            self.assertFalse(any(rid in (1, 2, 3) for _, rid in api.deleted))

    def test_absence_compares_every_inventory_kind_with_the_baseline(self):
        for kind in lease.INVENTORY:
            for extra in (resource(200, "unrecognized", False, assignee_id=None),
                          resource(200, PREFIX + "-" + kind, assignee_id=None)):
                data = copy.deepcopy(self.data)
                data[kind].append(extra)
                api = FakeApi(data)
                with self.assertRaises(lease.Rejected, msg=kind):
                    lease.clean(api, self.manifest, "final", {}, deadline=time.monotonic() + 2, delay=0)
                self.assertNotIn((kind, 200), api.deleted)

    def test_retire_original_refuses_the_single_host_cohort(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            lease.write_private(root / "original-created.json", {"servers": [4], "primary_ips": [5]})
            lease.write_private(root / "backup-verified.json", {"run": RUN, "verified": True, "servers": [4]})
            write_reviewed_input(root, self.CONFIG, roles=["app"])
            with self.assertRaisesRegex(lease.Rejected, "requires the reviewed two-role cohort"):
                lease.require_retirement_scope(root, self.manifest)
            write_reviewed_input(root, {"run": RUN, "phase": "original", "probeOnly": True})
            with self.assertRaisesRegex(lease.Rejected, "requires the reviewed two-role cohort"):
                lease.require_retirement_scope(root, self.manifest)
            # A pair review alone cannot retire an incomplete cohort.
            write_reviewed_input(root, {"run": RUN, "phase": "original"})
            with self.assertRaisesRegex(lease.Rejected, "off-host backup receipt"):
                lease.require_retirement_scope(root, self.manifest)

    def test_retirement_requires_both_backups_and_exact_original_identities(self):
        original = {"servers": [4, 6], "primary_ips": [5, 7], "firewalls": [], "ssh_keys": []}
        proof = backup_receipt([4, 6])
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            write_reviewed_input(root, {"run": RUN, "phase": "original"})

            def check(created=original, receipt=proof):
                for path, value in (("original-created.json", created), ("backup-verified.json", receipt)):
                    (root / path).unlink(missing_ok=True)
                    lease.write_private(root / path, value)
                return lease.require_retirement_scope(root, self.manifest)

            self.assertEqual(check(), original)
            for field in proof:
                with self.subTest(missing=field), self.assertRaises(lease.Rejected):
                    check(receipt={k: v for k, v in proof.items() if k != field})
            for field, value in (
                    ("phase", "replacement"), ("verified", 1), ("writersStopped", False),
                    ("servers", [6, 4]), ("pvc", {}), ("pvc", {**proof["pvc"], "volume": "missing"}),
                    ("protocolAssertions", 0), ("protocolAssertions", 198), ("protocolAssertions", 200.0), ("replicas", [True]),
                    ("replicas", [["ns", "--all", 1]]), ("replicas", [["ns", "name", True]]),
                    ("replicas", proof["replicas"] * 2),
                    ("idempotentBootstrap", False), ("servers", [6, 7]), ("run", "b" * 32),
                    ("repositoryConfigSha256", "short"), ("gatewaySignature", "x" * 64),
                    ("snapshots", {"gateway": "a" * 64, "relay": "a" * 64}),
                    ("snapshots", {"gateway": "a" * 64}), ("inputSha256", {"ca.pem": "c" * 64})):
                with self.subTest(field=field), self.assertRaises(lease.Rejected):
                    check(receipt={**proof, field: value})
            for changes in ({"servers": [1, 4]}, {"servers": [True, 6]}, {"primary_ips": [2, 5]},
                            {"primary_ips": [5, 5]}, {"firewalls": [8]}, {"ssh_keys": [9]}):
                with self.subTest(created=changes), self.assertRaises(lease.Rejected):
                    check({**original, **changes}, backup_receipt(changes.get("servers", proof["servers"])))
            check()
            path = root / "backup-verified.json"
            path.write_bytes(b'{"verified":false,' + path.read_bytes()[1:])
            with self.assertRaisesRegex(lease.Rejected, "duplicate JSON"):
                lease.require_retirement_scope(root, self.manifest)
            write_reviewed_input(root, {"run": "b" * 32, "phase": "original"})
            with self.assertRaisesRegex(lease.Rejected, "reviewed two-role"):
                check()


def page(endpoint, rows, number, last):
    return {endpoint: rows, "meta": {"pagination": {"page": number, "next_page": None if last else number + 1}}}


def location(name, available=True, deprecation=None, **fields):
    return {"id": 1, "name": name, "available": available, "recommended": False,
            "deprecation": deprecation, **fields}


def server_type(locations, type_id=111, name="cpx42", **fields):
    """The row the real API returns for GET /v1/server_types?name=cpx42 (2026-11): no `deprecated` key."""
    return {"architecture": "x86", "category": "regular_performance", "cores": 8, "cpu_type": "shared",
            "deprecation": None, "description": "CPX 42", "disk": 320, "id": type_id, "locations": locations,
            "memory": 16, "name": name, "prices": [], "storage_type": "local", **fields}


class RecordingOpener:
    """Stands in for urllib: answers GET listings from fixed pages and records every request's method and route."""

    def __init__(self, pages):
        self.pages = pages
        self.requests = []

    def open(self, request, timeout):
        route = request.full_url.removeprefix("https://api.hetzner.cloud/v1/")
        self.requests.append((request.get_method(), route, request.data))
        endpoint, _, query = route.partition("?")
        number = int(dict(part.split("=") for part in query.split("&"))["page"])
        body = json.dumps(self.pages[endpoint][number - 1]).encode()
        return io.BytesIO(body)


class FailingOpener:
    """Answers every request with an HTTP error carrying `body` (bytes, or a callable giving the stream)."""

    def __init__(self, status, body=b""):
        self.status, self.body, self.reads = status, body, []

    def open(self, request, timeout):
        stream = io.BytesIO(self.body)
        read1 = stream.read1
        stream.read1 = lambda *args: self.reads.append(args) or read1(*args)
        raise HTTPError(request.full_url, self.status, "x", {"X-Echo": "t" * 32}, stream)


class RequestFailureTest(unittest.TestCase):
    TOKEN = "t" * 32
    GONE = json.dumps({"error": {"code": "deprecated_api_endpoint", "message": "API functionality was removed",
                                 "details": {"announcement": "https://example.invalid/a"}}}).encode()

    def fail(self, status, body=b"", **kwargs):
        api = lease.Api(self.TOKEN)
        api.opener = FailingOpener(status, body)
        with self.assertRaises((lease.Rejected, lease.Retryable)) as caught:
            api.request("server_types", **kwargs)
        return caught.exception, api.opener

    def test_gone_names_status_and_code_only(self):
        error, opener = self.fail(410, self.GONE)
        self.assertIsInstance(error, lease.Rejected)
        self.assertEqual(str(error), "provider request failed (HTTP 410, deprecated_api_endpoint)")
        self.assertTrue(opener.reads)
        self.assertTrue(all(args[0] <= 1024 for args in opener.reads))
        self.assertIsNone(error.__cause__)

    def test_other_statuses(self):
        for status in (400, 401, 403, 404, 410, 422):
            with self.subTest(status=status):
                error, _ = self.fail(status)
                self.assertIsInstance(error, lease.Rejected)
                self.assertEqual(str(error), f"provider request failed (HTTP {status})")
        error, _ = self.fail(401, json.dumps({"error": {"code": "unauthorized"}}).encode())
        self.assertEqual(str(error), "provider request failed (HTTP 401, unauthorized)")

    def test_code_accepted_only_when_well_formed(self):
        for code in ("a", "a1_b2", "x" * 64):
            with self.subTest(code=code):
                body = json.dumps({"error": {"code": code}}).encode()
                self.assertEqual(str(self.fail(400, body)[0]), f"provider request failed (HTTP 400, {code})")
        hostile = ("bad code", "Upper", "x" * 65, "x" * 200, "line\nbreak", "a\n", "", "a-b", "t" * 32, 7, None,
                   ["a"], {"a": 1}, True)
        for code in hostile:
            with self.subTest(code=code):
                body = json.dumps({"error": {"code": code}}).encode()
                self.assertEqual(str(self.fail(400, body)[0]), "provider request failed (HTTP 400)")

    def test_unusable_bodies_give_the_status_only(self):
        big = json.dumps({"error": {"code": "abc", "message": "m" * lease.ERROR_BODY_LIMIT}}).encode()
        edge = json.dumps({"error": {"code": "abc"}}).encode()
        edge += b" " * (lease.ERROR_BODY_LIMIT - len(edge))
        cases = {"not json": b"<html>Bad</html>", "oversized": big, "empty": b"", "bytes": b"\xff\xfe",
                 "no error": b"{}", "error is a string": b'{"error": "abc"}', "list": b"[1]", "null": b"null",
                 "deep": b"[" * 3000 + b"]" * 3000, "no code": b'{"error": {"message": "x"}}'}
        for name, body in cases.items():
            with self.subTest(name=name):
                self.assertEqual(str(self.fail(403, body)[0]), "provider request failed (HTTP 403)")
        self.assertLess(len(cases["deep"]), lease.ERROR_BODY_LIMIT)
        self.assertEqual(len(edge), lease.ERROR_BODY_LIMIT)
        self.assertEqual(str(self.fail(403, edge)[0]), "provider request failed (HTTP 403, abc)")
        self.assertEqual(str(self.fail(403, edge + b" ")[0]), "provider request failed (HTTP 403)")

    def test_nothing_else_of_the_response_reaches_the_message(self):
        body = json.dumps({"error": {"code": "ok_code", "message": "Bearer " + self.TOKEN, "details": self.TOKEN}})
        text = str(self.fail(400, body.encode())[0])
        self.assertEqual(text, "provider request failed (HTTP 400, ok_code)")
        for code in (self.TOKEN, self.TOKEN.upper(), "x" + self.TOKEN):
            self.assertNotIn(self.TOKEN, str(self.fail(400, json.dumps({"error": {"code": code}}).encode())[0]))
        token = "q" * 8 + "r" * 11  # a lowercase token, so the provider echoing it back is a possible code
        api = lease.Api(token)
        api.opener = FailingOpener(400, json.dumps({"error": {"code": token}}).encode())
        with self.assertRaises(lease.Rejected) as caught:
            api.request("x")
        self.assertEqual(str(caught.exception), "provider request failed (HTTP 400)")

    def failing_api(self, status, stream, token=None):
        api = lease.Api(token or self.TOKEN)

        def open_(request, timeout):
            raise HTTPError(request.full_url, status, "x", {}, stream)
        api.opener = type("Opener", (), {"open": staticmethod(open_)})()
        return api

    def test_slow_body_cannot_hold_the_rejection(self):
        clock = [1000.0]
        reads = []

        class Drip:
            closed = False

            def close(self):
                pass

            def __init__(self, body):
                self.body = io.BytesIO(body)

            def read1(self, n=-1):
                reads.append(n)
                clock[0] += 1.0
                return self.body.read(1)

        body = json.dumps({"error": {"code": "slow_code"}}).encode()
        original = lease.time.monotonic
        lease.time.monotonic = lambda: clock[0]
        try:
            with self.assertRaises(lease.Rejected) as caught:
                self.failing_api(400, Drip(body)).request("x")
            self.assertEqual(str(caught.exception), "provider request failed (HTTP 400)")
            self.assertLessEqual(len(reads), int(lease.ERROR_BODY_SECONDS) + 1)
            # The same body, on a clock that barely moves, is read to the end.
            clock[0] = 1000.0
            tick = iter(range(10 ** 6))
            lease.time.monotonic = lambda: 1000.0 + next(tick) * 1e-6
            with self.assertRaises(lease.Rejected) as caught:
                self.failing_api(400, Drip(body)).request("x")
            self.assertEqual(str(caught.exception), "provider request failed (HTTP 400, slow_code)")
        finally:
            lease.time.monotonic = original

    def test_recursion_error_while_parsing_gives_the_status_only(self):
        # On this Python the C scanner does not run out of stack on any body under the cap (a balanced 4000-deep
        # one parses), so the parser is made to fail the way an older or smaller-stacked one does.
        def deep(_):
            raise RecursionError

        original = lease.json.loads
        lease.json.loads = deep
        try:
            with self.assertRaises(lease.Rejected) as caught:
                self.failing_api(400, io.BytesIO(self.GONE)).request("x")
        finally:
            lease.json.loads = original
        self.assertEqual(str(caught.exception), "provider request failed (HTTP 400)")

    def test_empty_and_truncated_bodies_return_promptly(self):
        clock = [1000.0]
        reads = []

        class Stream:
            closed = False

            def __init__(self, chunks):
                self.chunks = list(chunks)

            def close(self):
                pass

            def read1(self, n=-1):
                reads.append(n)
                clock[0] += 1.0
                return self.chunks.pop(0) if self.chunks else b""

        original = lease.time.monotonic
        lease.time.monotonic = lambda: clock[0]
        try:
            for chunks, count in (([], 1), ([b'{"error": {"code": "ab'], 2)):
                reads[:] = []
                with self.assertRaises(lease.Rejected) as caught:
                    self.failing_api(400, Stream(chunks)).request("x")
                self.assertEqual(str(caught.exception), "provider request failed (HTTP 400)")
                self.assertEqual(len(reads), count)
        finally:
            lease.time.monotonic = original

    def test_response_without_read1_gives_the_status_only(self):
        class Plain:
            closed = False

            def close(self):
                pass

            def read(self, n=-1):
                return self.GONE

        Plain.GONE = self.GONE
        for stream in (Plain(), None):
            with self.assertRaises(lease.Rejected) as caught:
                self.failing_api(400, stream).request("x")
            self.assertEqual(str(caught.exception), "provider request failed (HTTP 400)")

    def response(self, raw, drip=0.0):
        """A real http.client.HTTPResponse reading `raw` from a socketpair, optionally one byte per `drip` s."""
        mine, theirs = socket.socketpair()
        self.addCleanup(mine.close)

        def send():
            try:
                theirs.sendall(raw[:raw.index(b"\r\n\r\n") + 4] if drip else raw)
                for byte in (raw[raw.index(b"\r\n\r\n") + 4:] if drip else b""):
                    time.sleep(drip)
                    theirs.sendall(bytes([byte]))
            except OSError:
                pass
            finally:
                theirs.close()

        threading.Thread(target=send, daemon=True).start()
        response = http.client.HTTPResponse(mine)
        response.begin()
        return response

    def test_truncated_chunked_body_gives_the_status_only(self):
        raw = (b"HTTP/1.1 400 Bad\r\nTransfer-Encoding: chunked\r\n\r\n40\r\n" + b'{"error": {"code": "ab')
        with self.assertRaises(lease.Rejected) as caught:
            self.failing_api(400, self.response(raw)).request("x")
        self.assertEqual(str(caught.exception), "provider request failed (HTTP 400)")
        # The same response, complete, is read.
        body = json.dumps({"error": {"code": "chunky"}}).encode()
        raw = b"HTTP/1.1 400 Bad\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n0\r\n\r\n" % (len(body), body)
        with self.assertRaises(lease.Rejected) as caught:
            self.failing_api(400, self.response(raw)).request("x")
        self.assertEqual(str(caught.exception), "provider request failed (HTTP 400, chunky)")

    def test_a_dripping_socket_is_bounded_by_the_deadline(self):
        body = json.dumps({"error": {"code": "slow_code"}}).encode()
        raw = b"HTTP/1.1 400 Bad\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
        original = lease.ERROR_BODY_SECONDS
        lease.ERROR_BODY_SECONDS = 0.1
        try:
            response = self.response(raw, drip=0.02)
            started = time.monotonic()
            with self.assertRaises(lease.Rejected) as caught:
                self.failing_api(400, response).request("x")
            elapsed = time.monotonic() - started
        finally:
            lease.ERROR_BODY_SECONDS = original
        self.assertEqual(str(caught.exception), "provider request failed (HTTP 400)")
        # About 0.1 s of deadline plus one drip; reading to the end would take len(body) * 0.02 s (over 0.6 s).
        self.assertLess(elapsed, 0.4)

    def test_read_errors_give_the_status_only(self):
        class Broken:
            closed = False

            def close(self):
                pass

            def read1(self, n=-1):
                raise OSError("reset")

        with self.assertRaises(lease.Rejected) as caught:
            self.failing_api(403, Broken()).request("x")
        self.assertEqual(str(caught.exception), "provider request failed (HTTP 403)")

    def test_token_guard_both_directions(self):
        token = "q" * 8 + "r" * 11
        # Containing the token, and contained in it (whole, substring, prefix), in any case.
        for code in (token, "x" + token, token + "x", "qqqq", "q" * 8, token[3:12], token[:6], token[-5:]):
            with self.subTest(code=code):
                body = json.dumps({"error": {"code": code}}).encode()
                with self.assertRaises(lease.Rejected) as caught:
                    self.failing_api(400, io.BytesIO(body), token.upper()).request("x")
                self.assertEqual(str(caught.exception), "provider request failed (HTTP 400)")
        body = json.dumps({"error": {"code": "unauthorized"}}).encode()
        with self.assertRaises(lease.Rejected) as caught:
            self.failing_api(400, io.BytesIO(body), token).request("x")
        self.assertEqual(str(caught.exception), "provider request failed (HTTP 400, unauthorized)")

    def test_unchanged_classes(self):
        for status in (409, 423, 429, 500, 502, 503, 599):
            with self.subTest(status=status):
                error, opener = self.fail(status, self.GONE)
                self.assertIsInstance(error, lease.Retryable)
                self.assertEqual(str(error), "provider request retryable")
                self.assertEqual(opener.reads, [])
        for status in (400, 410, 600):
            self.assertIsInstance(self.fail(status)[0], lease.Rejected)
        api = lease.Api(self.TOKEN)
        api.opener = FailingOpener(404, self.GONE)
        self.assertIsNone(api.request("servers/1", missing=True))
        self.assertIsNone(api.request("servers/1", delete=True))
        error, _ = self.fail(404)
        self.assertEqual(str(error), "provider request failed (HTTP 404)")
        error, _ = self.fail(404, delete=False, missing=False)
        self.assertIsInstance(error, lease.Rejected)
        # 404 on a missing-allowed read does not excuse another status.
        error, _ = self.fail(403, missing=True)
        self.assertEqual(str(error), "provider request failed (HTTP 403)")

    def detach(self, status, body, token=None):
        api = lease.Api(token or self.TOKEN)
        seen = []

        class Answer(io.BytesIO):
            pass

        def open_(request, timeout):
            seen.append((request.get_method(), request.full_url, json.loads(request.data)))
            if status is None:
                raise OSError("boom " + api.token)
            if status >= 300:
                raise HTTPError(request.full_url, status, "x", {}, io.BytesIO(body))
            answer = Answer(body)
            answer.status = status
            return answer

        api.opener = type("Opener", (), {"open": staticmethod(open_)})()
        return api.detach(8, [4]), seen

    def test_detach_posts_the_servers_and_returns_status_text_and_actions(self):
        body = json.dumps({"actions": [{"id": 6, "status": "running"}]}).encode()
        answer, seen = self.detach(201, body)
        self.assertEqual(seen, [("POST", "https://api.hetzner.cloud/v1/firewalls/8/actions/remove_from_resources",
                                 {"remove_from": [{"type": "server", "server": {"id": 4}}]})])
        self.assertEqual(answer, {"httpStatus": 201, "response": body.decode(), "actions": [6]})

    def test_detach_reports_refusals_and_silence_without_raising(self):
        body = b'{"error": {"code": "firewall_already_removed", "message": "nothing to remove"}}'
        for status in (404, 409, 422, 500):
            answer, _ = self.detach(status, body)
            self.assertEqual(answer, {"httpStatus": status, "response": body.decode(), "actions": []})
        self.assertEqual(self.detach(None, b"")[0], {"httpStatus": None, "response": "", "actions": []})
        big = self.detach(422, b"m" * (lease.ERROR_BODY_LIMIT + 1))[0]
        self.assertEqual((big["httpStatus"], big["response"]), (422, ""))

    def test_detach_never_keeps_token_text(self):
        token = "q" * 8 + "r" * 8 + "s" * 8
        for echo in (token, token.upper(), "Bearer " + token[5:19]):
            for status in (201, 422):
                answer, _ = self.detach(status, json.dumps({"message": echo, "actions": []}).encode(), token)
                self.assertEqual(answer["response"], "(withheld: it repeats token text)")

    def test_connection_errors_stay_retryable(self):
        class Broken:
            def open(self, request, timeout):
                raise OSError("boom")
        api = lease.Api(self.TOKEN)
        api.opener = Broken()
        with self.assertRaisesRegex(lease.Retryable, "connection retryable"):
            api.request("x")


REAL_LOCATIONS = [location("fsn1"), location("nbg1"), location("hel1"), location("sin")]
REAL_LOCATIONS[1]["id"] = 2


class AvailabilityTest(unittest.TestCase):
    def api(self, rows=None, pages=None):
        if pages is None:
            pages = [page("server_types", [server_type(REAL_LOCATIONS)] if rows is None else rows, 1, True)]
        api = lease.Api("t" * 32)
        api.opener = RecordingOpener({"server_types": pages})
        return api

    def check(self, rows, text, where="nbg1"):
        with self.assertRaisesRegex(lease.Rejected, text):
            lease.availability(self.api(rows), "cpx42", where)

    def test_available_in_the_location(self):
        api = self.api()
        found = lease.availability(api, "cpx42", "nbg1")
        self.assertEqual(found, {"serverType": "cpx42", "location": "nbg1", "serverTypeId": 111, "deprecated": []})
        self.assertEqual(lease.availability(self.api(), "cpx42", "sin")["location"], "sin")
        self.assertEqual([route for _, route, _ in api.opener.requests],
                         ["server_types?name=cpx42&per_page=50&page=1"])

    def test_never_requests_datacenters(self):
        for where in ("nbg1", "ash"):
            api = self.api()
            try:
                lease.availability(api, "cpx42", where)
            except lease.Rejected:
                pass
            self.assertTrue(api.opener.requests)
            for _, route, _ in api.opener.requests:
                self.assertTrue(route.startswith("server_types?"), route)

    def test_location_absent(self):
        self.check([server_type([location("fsn1"), location("hel1")])], "not offered in location")
        self.check([server_type([])], "not offered in location")
        self.check(None, "not offered in location", "ash")

    def test_location_not_available_now(self):
        self.check([server_type([location("fsn1"), location("nbg1", False)])], "not available now in location")

    def test_availability_must_be_a_bool(self):
        for value in (1, "true", None, 0, [True]):
            with self.subTest(value=value):
                self.check([server_type([location("nbg1", value)])], "location entry rejected")
        self.check([server_type([{"name": "nbg1"}])], "location entry rejected")

    def test_locations_must_be_a_list_of_entries(self):
        for value in (None, {}, "nbg1", {"nbg1": True}):
            with self.subTest(value=value):
                self.check([server_type(value)], "locations rejected")
        row = server_type([])
        del row["locations"]
        with self.assertRaises(KeyError):
            lease.availability(self.api([row]), "cpx42", "nbg1")
        for entry in ("nbg1", 7, None, ["nbg1", True]):
            with self.subTest(entry=entry):
                self.check([server_type([location("fsn1"), entry])], "location entry rejected")
        for name in (7, None, "NBG1", "nbg1 ", "nbg123", "n", "nbg-1"):
            with self.subTest(name=name):
                self.check([server_type([location("nbg1"), location(name)])], "location entry rejected")

    def test_duplicate_location_entries(self):
        self.check([server_type([location("nbg1"), location("nbg1")])], "listed twice")
        self.check([server_type([location("nbg1", False), location("nbg1")])], "listed twice")
        # A duplicate of another location does not matter to this question.
        self.assertEqual(lease.availability(self.api([server_type([location("nbg1"), location("fsn1"),
                                                                    location("fsn1")])]), "cpx42", "nbg1")["location"],
                         "nbg1")

    def test_unknown_or_ambiguous_type(self):
        for rows in ([], [server_type(REAL_LOCATIONS), server_type(REAL_LOCATIONS, 112)],
                     [server_type(REAL_LOCATIONS, 9, "cpx22")]):
            with self.subTest(rows=len(rows)):
                self.check(rows, "unknown")

    def test_deprecation_is_reported_not_refused(self):
        note = {"announced": "2026-12-01T00:00:00Z", "unavailable_after": "2027-03-01T00:00:00Z"}
        found = lease.availability(self.api([server_type([location("nbg1", deprecation=note)])]), "cpx42", "nbg1")
        self.assertEqual(found["deprecated"], ["location"])
        found = lease.availability(self.api([server_type([location("nbg1")], deprecation=note)]), "cpx42", "nbg1")
        self.assertEqual(found["deprecated"], ["server type"])
        found = lease.availability(self.api([server_type([location("nbg1", deprecation=note)], deprecation=note)]),
                                   "cpx42", "nbg1")
        self.assertEqual(found["deprecated"], ["server type", "location"])
        # Only the asked location's deprecation counts.
        found = lease.availability(self.api([server_type([location("nbg1"), location("fsn1", deprecation=note)])]),
                                   "cpx42", "nbg1")
        self.assertEqual(found["deprecated"], [])

    def test_any_deprecation_other_than_none_is_reported(self):
        for value, reported in ((None, False), ("missing", False), ({}, True), (False, True), (0, True),
                                ({"announced": "2026-12-01T00:00:00Z"}, True)):
            for where in ("server type", "location"):
                with self.subTest(value=value, where=where):
                    entry, row = location("nbg1"), server_type([])
                    target = row if where == "server type" else entry
                    if value == "missing":
                        del target["deprecation"]
                    else:
                        target["deprecation"] = value
                    row["locations"] = [entry]
                    found = lease.availability(self.api([row]), "cpx42", "nbg1")
                    self.assertEqual(found["deprecated"], [where] if reported else [])

    def test_malformed_responses_refused(self):
        bad = (
            [{"server_types": {}, "meta": {"pagination": {"next_page": None}}}],
            [{"server_types": []}],
            [page("server_types", [], 1, False) | {"meta": {"pagination": {"next_page": 7}}}],
            [page("server_types", [server_type(REAL_LOCATIONS, 0)], 1, True)],
            [page("server_types", [server_type(REAL_LOCATIONS, True)], 1, True)],
        )
        for pages in bad:
            with self.subTest(pages=pages), self.assertRaises((lease.Rejected, KeyError, TypeError)):
                lease.availability(self.api(pages=pages), "cpx42", "nbg1")
        for kind, where in (("cpx42; x", "nbg1"), ("cpx42", "nbg1; x"), ("cpx42", "NBG1"), ("cpx42", "nb"),
                            ("cpx42", "nbg123")):
            with self.subTest(kind=kind, where=where), self.assertRaisesRegex(lease.Rejected, "query rejected"):
                lease.availability(self.api(pages=[]), kind, where)

    def test_pagination_is_followed(self):
        api = self.api(pages=[page("server_types", [server_type(REAL_LOCATIONS, 9, "cpx22")], 1, False),
                              page("server_types", [server_type(REAL_LOCATIONS, 8, "cpx32")], 2, False),
                              page("server_types", [server_type(REAL_LOCATIONS)], 3, True)])
        self.assertEqual(lease.availability(api, "cpx42", "nbg1")["serverTypeId"], 111)
        routes = [route for _, route, _ in api.opener.requests]
        self.assertEqual(routes, [f"server_types?name=cpx42&per_page=50&page={n}" for n in (1, 2, 3)])

    def test_duplicate_row_on_a_later_page_is_ambiguous(self):
        api = self.api(pages=[page("server_types", [server_type(REAL_LOCATIONS)], 1, False),
                              page("server_types", [server_type(REAL_LOCATIONS, 112)], 2, True)])
        with self.assertRaisesRegex(lease.Rejected, "unknown"):
            lease.availability(api, "cpx42", "nbg1")

    def test_issues_get_requests_only(self):
        api = self.api()
        lease.availability(api, "cpx42", "nbg1")
        api2 = self.api([server_type([location("nbg1", False)])])
        with self.assertRaises(lease.Rejected):
            lease.availability(api2, "cpx42", "nbg1")
        requests = api.opener.requests + api2.opener.requests
        self.assertTrue(requests)
        self.assertEqual({(method, data) for method, _, data in requests}, {("GET", None)})

    def test_main_availability_writes_nothing(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name) / "run"
            root.mkdir(mode=0o700)
            token = Path(name) / "token"
            token.write_text("t" * 32)
            token.chmod(0o600)
            calls = []
            original = lease.availability
            lease.availability = lambda api, kind, where: calls.append((kind, where)) or {
                "serverType": kind, "location": where, "serverTypeId": 1, "deprecated": ["location"]}
            argv = sys.argv
            sys.argv = ["rehearsal_lease.py", "availability", "--directory", str(root), "--credential-file",
                        str(token), "--server-type", "cpx42", "--location", "nbg1"]
            try:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(lease.main(), 0)
                self.assertEqual(out.getvalue().splitlines(), [
                    "Server type cpx42 available in nbg1.", "Note: the provider marks the location as deprecated."])
                lease.availability = lambda *_: (_ for _ in ()).throw(lease.Rejected("server type not offered in location"))
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(lease.main(), 1)
                self.assertIn("Availability check refused: server type not offered in location.", err.getvalue())
                # A clean-up shows this tool's own refusal text, and nothing of any other error.
                sys.argv = ["rehearsal_lease.py", "cleanup", "--directory", str(root), "--credential-file", str(token)]
                lease.write_private(root / "lease.json", {"schema": 1, "credentialSha256": hashlib.sha256(
                    token.read_bytes().strip()).hexdigest()})
                locked = lease.cleanup_locked
                for error, shown in ((lease.Rejected("firewall is still applied"), True),
                                     (ValueError("private words"), False)):
                    lease.cleanup_locked = mock.Mock(side_effect=error)
                    try:
                        with contextlib.redirect_stderr(io.StringIO()) as err:
                            self.assertEqual(lease.main(), 1)
                    finally:
                        lease.cleanup_locked = locked
                    self.assertEqual("Refused: firewall is still applied." in err.getvalue(), shown)
                    self.assertNotIn("private words", err.getvalue())
                (root / "lease.json").unlink()
                (root / "lock").unlink()
            finally:
                lease.availability = original
                sys.argv = argv
            self.assertEqual(calls, [("cpx42", "nbg1")])
            self.assertEqual(list(root.iterdir()), [], "availability wrote into the run directory")


if __name__ == "__main__":
    unittest.main()
