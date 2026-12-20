"""Strict scoped acceptance and durable event-ID idempotency."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import monitor_receive


class ReceiverTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.root.chmod(0o700)
        self.database = self.root / "receiver.sqlite"
        self.token = b"synthetic-receiver-token-0123456789"
        self.events = [
            {"event_id": "fixture:evaluate:1", "incident_id": "fixture:evaluate:1", "subject": "host-health",
             "phase": "opened", "reason": "host_failed", "observed_at": 1800000000},
            {"event_id": "fixture:evaluate:2", "incident_id": "fixture:evaluate:2", "subject": "https/origin/home",
             "phase": "opened", "reason": "https_failed", "observed_at": 1800000000},
        ]
        self.body = json.dumps({"schema": 1, "monitor": "fixture", "source": "evaluate",
                                "events": self.events}, separators=(",", ":")).encode()

    def accept(self, body=None, **kwargs):
        return monitor_receive.accept_once(
            self.body if body is None else body, "Bearer " + self.token.decode(), token=self.token,
            monitor="fixture", source="evaluate", database=self.database, **kwargs,
        )

    def test_probe_envelope_rejects_private_host_and_watcher_subjects(self):
        event = dict(self.events[1], event_id="edge-demo:probe:1", incident_id="edge-demo:probe:1")
        for subject, reason in (("https/private/home", "https_failed"), ("host-health", "host_failed"),
                                ("checker-heartbeat", "heartbeat_stale")):
            body = json.dumps({"schema": 1, "monitor": "edge-demo", "source": "probe",
                               "events": [dict(event, subject=subject, reason=reason)]}).encode()
            with self.subTest(subject=subject), self.assertRaises(monitor_receive.ReceiveError):
                monitor_receive.accept_once(body, "Bearer " + self.token.decode(), token=self.token,
                                            monitor="edge-demo", source="probe", database=self.database)
        self.assertFalse(self.database.exists())

    def test_exact_scope_commit_and_identical_retry_return_durable_receipt(self):
        expected = {"schema": 1, "durable": True,
                    "acceptedEventIds": [event["event_id"] for event in self.events]}
        self.assertEqual(self.accept(), expected)
        self.assertEqual(self.accept(), expected)
        with closing(sqlite3.connect(self.database)) as db, db:
            self.assertEqual(db.execute("select count(*) from accepted_events").fetchone()[0], 2)

    def test_evaluator_recovery_and_watcher_batches_are_valid(self):
        recovered = {"event_id": "fixture:evaluate:9", "incident_id": "fixture:evaluate:4",
                     "subject": "host-health", "phase": "recovered", "reason": "healthy",
                     "observed_at": 1800000001}
        body = json.dumps({"schema": 1, "monitor": "fixture", "source": "evaluate",
                           "events": [recovered]}, separators=(",", ":")).encode()
        receipt = self.accept(body)
        self.assertEqual(receipt["acceptedEventIds"], [recovered["event_id"]])
        watcher = {"event_id": "fixture:watch:1", "incident_id": "fixture:watch:1",
                   "subject": "checker-heartbeat", "phase": "opened", "reason": "heartbeat_stale",
                   "observed_at": 1800000002}
        body = json.dumps({"schema": 1, "monitor": "fixture", "source": "watch",
                           "events": [watcher]}, separators=(",", ":")).encode()
        receipt = monitor_receive.accept_once(
            body, "Bearer " + self.token.decode(), token=self.token, monitor="fixture",
            source="watch", database=self.database,
        )
        self.assertEqual(receipt["acceptedEventIds"], [watcher["event_id"]])

    def test_wrong_token_monitor_or_source_cannot_commit(self):
        for token, monitor, source in ((b"different-receiver-token-012345", "fixture", "evaluate"),
                                       (self.token, "other", "evaluate"), (self.token, "fixture", "watch")):
            with self.subTest(monitor=monitor, source=source):
                with self.assertRaises(monitor_receive.ReceiveError):
                    monitor_receive.accept_once(
                        self.body, "Bearer " + token.decode(), token=self.token, monitor=monitor,
                        source=source, database=self.database,
                    )
        self.assertFalse(self.database.exists())

    def test_same_event_id_with_changed_payload_is_rejected_atomically(self):
        accepted = [self.events[0], dict(self.events[1], event_id="fixture:evaluate:3",
                                         incident_id="fixture:evaluate:3")]
        original_body = json.dumps({"schema": 1, "monitor": "fixture", "source": "evaluate",
                                    "events": accepted}, separators=(",", ":")).encode()
        self.accept(original_body)
        new_event = {"event_id": "fixture:evaluate:2", "incident_id": "fixture:evaluate:2",
                     "subject": "host-capacity", "phase": "opened", "reason": "space_low",
                     "observed_at": 1800000000}
        changed = dict(accepted[1], reason="probe_observation_missing")
        body = json.dumps({"schema": 1, "monitor": "fixture", "source": "evaluate",
                           "events": [new_event, changed]}, separators=(",", ":")).encode()
        with self.assertRaisesRegex(monitor_receive.ReceiveError, "payload conflict"):
            self.accept(body)
        with closing(sqlite3.connect(self.database)) as db, db:
            rows = db.execute("select event_id, payload from accepted_events order by event_id").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(json.loads(rows[0][1])["reason"], "host_failed")
        self.assertEqual([row[0] for row in rows], ["fixture:evaluate:1", "fixture:evaluate:3"])

    def test_storage_failure_prevents_receipt_and_retry_is_safe(self):
        from unittest.mock import patch
        with patch.object(monitor_receive.os, "fsync", side_effect=OSError()):
            with self.assertRaises(monitor_receive.ReceiveError):
                self.accept()
        self.assertEqual(self.accept()["acceptedEventIds"], [event["event_id"] for event in self.events])
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM accepted_events").fetchone()[0], 2)

    def test_cross_scope_and_invalid_fields_never_reach_storage(self):
        for changes in ({"subject": []}, {"event_id": "fixture:evaluate:" + "9" * 30},
                        {"subject": "checker-heartbeat", "reason": "heartbeat_stale"}, {"phase": "unknown"}):
            batch = json.loads(self.body)
            batch["events"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(monitor_receive.ReceiveError):
                self.accept(json.dumps(batch).encode())
        self.assertFalse(self.database.exists())

    def test_malformed_or_oversized_batches_are_rejected(self):
        with self.assertRaises(monitor_receive.ReceiveError):
            self.accept(self.body + b" " * monitor_receive.MAX_BODY)
        duplicate = b'{"schema":1,"schema":1,"monitor":"fixture","source":"evaluate","events":[]}'
        with self.assertRaises(monitor_receive.ReceiveError):
            self.accept(duplicate)
        for field_value in ([], "bad", True):
            malformed = dict(self.events[0], observed_at=field_value)
            body = json.dumps({"schema": 1, "monitor": "fixture", "source": "evaluate",
                               "events": [malformed]}, separators=(",", ":")).encode()
            with self.subTest(timestamp=field_value), self.assertRaises(monitor_receive.ReceiveError):
                self.accept(body)
        malformed = dict(self.events[0], event_id=[])
        body = json.dumps({"schema": 1, "monitor": "fixture", "source": "evaluate",
                           "events": [malformed]}, separators=(",", ":")).encode()
        with self.assertRaises(monitor_receive.ReceiveError):
            self.accept(body)
        self.assertFalse(self.database.exists())


if __name__ == "__main__":
    unittest.main()
