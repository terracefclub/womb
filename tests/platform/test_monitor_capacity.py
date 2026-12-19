"""End-to-end capacity state, forecasts and incident lifecycle."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import monitor_capacity as capacity
import monitor_incidents as incidents


class CapacityTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.state = Path(d.name) / "monitor"
        self.probes = Path(d.name) / "probes"
        self.probes.write_text(json.dumps([{"id": "app", "surface": "origin", "expected_status": 200,
                                           "status": 200, "https": "ok", "tls": "ok"}]))
        self.args = ["--monitor", "app", "--state", str(self.state)]
        self.now = 1800000000

    def run_cmd(self, *args):
        output = io.StringIO()
        with patch.object(incidents.time, "time", return_value=self.now), contextlib.redirect_stdout(output):
            self.assertEqual(incidents.main([*args, *self.args]), 0)
        return json.loads(output.getvalue())

    def observe(self, free, total=1000, device=7, enable=False):
        with patch.object(capacity, "sample", side_effect=OSError if free is None else None,
                          return_value=[self.now, device, total, free]):
            return self.run_cmd("evaluate", "--health-exit", "0", "--probe", str(self.probes),
                                *(["--capacity"] if enable else []))

    def test_existing_inventory_upgrade_drain_ack_and_heartbeat(self):
        self.assertNotIn("capacity", self.observe(50))
        events = self.observe(100, enable=True)["events"]
        self.assertEqual([e["reason"] for e in events], ["space_low"])
        self.assertEqual(self.observe(100)["events"], [])
        self.assertEqual(self.observe(None)["events"], [])
        recovered = self.observe(500)["events"]
        self.assertEqual(recovered[0]["incident_id"], events[0]["event_id"])
        self.assertEqual(self.run_cmd("drain")["events"], events + recovered)
        self.assertEqual(self.run_cmd("drain", "--ack-event", events[0]["event_id"])["events"], recovered)
        self.assertIsNone(incidents.heartbeat_signal(self.state, "app", 60, self.now))

    def test_consistent_growth_only_alerts_with_enough_history(self):
        for i in range(7):
            result = self.observe(600 - 50 * i, enable=i == 0)
            if i < 6:
                self.assertIsNone(result["capacity"]["forecast"])
                self.assertEqual(result["events"], [])
            self.now += capacity.DAY
        self.assertEqual(result["capacity"]["forecast"], {"days": 6, "earliest": 6, "latest": 6})
        self.assertEqual([e["reason"] for e in result["events"]], ["space_forecast"])
        self.assertEqual(self.observe(250)["events"], [])
        self.assertEqual(self.observe(90)["events"], [])

    def test_bad_stats_are_distinct_from_healthy(self):
        self.assertEqual(self.observe(None, enable=True)["events"][0]["reason"], "capacity_unavailable")
        self.assertEqual(self.observe(1300)["capacity"], {"status": "unavailable"})
        self.assertEqual(self.observe(500)["events"][0]["phase"], "recovered")

    def test_sparse_noisy_flat_or_recovering_history(self):
        for values in ([300] * 7, [300 + 10*i for i in range(7)], [800, 300, 770, 280, 790, 320, 350]):
            rows = [[self.now + i * capacity.DAY, 1, 1000, v] for i, v in enumerate(values)]
            self.assertIsNone(capacity.forecast(rows, values[-1]))
        with self.assertRaises(ValueError):
            capacity.validate([[self.now, 1, 500, True]], self.now)
        with self.assertRaises(ValueError):
            capacity.validate([[self.now - 1, 1, 500, 9], [self.now, 1, 500, 9]], self.now)

    def test_history_bound_resampling_and_device_reset(self):
        for i in range(18):
            self.observe(700-i, enable=i == 0)
            self.now += capacity.DAY
        self.assertEqual(self.observe(680)["capacity"]["samples"], capacity.LIMIT)
        self.assertEqual(self.observe(680, device=8)["capacity"]["samples"], 1)
        self.now += capacity.DAY
        self.assertEqual(self.observe(660, device=8)["capacity"]["samples"], 2)
        self.assertEqual(self.observe(690, device=8, total=1100)["capacity"]["samples"], 1)
        self.now += 3 * capacity.DAY
        self.assertEqual(self.observe(670, device=8, total=1100)["capacity"]["samples"], 1)


if __name__ == "__main__":
    unittest.main()
