import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
import sys
sys.path.insert(0, str(ROOT / "tools"))
import monitor_collect
import monitor_incidents

NOW = 1_800_000_000
MONITOR = "fixture-app"
PRIVATE = "synthetic-private-marker"


class MonitorCollectorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.state = self.directory / "monitor.state"
        self.config = self.directory / "checks.json"
        self.config.write_text(json.dumps([
            {"id": "home", "surface": "public", "host": "site.example", "path": "/", "expect": 200},
            {"id": "admin", "surface": "public", "host": "site.example", "path": "/admin", "expect": 404},
        ]), encoding="utf-8")

    @staticmethod
    def rows(home="ok", admin="ok"):
        result = []
        for identity, surface, expected, value in (
            ("home", "public", 200, home), ("admin", "public", 404, admin),
        ):
            status, https, tls = (expected, "ok", "ok") if value == "ok" else (503, "unexpected_status", "ok")
            result.append({
                "id": identity, "surface": surface, "expected_status": expected,
                "status": status, "https": https, "tls": tls,
            })
        return result

    def args(self):
        return ["--monitor", MONITOR, "--state", str(self.state), "--scope", "independent",
                "--config", str(self.config)]

    def cycle(self, probe_result, health_result=0, *, now=NOW, approval=None, capacity=False):
        calls = []
        out, err = io.StringIO(), io.StringIO()

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            if command[0] == sys.executable and command[2] == str(monitor_collect.PROBE):
                if isinstance(probe_result, BaseException):
                    raise probe_result
                return subprocess.CompletedProcess(command, probe_result[0], probe_result[1].encode(), PRIVATE.encode())
            if command == monitor_collect.health_command():
                self.assertIs(kwargs.get("stdout"), subprocess.DEVNULL)
                self.assertIs(kwargs.get("stderr"), subprocess.DEVNULL)
                if isinstance(health_result, BaseException):
                    raise health_result
                return subprocess.CompletedProcess(command, health_result, PRIVATE.encode(), PRIVATE.encode())
            if command[0] == sys.executable and command[2] == str(monitor_collect.EVALUATOR):
                probe_path = Path(command[command.index("--probe") + 1])
                expected_receipt = (
                    isinstance(probe_result, tuple)
                    and monitor_collect.complete_receipt(
                        probe_result[1], monitor_collect.load_checks(self.config, "independent"), probe_result[0]
                    )
                )
                self.assertEqual(probe_path.exists(), expected_receipt)
                if expected_receipt:
                    self.assertEqual(stat.S_IMODE(probe_path.stat().st_mode), 0o600)
                    self.assertNotIn(str(self.directory), str(probe_path))
                evaluator_out, evaluator_err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(evaluator_out), contextlib.redirect_stderr(evaluator_err), \
                     patch.object(monitor_incidents.time, "time", return_value=now):
                    status = monitor_incidents.main(command[3:])
                return subprocess.CompletedProcess(command, status,
                                                    evaluator_out.getvalue().encode(), evaluator_err.getvalue().encode())
            self.fail(f"unexpected subprocess: {command!r}")

        args = self.args()
        if capacity:
            args.append("--capacity")
        if approval is not None:
            args.extend(("--approval", str(approval)))
        with patch.object(monitor_collect.subprocess, "run", side_effect=fake_run), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = monitor_collect.main(args)
        self.assertEqual(status, 0, err.getvalue())
        self.assertNotIn(PRIVATE, out.getvalue() + err.getvalue())
        return json.loads(out.getvalue()), calls

    def test_capacity_flag_reaches_evaluator_and_persists_across_cycles(self):
        healthy = (0, json.dumps(self.rows()))
        with patch.object(monitor_incidents.capacity, "sample", return_value=[NOW, 7, 1000, 55]):
            result, calls = self.cycle(healthy, capacity=True)
        self.assertIn("--capacity", calls[-1][0])
        self.assertEqual(result["capacity"]["available_bytes"], 55)
        self.assertEqual(result["events"][0]["subject"], "host-capacity")
        with patch.object(monitor_incidents.capacity, "sample", return_value=[NOW, 7, 1000, 600]):
            result, _ = self.cycle(healthy)
        self.assertEqual(result["events"][0]["phase"], "recovered")

    def test_same_cycle_failure_opens_and_only_complete_fresh_success_recovers(self):
        healthy = self.cycle((0, json.dumps(self.rows())))[0]
        self.assertEqual(healthy["events"], [])

        failed, _ = self.cycle((1, json.dumps(self.rows(home="failed"))))
        self.assertEqual([(e["subject"], e["phase"]) for e in failed["events"]],
                         [("https/public/home", "opened")])

        partial, calls = self.cycle((0, json.dumps(self.rows()[:1])))
        self.assertEqual([e["phase"] for e in partial["events"]], ["opened"])
        self.assertEqual(partial["events"][0]["subject"], "probe-input")
        self.assertEqual(partial["events"][0]["reason"], "probe_receipt_missing_or_invalid")
        self.assertFalse(any(e["phase"] == "recovered" for e in partial["events"]))
        evaluator_probe = Path(calls[-1][0][calls[-1][0].index("--probe") + 1])
        self.assertFalse(evaluator_probe.exists())

        recovered, _ = self.cycle((0, json.dumps(self.rows())))
        self.assertEqual([(e["subject"], e["phase"]) for e in recovered["events"]],
                         [("https/public/home", "recovered"), ("probe-input", "recovered")])

    def test_checker_dropout_and_recovery_drill(self):
        observer = self.directory / "observer"
        observer.mkdir(mode=0o700)
        heartbeat = observer / "checker-copy.state"
        sink = observer / "notifications.jsonl"
        approval = self.directory / "hold.json"
        approval.write_text(json.dumps({"approved_at": NOW - 1, "expires_at": NOW + 30}))
        healthy = (0, json.dumps(self.rows()))
        failed = (1, json.dumps(self.rows(home="failed")))

        def record(report):
            events = report["events"]
            with sink.open("a", encoding="utf-8") as stream:
                for event in events:
                    stream.write(json.dumps(event) + "\n")
            return events

        def watch(now):
            out, err = io.StringIO(), io.StringIO()
            with (
                patch.object(monitor_incidents.time, "time", return_value=now),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                status = monitor_incidents.main([
                    "watch", "--monitor", MONITOR, "--state", str(observer / "watch.state"),
                    "--heartbeat", str(heartbeat), "--max-age", "60",
                ])
            self.assertEqual(status, 0, err.getvalue())
            return record(json.loads(out.getvalue()))

        self.assertEqual(record(self.cycle(healthy, 3, approval=approval)[0]), [])
        heartbeat.write_bytes(self.state.read_bytes())
        self.assertEqual(watch(NOW), [])

        route, = record(self.cycle(failed, 3, now=NOW + 1, approval=approval)[0])
        heartbeat.write_bytes(self.state.read_bytes())
        self.assertEqual(watch(NOW + 60), [])
        stale, = watch(NOW + 61)
        self.assertEqual(watch(NOW + 62), [])

        # The checker resumes before the route or maintenance hold recovers.
        host, = record(self.cycle(failed, 3, now=NOW + 63, approval=approval)[0])
        self.assertEqual(watch(NOW + 63), [])
        heartbeat.write_bytes(self.state.read_bytes())
        heartbeat_recovered, = watch(NOW + 63)
        self.assertEqual(watch(NOW + 64), [])

        host_recovered, route_recovered = record(self.cycle(healthy, now=NOW + 65)[0])
        self.assertEqual(record(self.cycle(healthy, now=NOW + 66)[0]), [])
        events = [json.loads(line) for line in sink.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([(e["subject"], e["phase"], e["reason"]) for e in events], [
            ("https/public/home", "opened", "https_failed"),
            ("checker-heartbeat", "opened", "heartbeat_stale"),
            ("host-health", "opened", "hold_expired"),
            ("checker-heartbeat", "recovered", "healthy"),
            ("host-health", "recovered", "healthy"),
            ("https/public/home", "recovered", "healthy"),
        ])
        self.assertEqual(len({event["event_id"] for event in events}), len(events))
        for opened, recovered in (
            (route, route_recovered), (stale, heartbeat_recovered), (host, host_recovered),
        ):
            self.assertEqual(opened["incident_id"], recovered["incident_id"])

    def test_nonzero_one_or_partial_probe_never_passes_a_receipt(self):
        cases = [
            (2, json.dumps(self.rows())),
            (0, "[{\"id\":\"home\""),
            (0, json.dumps(self.rows()[:1])),
            (1, json.dumps(self.rows())),
            subprocess.TimeoutExpired("synthetic-probe", monitor_collect.PROBE_TIMEOUT),
            OSError("synthetic probe missing"),
        ]
        for result in cases:
            with self.subTest(result=repr(result)):
                self.state.unlink(missing_ok=True)
                report, calls = self.cycle(result)
                self.assertEqual([(e["subject"], e["reason"]) for e in report["events"]],
                                 [("probe-input", "probe_receipt_missing_or_invalid")])
                evaluator_probe = Path(calls[-1][0][calls[-1][0].index("--probe") + 1])
                self.assertFalse(evaluator_probe.exists())

    def test_old_healthy_file_is_never_reused_after_probe_failure(self):
        old = self.directory / "old-healthy.json"
        old.write_text(json.dumps(self.rows()), encoding="utf-8")
        report, calls = self.cycle(OSError("synthetic probe failure"))
        self.assertEqual(report["events"][0]["reason"], "probe_receipt_missing_or_invalid")
        current = Path(calls[-1][0][calls[-1][0].index("--probe") + 1])
        self.assertNotEqual(current, old)
        self.assertFalse(current.exists())

    def test_probe_failure_still_runs_health_and_propagates_failure(self):
        report, calls = self.cycle((2, "partial"), health_result=1)
        self.assertIn(tuple(monitor_collect.health_command()), [tuple(command) for command, _ in calls])
        self.assertEqual({e["subject"] for e in report["events"]}, {"host-health", "probe-input"})

    def test_missing_or_timed_out_health_is_unavailable_not_healthy(self):
        cases = ((OSError("missing"), 127),
                 (subprocess.TimeoutExpired("synthetic-health", 1), monitor_collect.UNAVAILABLE))
        for result, expected in cases:
            with self.subTest(expected=expected):
                with patch.object(monitor_collect.subprocess, "run", side_effect=result):
                    self.assertEqual(monitor_collect.capture_health(), expected)
                report, _ = self.cycle((0, json.dumps(self.rows())), health_result=result)
                self.assertEqual([(event["subject"], event["reason"]) for event in report["events"]],
                                 [("host-health", "host_unavailable")])
                self.state.unlink(missing_ok=True)

    def test_health_exit_three_is_preserved_for_approval_logic(self):
        with patch.object(monitor_collect.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 3, "", "")):
            self.assertEqual(monitor_collect.capture_health(), 3)

    def test_invalid_probe_row_types_and_utf8_fail_closed(self):
        checks = monitor_collect.load_checks(self.config, "independent")
        row = self.rows()[0]
        row["id"] = []
        self.assertFalse(monitor_collect.complete_receipt(json.dumps([row, self.rows()[1]]), checks, 0))
        with patch.object(monitor_collect.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, b"\xff", b"")):
            self.assertIsNone(monitor_collect.capture_probe(
                type("Args", (), {"scope": "independent", "config": self.config,
                                   "warn_days": 14, "ca_file": None})(), checks
            ))

    def test_overlapping_cycle_fails_without_running_tools(self):
        out, err = io.StringIO(), io.StringIO()
        with monitor_collect.collector_lock(self.state), \
             patch.object(monitor_collect.subprocess, "run") as run, \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(monitor_collect.main(self.args()), 2)
        run.assert_not_called()
        self.assertEqual(out.getvalue(), "")
        self.assertIn("could not be evaluated", err.getvalue())

    def test_evaluator_failure_is_reported_without_forwarding_partial_output(self):
        def fail_evaluator(command, **kwargs):
            if command[2] == str(monitor_collect.PROBE):
                return subprocess.CompletedProcess(command, 0, json.dumps(self.rows()), "")
            if command == [str(monitor_collect.HEALTH), "health"]:
                return subprocess.CompletedProcess(command, 0, "", "")
            return subprocess.CompletedProcess(command, 2, ("partial " + PRIVATE).encode(), b"private error")

        out, err = io.StringIO(), io.StringIO()
        with patch.object(monitor_collect.subprocess, "run", side_effect=fail_evaluator), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = monitor_collect.main(self.args())
        self.assertEqual(status, 2)
        self.assertEqual(out.getvalue(), "")
        self.assertNotIn(PRIVATE, out.getvalue() + err.getvalue())

    def test_real_evaluator_subprocess_does_not_clear_on_partial_fresh_probe(self):
        original_run = subprocess.run
        step = 0

        def mocked_collectors(command, **kwargs):
            nonlocal step
            if command[2] == str(monitor_collect.PROBE):
                step += 1
                rows = self.rows(home="failed") if step == 1 else self.rows()
                output = json.dumps(rows if step == 1 else rows[:1]).encode()
                return subprocess.CompletedProcess(command, 1 if step == 1 else 0, output, b"")
            if command == monitor_collect.health_command():
                return subprocess.CompletedProcess(command, 0, b"", b"")
            if command[2] == str(monitor_collect.EVALUATOR):
                receipt = Path(command[command.index("--probe") + 1])
                self.assertEqual(receipt.exists(), step == 1)
                return original_run(command, **kwargs)
            self.fail(f"unexpected subprocess: {command!r}")

        with patch.object(monitor_collect.subprocess, "run", side_effect=mocked_collectors):
            first_out, first_err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(first_out), contextlib.redirect_stderr(first_err):
                self.assertEqual(monitor_collect.main(self.args()), 0, first_err.getvalue())
            self.assertEqual([event["subject"] for event in json.loads(first_out.getvalue())["events"]],
                             ["https/public/home"])

            second_out, second_err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(second_out), contextlib.redirect_stderr(second_err):
                self.assertEqual(monitor_collect.main(self.args()), 0, second_err.getvalue())
            events = json.loads(second_out.getvalue())["events"]
            self.assertEqual([(event["subject"], event["phase"]) for event in events],
                             [("probe-input", "opened")])


if __name__ == "__main__":
    unittest.main()
