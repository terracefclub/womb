"""Check the shipped timer contract and native monitoring signals without services or a network."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import re
import runpy
import shlex
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_terrace_production as production

ROOT = Path(__file__).resolve().parents[2]
PLATFORM = ROOT / "platform"
sys.path.insert(0, str(ROOT / "tools"))
import monitor_collect
import monitor_incidents

timer = runpy.run_path(str(ROOT / "tools/maintenance-collisions.py"))
SCHEDULES = timer["load_schedules"](PLATFORM / "maintenance.json")
BACKUP = (PLATFORM / "backup.nix").read_text()
WEBSITE = (PLATFORM / "website.nix").read_text()
IDENTITY = (PLATFORM / "identity.nix").read_text()
BASE = 1_800_000_000


def definition(source, name):
    pattern = rf"^( *){re.escape(name)} = [^{{\n]*\{{\n"
    match = re.search(pattern, source, re.MULTILINE)
    if match is None:
        raise AssertionError(f"Missing Nix definition: {name}")
    return source[match.end():].split(f"\n{match[1]}}};", 1)[0]


def setting(block, name):
    return re.findall(rf"^\s*{re.escape(name)}\s*=\s*([^;]+);$", block, re.MULTILINE)[0]


def age_limit():
    assert setting(definition(BACKUP, "staleAfterHours"), "default") == "cfg.recovery.maxDataLossHours + 2"
    return (int(setting(definition(BACKUP, "maxDataLossHours"), "default")) + 2) * 3600


def window(name):
    entry = SCHEDULES[name]
    duration = timer["duration_seconds"](entry["jitter"]) + timer["duration_seconds"](entry["accuracy"])
    return [(start, start + duration) for start in timer["weekly_starts"](entry["calendar"])]


class TimerContractTest(unittest.TestCase):
    def test_calendar_defaults_and_service_runtimes(self):
        bindings = (
            (BACKUP, "terrace-backup", "backup", "cfg.schedule"),
            (BACKUP, "terrace-backup-check", "backupCheck", "cfg.check.schedule"),
            (WEBSITE, "terrace-cms-sweep", "cmsSweep", "cfg.sweepSchedule"),
        )
        for source, unit, data, calendar in bindings:
            with self.subTest(unit=unit):
                self.assertIn(f"default = maintenance.{data}.calendar;", source)
                block = definition(source, "systemd.timers." + unit)
                self.assertEqual(setting(block, "OnCalendar"), calendar)
                self.assertEqual(setting(block, "RandomizedDelaySec"), f"maintenance.{data}.jitter")
                self.assertEqual(setting(block, "AccuracySec"), f"maintenance.{data}.accuracy")
                self.assertEqual(setting(block, "Persistent"), "true")

        backup, sweep, check = window("backup"), window("cmsSweep"), window("backupCheck")
        self.assertEqual(backup[0], (3 * 3600 + 15 * 60, 3 * 3600 + 26 * 60))
        self.assertEqual(sweep[0], (3 * 3600 + 30 * 60, 3 * 3600 + 31 * 60))
        self.assertEqual(check, [(6 * 86400 + 5 * 3600 + 30 * 60, 6 * 86400 + 6 * 3600 + 60)])
        self.assertEqual(sweep[0][0] - backup[0][1], 4 * 60)
        self.assertEqual(setting(definition(BACKUP, "systemd.timers.terrace-backup-freshness"), "OnCalendar"), '"hourly"')
        for unit in ("terrace-backup", "terrace-backup-check"):
            self.assertEqual(setting(definition(BACKUP, "systemd.services." + unit), "TimeoutStartSec"), '"6h"')
        self.assertEqual((PLATFORM / "backup/backup.sh").read_text().count('flock -w 3600 9'), 3)
        self.assertGreater(backup[-1][1] + 6 * 3600, check[0][0])
        self.assertGreater(86400 + backup[0][1] - backup[0][0] + 6 * 3600, age_limit())
        self.assertLess(timer["WEEK"] + check[0][1] - check[0][0] + 6 * 3600, 8 * 86400)

    def test_manual_migration_and_readiness_are_separate_from_calendar_windows(self):
        migration = definition(WEBSITE, "systemd.services.terrace-cms-migrate")
        self.assertNotIn("wantedBy", migration)
        self.assertNotIn("systemd.timers.terrace-cms-migrate", WEBSITE)
        self.assertEqual(setting(migration, "TimeoutStartSec"), "180")
        sweep = definition(WEBSITE, "systemd.services.terrace-cms-sweep")
        self.assertIn('after = ["terrace-website-inputs.service" "terrace-cms-migrate.service"]', sweep)
        self.assertIn('echo \'CMS migration in progress; this sweep run is skipped.\'', sweep)
        self.assertEqual(setting(sweep, "TimeoutStartSec"), "150")
        health = definition(IDENTITY, "systemd.timers.terrace-identity-health")
        self.assertEqual(setting(health, "OnBootSec"), '"2min"')
        self.assertEqual(setting(health, "OnUnitActiveSec"), '"1min"')

    def test_proposed_sampling_leaves_time_for_a_complete_cycle_and_handoff(self):
        cycle_bound = monitor_collect.PROBE_TIMEOUT + monitor_collect.HEALTH_TIMEOUT + monitor_collect.EVALUATOR_TIMEOUT
        self.assertEqual(cycle_bound, 115)
        self.assertLess(30 + cycle_bound, 180)
        self.assertLess(180 + 30 + cycle_bound + 30, 360)


class NativeMaintenanceAlertTest(production.Harness):
    def setUp(self):
        super().setUp()
        timeout = self.bin / "timeout"
        timeout.write_text(f"#!{production.BASH}\n"
                           "[[ $1 == -k && $2 == 1 && ( $3 == 3 || $3 == 5 ) ]] || exit 99\n"
                           "shift 3\nexec \"$@\"\n")
        timeout.chmod(0o700)
        self.adopted.write_text("2026-12-18T00:00:00Z\n")
        for unit in ["terrace-production.target", *(name + ".service" for name in production.WRITERS),
                     *(name + ".timer" for name in production.APP_TIMERS)]:
            (self.units / unit).write_text("active\n")
        self.clock = self.dir / "clock"
        self.clock.write_text(f"{BASE}\n")
        self.backup_state = self.dir / "terrace-backup"
        (self.backup_state / "status").mkdir(parents=True)
        self.backup = self.current / "sw/bin/terrace-backup"
        self.backup.parent.mkdir(parents=True)
        common = (PLATFORM / "backup/common.sh").read_text()
        backup = (PLATFORM / "backup/backup.sh").read_text()
        self.backup.write_text(
            f"#!{production.BASH}\nset -euo pipefail\n"
            f"STATE={shlex.quote(str(self.backup_state))}\nTARGETS=(primary secondary)\nMAX_AGE={age_limit()}\nMAX_CHECK_AGE={9 * 24 * 3600}\n"
            f"date() {{ cat {shlex.quote(str(self.clock))}; }}\n"
            "id() { echo 0; }\n"
            "[[ $# == 1 && ( $1 == age || $1 == metrics ) ]] || exit 99\n" + common + "\n" + backup
        )
        self.backup.chmod(0o700)
        self.probe = self.dir / "probe.json"
        self.probe.write_text(json.dumps([{"id": "home", "surface": "origin", "expected_status": 200,
                                           "status": 200, "https": "ok", "tls": "ok"}]))
        self.approval = self.dir / "hold.json"

    def target(self, name, last, check_ok=1):
        (self.backup_state / "status" / f"{name}.env").write_text(
            f"backup_last_success={last}\nbackup_last_ok=1\ncheck_last_success={last - 300}\ncheck_last_ok={check_ok}\n"
        )

    def health(self, now, expected):
        self.clock.write_text(f"{now}\n")
        result = self.run_tool("health")
        self.assertEqual(result.returncode, expected, result.stdout)
        return result.returncode

    def evaluate(self, now, health_exit):
        output = io.StringIO()
        arguments = ["evaluate", "--monitor", "fixture-app", "--state", str(self.dir / "monitor.state"),
                     "--probe", str(self.probe), "--health-exit", str(health_exit), "--approval", str(self.approval)]
        with patch.object(monitor_incidents.time, "time", return_value=now), redirect_stdout(output):
            self.assertEqual(monitor_incidents.main(arguments), 0)
        return json.loads(output.getvalue())["events"]

    def test_one_target_stale_opens_and_fresh_backup_recovers_host_incident(self):
        self.assertEqual(age_limit(), 26 * 3600)
        self.target("primary", BASE)
        self.target("secondary", BASE - age_limit())
        self.assertEqual(self.evaluate(BASE, self.health(BASE, 0)), [])

        opened, = self.evaluate(BASE + 1, self.health(BASE + 1, 1))
        self.assertEqual((opened["subject"], opened["reason"]), ("host-health", "host_failed"))

        self.target("secondary", BASE + 2)
        recovered, = self.evaluate(BASE + 2, self.health(BASE + 2, 0))
        self.assertEqual((recovered["phase"], recovered["incident_id"]), ("recovered", opened["incident_id"]))

    def test_integrity_failure_is_in_native_metrics_and_opens_host_incident(self):
        self.target("primary", BASE - 30)
        self.target("secondary", BASE - 30, check_ok=0)
        subprocess.run([str(self.backup), "metrics"], env={"PATH": production.TOOLS_PATH}, check=True, timeout=5)
        metrics = (self.backup_state / "metrics/terrace_backup.prom").read_text()
        self.assertIn('terrace_backup_check_last_ok{target="secondary"} 0\n', metrics)
        self.assertIn(f'terrace_backup_check_last_success_timestamp_seconds{{target="secondary"}} {BASE - 330}\n', metrics)
        opened, = self.evaluate(BASE, self.health(BASE, 1))
        self.assertEqual((opened["subject"], opened["reason"]), ("host-health", "host_failed"))

    def test_native_restore_hold_expires_even_with_inactive_freshness_timer(self):
        self.hold.touch()
        for unit in production.BACKUP:
            (self.units / f"{unit}.timer").write_text("inactive\n")
        self.approval.write_text(json.dumps({"approved_at": BASE, "expires_at": BASE + 300}))
        self.assertEqual(self.evaluate(BASE, self.health(BASE, 3)), [])
        self.assertEqual(self.evaluate(BASE + 299, self.health(BASE + 299, 3)), [])
        opened, = self.evaluate(BASE + 300, self.health(BASE + 300, 3))
        self.assertEqual((opened["subject"], opened["reason"]), ("host-health", "hold_expired"))


if __name__ == "__main__":
    unittest.main()
