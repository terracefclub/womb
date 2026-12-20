"""Exercise the bounded foreground monitor schedule with a synthetic clock."""

from argparse import Namespace
from contextlib import redirect_stderr
import io
from pathlib import Path
import importlib.util
import os
import signal
import tempfile
import unittest
import subprocess
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("monitor_schedule", ROOT / "tools/monitor_schedule.py")
schedule = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedule)


class Clock:
    def __init__(self):
        self.value = 0
        self.wall_value = 1000

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds
        self.wall_value += seconds


class ScheduleTest(unittest.TestCase):
    def test_edge_cli_needs_no_local_health_binary_and_rejects_private_scope(self):
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch).resolve()
            common = ["--state", str(root / "edge.json"), "--monitor", "edge-test",
                      "--probes", "checks", "--delivery", "sink", "--expires-at", str(int(time.time()) + 10)]
            with patch.object(schedule, "HEALTH", root / "missing"), \
                    patch.object(schedule, "run_window", return_value=0) as run, redirect_stderr(io.StringIO()):
                self.assertEqual(schedule.main([*common, "--scope", "independent", "--probe-only"]), 0)
                self.assertTrue(run.call_args.args[0].probe_only)
                for options in (["--scope", "private", "--probe-only"], ["--scope", "independent"]):
                    with self.assertRaises(SystemExit) as rejected:
                        schedule.main([*common, *options])
                    self.assertEqual(rejected.exception.code, 2)
                run.assert_called_once()

    def test_expires_at_bound_and_runs_immediate_then_periodic_cycles(self):
        clock = Clock()
        args = Namespace(expires_at=1011, cadence=5)
        with patch.object(schedule, "cycle", side_effect=[True, True, True]) as cycle:
            self.assertEqual(schedule.run_window(args, now=clock.now, wall=lambda: clock.wall_value,
                                                 sleep=clock.sleep), 0)
        self.assertEqual(cycle.call_count, 3)
        self.assertEqual(clock.value, 11)

    def test_failure_is_visible_and_exit_status_fails(self):
        clock = Clock()
        args = Namespace(expires_at=1006, cadence=5)
        with patch.object(schedule, "cycle", side_effect=[False, True]):
            self.assertEqual(schedule.run_window(args, now=clock.now, wall=lambda: clock.wall_value,
                                                 sleep=clock.sleep), 1)
        self.assertEqual(clock.value, 6)

    def test_cycle_always_attempts_pending_delivery_after_successful_collection(self):
        args = Namespace(monitor="fixture-app", state=Path("state"), scope="independent",
                         probes=Path("probes"), delivery=Path("delivery"), ca_file=None)
        calls = []
        def fake(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 1 if len(calls) == 2 else 0)
        with patch.object(schedule, "bounded_run", side_effect=fake):
            self.assertFalse(schedule.cycle(args, deadline=20, wall_deadline=1020,
                                             monotonic=lambda: 0, wall=lambda: 1000))
        self.assertEqual(len(calls), 2)
        self.assertIn("monitor_deliver.py", calls[1][2])

    def test_wall_expiry_stops_even_when_monotonic_clock_did_not_advance(self):
        clock = Clock()
        args = Namespace(expires_at=1001, cadence=5)
        with patch.object(schedule, "cycle", side_effect=lambda *a, **k: setattr(clock, "wall_value", 1001) or True) as cycle:
            self.assertEqual(schedule.run_window(args, now=clock.now, wall=lambda: clock.wall_value,
                                                 sleep=clock.sleep), 0)
        cycle.assert_called_once()

    def test_subprocess_budget_is_capped_by_wall_and_monotonic_remainder(self):
        args = Namespace(monitor="fixture-app", state=Path("state"), scope="independent",
                         probes=Path("probes"), delivery=Path("delivery"), ca_file=None)
        calls = []
        class Proc:
            pid = 999999
            def wait(self, timeout=None):
                calls.append(timeout)
                return 0
            def poll(self): return 0
        def fake(command, **kwargs): return Proc()
        with patch.object(schedule.subprocess, "Popen", side_effect=fake), patch.object(schedule, "signal_group"):
            schedule.bounded_run(["fake"], deadline=4, wall_deadline=1001.25,
                                 monotonic=lambda: 1, wall=lambda: 1001, timeout=130)
        self.assertEqual(calls[0], 0.25)

    def test_expired_window_does_not_start_a_subprocess(self):
        with patch.object(schedule.subprocess, "Popen") as popen:
            with self.assertRaises(TimeoutError):
                schedule.bounded_run(["fake"], deadline=0, wall_deadline=1000,
                                     monotonic=lambda: 1, wall=lambda: 999)
        popen.assert_not_called()

    def test_deadline_interrupts_while_waiting_for_a_child(self):
        clock = Clock()
        class Child:
            pid = 999999

            def wait(self, timeout=None):
                if timeout == 0.25:
                    clock.wall_value = 2000
                    raise subprocess.TimeoutExpired([], timeout)
                return 0

        with patch.object(schedule.subprocess, "Popen", return_value=Child()), \
                patch.object(schedule, "signal_group") as cleanup, self.assertRaises(TimeoutError):
            schedule.bounded_run(["fake"], deadline=60, wall_deadline=1060, timeout=10,
                                 monotonic=clock.now, wall=lambda: clock.wall_value)
        cleanup.assert_called_with(Child.pid, signal.SIGKILL)

    def test_interrupt_during_collection_stops_group_and_skips_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "child.py"
            script.write_text(
                "import os, signal, time\n"
                "from pathlib import Path\n"
                "Path(__file__).with_suffix('.pid').write_text(str(os.getpid()))\n"
                "os.kill(os.getppid(), signal.SIGTERM)\n"
                "time.sleep(20)\n"
            )
            marker = root / "delivered"
            delivery = root / "deliver.py"
            delivery.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
            args = Namespace(expires_at=int(time.time()) + 5, cadence=60, monitor="app",
                             state=root / "state", scope="independent", probes=root / "config",
                             delivery=root / "delivery", ca_file=None)
            with patch.object(schedule, "COLLECT", script), patch.object(schedule, "DELIVER", delivery):
                self.assertEqual(schedule.run_window(args), 1)
            self.assertFalse(marker.exists())
            with self.assertRaises(ProcessLookupError):
                os.kill(int(script.with_suffix(".pid").read_text()), 0)

    def test_timed_out_process_group_is_terminated_and_reaped(self):
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested"
            script = (
                "import os, time, signal, pathlib, sys\n"
                "if not os.fork():\n"
                "    signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "    pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
                "time.sleep(10)\n"
            )
            with self.assertRaises(TimeoutError):
                schedule.bounded_run([sys.executable, "-c", script, str(path)],
                                     deadline=started + 5, wall_deadline=time.time() + 5, timeout=0.75)
            self.assertLess(time.monotonic() - started, 3)
            pid = int(path.read_text())
            for _ in range(50):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                # A zombie is no longer executing and is reaped by the OS.
                if Path(f"/proc/{pid}/stat").is_file():
                    try:
                        if Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].startswith("Z "):
                            break
                    except FileNotFoundError:
                        break
                time.sleep(0.02)
            else:
                self.fail("nested child survived the deadline")


if __name__ == "__main__":
    unittest.main()
