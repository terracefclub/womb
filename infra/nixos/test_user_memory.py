"""user_memory.py against a made-up cgroup and /proc: when it speaks, what it names, and that it only reads."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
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
        self.limits(12, 6, pressure=35)
        self.assertIn("pressure 35 percent", self.problem())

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

    def test_swapped_out_memory_and_the_runs_parents_are_not_blamed(self):
        shutil.rmtree(self.proc / "200")
        self.process(99, 1, 3 * GIB, "/bin/bash", "run.sh")
        (self.proc / "100" / "status").write_text(f"Name:\tpython3\nPPid:\t99\nRssAnon:\t{40 * 1024} kB\n")
        self.process(203, 1, 10 * MIB, "/bin/idle", swap=5 * GIB)
        self.assertIsNone(self.problem())

    def test_quiet_without_a_limit(self):
        (self.group / "memory.high").write_text("max\n")
        self.assertIsNone(self.problem())
        shutil.rmtree(self.group)
        self.assertIsNone(self.problem())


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
