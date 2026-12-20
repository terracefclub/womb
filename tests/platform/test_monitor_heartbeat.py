"""Synthetic paired-heartbeat persistence, replay and expiry tests."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import monitor_heartbeat as heartbeat

MONITOR = "synthetic-pair"
RUN = "a" * 32
START = 1000
END = 1300
AGE = 60


class HeartbeatTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir="/tmp")
        self.root = Path(self.temp.name).resolve()
        self.root.chmod(0o700)
        self.state = self.root / "heartbeat.json"

    def tearDown(self):
        self.temp.cleanup()

    def payload(self, sequence, observed):
        return {"schema": 1, "monitor": MONITOR, "pair_run": RUN, "sequence": sequence, "observed_at": observed}

    def accept(self, seq=1, observed=START + 1, now=START + 1):
        return heartbeat.accept_heartbeat(
            self.state,
            self.payload(seq, observed),
            monitor=MONITOR,
            pair_run=RUN,
            not_before=START,
            expires_at=END,
            now=now,
        )

    def evaluate(self, now):
        return heartbeat.evaluate_heartbeat(
            self.state, monitor=MONITOR, pair_run=RUN, not_before=START, expires_at=END, now=now, max_age=AGE
        )["status"]

    def test_fresh_then_stale_is_durable_and_privacy_safe(self):
        self.assertEqual(self.evaluate(START), "missing")
        accepted = self.accept()
        self.assertEqual(accepted, {"accepted": True, "sequence": 1})
        self.assertEqual(self.evaluate(START + AGE - 1), "fresh")
        self.assertEqual(self.evaluate(START + AGE + 1), "stale")
        self.assertEqual(
            set(json.loads(self.state.read_text())), {"schema", "monitor", "pair_run", "sequence", "observed_at"}
        )
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

    def test_pair_expiration_is_intentionally_inactive_and_receiver_rejects_late_heartbeat(self):
        self.accept()
        self.assertEqual(self.evaluate(END), "expired")
        with self.assertRaises(heartbeat.HeartbeatError):
            self.accept(2, END, END)
        self.assertEqual(self.evaluate(END + 1000), "expired")

    def test_not_started_window_and_future_data(self):
        self.assertEqual(self.evaluate(START - 1), "not_started")
        with self.assertRaises(heartbeat.HeartbeatError):
            self.accept(1, START + 5, START + 4)

    def test_replay_and_non_monotonic_observation_refused(self):
        self.accept(2, START + 2, START + 2)
        with self.assertRaises(heartbeat.HeartbeatError):
            self.accept(2, START + 3, START + 3)
        with self.assertRaises(heartbeat.HeartbeatError):
            self.accept(3, START + 1, START + 4)
        self.assertEqual(heartbeat._load(self.state)["sequence"], 2)

    def test_prior_window_and_invalid_stored_types_fail_closed(self):
        self.accept()
        self.assertEqual(
            heartbeat.evaluate_heartbeat(
                self.state,
                monitor=MONITOR,
                pair_run=RUN,
                not_before=START + 2,
                expires_at=END,
                now=START + 3,
                max_age=AGE,
            )["status"],
            "invalid",
        )
        for key, bad in (
            ("schema", True),
            ("sequence", True),
            ("sequence", 2**53),
            ("observed_at", True),
            ("observed_at", END),
            ("observed_at", 2**53),
        ):
            with self.subTest(key=key, bad=bad):
                record = self.payload(1, START + 1)
                record[key] = bad
                self.state.write_text(json.dumps(record))
                self.assertEqual(self.evaluate(START + 3), "invalid")

    def test_lost_acknowledgement_blocks_replay(self):
        with mock.patch.object(heartbeat.os, "fsync", side_effect=[None, OSError("directory failed")]):
            with self.assertRaises(heartbeat.HeartbeatError):
                self.accept()
        self.assertEqual(self.evaluate(START + 2), "fresh")
        with self.assertRaises(heartbeat.HeartbeatError):
            self.accept()

    def test_receiver_write_failure_does_not_advance_durable_receipt(self):
        with mock.patch.object(heartbeat, "_save", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(heartbeat.HeartbeatError):
                self.accept()
        self.assertFalse(self.state.exists())

    def test_invalid_scope_and_corrupt_state_fail_closed(self):
        with self.assertRaises(heartbeat.HeartbeatError):
            heartbeat.accept_heartbeat(
                self.state,
                self.payload(1, START + 1),
                monitor="other",
                pair_run=RUN,
                not_before=START,
                expires_at=END,
                now=START + 1,
            )
        self.state.write_text("not-json")
        self.state.chmod(0o600)
        self.assertEqual(self.evaluate(START + 3), "invalid")


if __name__ == "__main__":
    unittest.main()
