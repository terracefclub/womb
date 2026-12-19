import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[2] / "tools" / "maintenance-collisions.py"
spec = importlib.util.spec_from_file_location("maintenance_collisions", SCRIPT)
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


class MaintenanceCollisionTests(unittest.TestCase):
    def test_shipped_defaults_are_disjoint(self):
        schedules = check.load_schedules(Path(__file__).resolve().parents[2] / "platform/maintenance.json")
        timers = [(v["calendar"], check.duration_seconds(v["jitter"]) + check.duration_seconds(v["accuracy"]))
                  for v in schedules.values()]
        for i, (calendar, duration) in enumerate(timers):
            for other_calendar, other_duration in timers[i + 1:]:
                self.assertFalse(check.windows_overlap(calendar, duration, other_calendar, other_duration))

    def test_overlapping_default_style_windows_are_detected(self):
        self.assertTrue(check.windows_overlap("*-*-* 03:15:00", 11 * 60,
                                             "*-*-* 03:26:00", 60))

    def test_disjoint_windows(self):
        self.assertFalse(check.windows_overlap("*-*-* 03:15:00", 10 * 60,
                                              "*-*-* 03:30:00", 60))

    def test_midnight_wrap(self):
        self.assertTrue(check.windows_overlap("*-*-* 23:50:00", 20 * 60,
                                             "*-*-* 00:05:00", 0))

    def test_week_boundary_wrap(self):
        self.assertTrue(check.windows_overlap("Sun *-*-* 23:50:00", 20 * 60,
                                             "Mon *-*-* 00:05:00", 0))

    def test_exact_week_boundary_wrap(self):
        self.assertTrue(check.windows_overlap("Sun *-*-* 23:59:00", 60,
                                             "Mon *-*-* 00:00:00", 0))

    def test_unsupported_calendar_fails_closed(self):
        with self.assertRaises(ValueError):
            check.weekly_starts("hourly")

    def test_duration_of_a_week_or_more_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "less than one week"):
            check.weekly_segments("*-*-* 03:15:00", check.WEEK)

    def test_missing_or_unexpected_key_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedules.json"
            path.write_text(json.dumps({"backup": {}}))
            with self.assertRaises(ValueError):
                check.load_schedules(path)

    def test_malformed_json_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedules.json"
            path.write_text("{")
            with self.assertRaises(ValueError):
                check.load_schedules(path)

    def test_duplicate_json_key_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "schedules.json"
            path.write_text('{"backup": {}, "backup": {}, "backupCheck": {}, "cmsSweep": {}}')
            with self.assertRaises(ValueError):
                check.load_schedules(path)


if __name__ == "__main__":
    unittest.main()
