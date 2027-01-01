"""user_memory.py against a made-up cgroup and /proc: when it speaks, what it names, and that it only reads."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import user_memory  # noqa: E402

MIB, GIB = 1024 ** 2, 1024 ** 3
UID = 1001


class Slice(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        self.cgroups, self.proc = self.root / "cgroup", self.root / "proc"
        self.group = self.cgroups / "user.slice" / f"user-{UID}.slice"
        self.group.mkdir(parents=True)
        self.proc.mkdir()
        self.limits(12, 11.9)
        self.process(100, 1, 40 * MIB, "/bin/python3", "driver", "/run/dir")
        self.process(101, 100, 1 * GIB, "/bin/chromium", "--headless")
        self.process(200, 1, 10 * GIB + 300 * MIB, "/nix/store/x/bin/nix", "--token", "hunter2")
        self.process(201, 1, 100 * MIB, "/bin/sleep", "60")

    def limits(self, high, used, pressure=0.0, files=0.0):
        (self.group / "memory.high").write_text(f"{int(high * GIB)}\n")
        (self.group / "memory.max").write_text("max\n")
        (self.group / "memory.current").write_text(f"{int(used * GIB)}\n")
        (self.group / "memory.stat").write_text(f"anon 1\nactive_file {int(files * GIB)}\ninactive_file 0\n")
        (self.group / "memory.pressure").write_text(f"some avg10=0.00 avg60={pressure:.2f} avg300=0.00 total=1\nfull avg10=0.00 avg60=0.00 total=1\n")

    def process(self, pid, parent, size, *command, slice_uid=UID, swap=0):
        entry = self.proc / str(pid)
        entry.mkdir()
        (entry / "cgroup").write_text(f"0::/user.slice/user-{slice_uid}.slice/session-1.scope\n")
        (entry / "status").write_text(f"Name:\t{Path(command[0]).name}\nPPid:\t{parent}\nRssAnon:\t{size // 1024} kB\nRssShmem:\t0 kB\nVmSwap:\t{swap // 1024} kB\n")
        (entry / "cmdline").write_bytes("\0".join(command).encode() + b"\0")

    def problem(self):
        return user_memory.problem(100, ["/run/dir"], cgroups=self.cgroups, proc=self.proc, uid=UID)

    def test_names_the_largest_process_that_is_not_the_runs(self):
        message = self.problem()
        self.assertIn("PID 200 (nix) with 10540 MiB", message)
        self.assertIn("12185 of 12288 MiB held", message)
        self.assertIn("Nothing was stopped", message)
        self.assertNotIn("hunter2", message, "arguments are never reported")

    def test_quiet_with_room_and_speaks_under_pressure(self):
        self.limits(12, 6)
        self.assertIsNone(self.problem())
        self.limits(12, 11.9, files=4)
        self.assertIsNone(self.problem(), "file caches are free")
        self.limits(12, 11.5)
        self.assertIsNone(self.problem(), "tight, but nobody waits")
        self.limits(12, 11, pressure=35)
        self.assertIn("pressure 35 percent", self.problem())
        # With gigabytes left, pressure is somebody held back by a limit of their own.
        self.limits(12, 6, pressure=35)
        self.assertIsNone(self.problem())

    def test_the_runs_own_memory_is_no_reason(self):
        shutil.rmtree(self.proc / "200")
        # A guest that is not the driver's child but names the run directory, and its helper.
        self.process(300, 1, 9 * GIB, "/bin/qemu-system-x86_64", "-drive", "file=/run/dir/guest.qcow2")
        self.process(301, 300, 2 * GIB, "/bin/virtiofsd")
        self.process(400, 1, 30 * GIB, "/bin/other-users", slice_uid=UID + 1)
        self.assertIsNone(self.problem())

    def test_program_name_only_even_when_the_command_line_was_rewritten(self):
        shutil.rmtree(self.proc / "200")
        self.process(202, 1, 10 * GIB, "/usr/bin/chromium --type=renderer --key=hunter2")
        (self.proc / "202" / "status").write_text(f"Name:\tchromium\nPPid:\t1\nRssAnon:\t{10 * GIB // 1024} kB\n")
        message = self.problem()
        self.assertIn("PID 202 (chromium) with", message)
        self.assertNotIn("hunter2", message)

    def test_swapped_out_memory_is_not_blamed(self):
        shutil.rmtree(self.proc / "200")
        self.process(203, 1, 10 * MIB, "/bin/idle", swap=5 * GIB)
        self.assertIsNone(self.problem())

    def launched_by(self, size):
        self.process(99, 1, size, "/bin/bash", "run.sh")
        (self.proc / "100" / "status").write_text(f"Name:\tpython3\nPPid:\t99\nRssAnon:\t{40 * 1024} kB\n")

    def test_whoever_launched_the_run_is_blamed_when_it_holds_the_memory(self):
        shutil.rmtree(self.proc / "200")
        self.launched_by(10 * GIB)
        self.assertIn("PID 99 (bash), which started this run, with 10240 MiB", self.problem())

    def test_a_small_launcher_alone_is_no_reason(self):
        shutil.rmtree(self.proc / "200")
        self.launched_by(100 * MIB)
        self.assertIsNone(self.problem())

    def test_quiet_without_a_limit(self):
        (self.group / "memory.high").write_text("max\n")
        self.assertIsNone(self.problem())
        shutil.rmtree(self.group)
        self.assertIsNone(self.problem())

    def test_finds_the_daemons_process_for_a_client_and_judges_no_builds_without_it(self):
        def build():
            return user_memory.build_problem(100, [], state={}, cgroups=self.cgroups, proc=self.proc, uid=UID,
                                             meminfo=self.root / "meminfo")

        self.limits(12, 6)
        self.assertIsNone(user_memory.daemon_worker(100, self.proc))
        self.assertIsNone(build())
        for pid, command in [(600, ("nix-daemon", "100")), (601, ("nix-daemon.worker-101", "--stdio")),
                             (602, ("nix-daemon.worker-1000", "--stdio"))]:
            self.process(pid, 1, 0, *command)
            (self.proc / str(pid) / "cgroup").write_text("0::/user.slice/user-builds.slice/nix-daemon.service\n")
        self.assertEqual(user_memory.daemon_worker(100, self.proc), 600)
        self.assertEqual(user_memory.daemon_worker(101, self.proc), 601)
        self.assertIsNone(user_memory.daemon_worker(10, self.proc))

    def build(self, state, available_gib=20):
        (self.root / "meminfo").write_text(f"MemAvailable: {int(available_gib * GIB) // 1024} kB\n")
        return user_memory.build_problem(100, [], state=state, cgroups=self.cgroups, proc=self.proc, uid=UID,
                                         meminfo=self.root / "meminfo")

    def daemon(self, pid, parent, size, *command):
        self.process(pid, parent, size, *command)
        (self.proc / str(pid) / "cgroup").write_text("0::/user.slice/user-builds.slice/nix-daemon.service\n")

    def test_the_users_slice_counts_only_until_the_daemon_builds(self):
        state = {}
        self.daemon(600, 1, 0, "nix-daemon", "100")
        self.assertIn("this user's memory", self.build(state), "still evaluating")
        self.daemon(700, 600, MIB, "/bin/builder")
        self.assertIsNone(self.build(state), "the builds are not in this user's slice")
        shutil.rmtree(self.proc / "700")
        self.assertIsNone(self.build(state), "between two builds the client does not evaluate again")

    def test_a_build_that_fills_the_machine_itself_goes_on(self):
        state = {}
        self.limits(12, 6)
        self.daemon(600, 1, 0, "nix-daemon", "100")
        self.assertIsNone(self.build(state))
        self.daemon(700, 600, 30 * GIB, "/bin/builder")
        self.assertIsNone(self.build(state, 1), "others hold what they held before the build")
        self.process(800, 1, 3 * GIB, "/bin/newcomer")
        self.assertIn("the builder's memory is short", self.build(state, 1))


class Machine(Slice):
    """Guests in system.slice: the machine's own memory, and the run's unit is its own."""

    def machine(self, available_gib, pressure=0.0):
        (self.root / "meminfo").write_text(f"MemTotal: {64 * GIB // 1024} kB\nMemAvailable: {int(available_gib * GIB) // 1024} kB\n")
        (self.root / "pressure").write_text(f"some avg10=0.00 avg60={pressure:.2f} avg300=0.00 total=1\n")
        return user_memory.machine_problem(100, ["/system.slice/terrace-rehearsal-x.service"], proc=self.proc,
                                           meminfo=self.root / "meminfo", pressure_file=self.root / "pressure")

    def test_it_names_another_job_and_not_the_runs_unit(self):
        self.process(500, 1, 17 * GIB, "/bin/qemu-system-x86_64")
        (self.proc / "500" / "cgroup").write_text("0::/system.slice/terrace-rehearsal-x.service\n")
        self.assertIsNone(self.machine(20))
        message = self.machine(1)
        self.assertIn("1024 MiB available", message)
        self.assertIn("PID 200 (nix)", message, "not the run's guest, which holds more")
        self.assertNotIn("hunter2", message)
        self.assertIn("pressure 40 percent", self.machine(3, pressure=40))
        shutil.rmtree(self.proc / "200")
        self.assertIsNone(self.machine(1), "only the run itself fills the machine")


class Guarding(unittest.TestCase):
    def test_it_calls_stop_once_from_its_own_thread_and_ends_with_the_block(self):
        calls, spoke = [], threading.Event()
        watch = user_memory.Watch(1, [], interval=0.01, probe=lambda *_: "short")
        with user_memory.guard(watch, lambda message: (calls.append(message), spoke.set())):
            self.assertTrue(spoke.wait(5))
        self.assertEqual(calls, ["short"])
        with user_memory.guard(user_memory.Watch(1, [], interval=0.01, probe=lambda *_: None), calls.append):
            pass
        self.assertEqual(calls, ["short"])


class Watching(unittest.TestCase):
    def watch(self, answers, interval=0):
        answers = iter(answers)
        return user_memory.Watch(1, [], interval=interval, probe=lambda *_: next(answers), sleep=lambda _: None)

    def test_before_a_step_it_reads_twice_and_speaks_once(self):
        watch = self.watch(["short", "short"])
        self.assertEqual(watch.look(before=True), "short")
        self.assertIsNone(watch.look(before=True))
        self.assertIsNone(self.watch(["short", None]).look(before=True), "a passing spike")

    def test_during_a_step_it_takes_two_in_a_row(self):
        watch = self.watch(["short", None, "short", "short"])
        self.assertEqual([watch.look() for _ in range(4)], [None, None, None, "short"])

    def test_readings_are_an_interval_apart(self):
        watch = self.watch(["short"], interval=3600)
        self.assertEqual([watch.look(), watch.look()], [None, None])


if __name__ == "__main__":
    unittest.main()
