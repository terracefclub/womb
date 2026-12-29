"""platform/heavy-room: the builder's free memory decides whether a heavy run may start."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

TOOL = Path(__file__).resolve().parents[2] / "platform/heavy-room"
GIB = 1024 ** 3


class HeavyRoom(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.pool = self.root / "user.slice"
        self.own = self.pool / f"user-{os.getuid()}.slice"
        self.group(self.pool, 26, 4)
        self.group(self.own, 13, 3, high=12)
        self.machine(40)

    def group(self, path, limit, used, cache=0, high=None, pressure=0):
        path.mkdir(exist_ok=True)
        (path / "memory.max").write_text(f"{limit * GIB if limit else 'max'}\n")
        (path / "memory.high").write_text(f"{high * GIB if high else 'max'}\n")
        (path / "memory.current").write_text(f"{used * GIB}\n")
        (path / "memory.stat").write_text(f"anon 1\nfile {cache * GIB}\nactive_file {cache * GIB // 2}\ninactive_file {cache * GIB // 2}\n")
        (path / "memory.pressure").write_text(f"some avg10=0.00 avg60={pressure}.10 avg300=0.00 total=1\nfull avg10=0.00 avg60=0.00 total=1\n")

    def machine(self, gib):
        (self.root / "meminfo").write_text(f"MemTotal: 65572748 kB\nMemAvailable: {gib * 1024 ** 2} kB\n")

    def run_tool(self, need="8", kind="session", minutes="105", now="1200"):
        return subprocess.run([TOOL, "--once", need, kind, minutes], capture_output=True, text=True, check=False,
                              env={**os.environ, "HEAVY_ROOM_CGROUPS": str(self.root), "HEAVY_ROOM_NOW": now, "HEAVY_ROOM_MEMINFO": str(self.root / "meminfo")})

    def refused(self, reason, **arguments):
        result = self.run_tool(**arguments)
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn(reason, result.stderr)

    def test_room(self):
        self.assertEqual(self.run_tool().returncode, 0, self.run_tool().stderr)

    def test_other_builds_keep_their_floor(self):
        self.machine(16)
        self.refused("machine has 16384 MiB free, 17408 needed")
        self.machine(40)
        self.group(self.pool, 26, 10)
        self.refused("shared pool has 16384 MiB free")
        self.group(self.pool, 26, 10, cache=2)
        self.assertEqual(self.run_tool().returncode, 0)

    def test_own_limit(self):
        self.group(self.own, 13, 5, high=12)
        self.refused("own limit has 7168 MiB free, 8192 needed")

        builds = self.pool / "user-builds.slice"
        builds.mkdir()
        self.group(builds / "nix-daemon.service", 24, 17)
        self.refused("own limit has 7168 MiB free, 8192 needed", kind="daemon")

    def test_pressure(self):
        self.group(self.pool, 26, 4, pressure=10)
        self.refused("memory pressure 10 percent")

    def test_builds_without_a_limit(self):
        self.assertEqual(self.run_tool(kind="daemon").returncode, 0)

    def test_a_system_unit_needs_room_on_the_machine_only(self):
        self.group(self.pool, 25, 1)
        self.refused("shared pool has 24576 MiB free, 26624 needed", need="17", kind="daemon")
        result = self.run_tool(need="17", kind="system")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.machine(25)
        self.refused("machine has 25600 MiB free, 26624 needed", need="17", kind="system")
        self.machine(40)
        self.refused("03:15 to 04:45 UTC is reserved", need="17", kind="system", now="0300")
        self.group(self.pool, 25, 1, pressure=10)
        self.refused("memory pressure 10 percent", need="17", kind="system")
        self.group(self.pool, 25, 1)
        self.group(self.root / "system.slice", None, 4, pressure=10)
        self.refused("memory pressure 10 percent", need="17", kind="system")

    def test_the_reserved_hours(self):
        for now, minutes, code in (("0130", "105", 0), ("0131", "105", 75), ("0315", "1", 75), ("0444", "1", 75),
                                   ("0445", "105", 0), ("2359", "105", 0), ("2359", "240", 75), ("0230", "45", 0),
                                   ("0500", "1440", 75)):
            with self.subTest(now=now, minutes=minutes):
                self.assertEqual(self.run_tool(now=now, minutes=minutes).returncode, code)
        self.refused("03:15 to 04:45 UTC is reserved", now="0300")

    def command(self, *options, lock=None):
        environment = {**os.environ, "HEAVY_ROOM_CGROUPS": str(self.root), "HEAVY_ROOM_NOW": "1200", "HEAVY_ROOM_MEMINFO": str(self.root / "meminfo")}
        environment.pop("BUILD_LOCK", None)
        if lock:
            environment["BUILD_LOCK"] = str(lock)
        return subprocess.run([TOOL, *options, "8", "session", "5", "--", "sh", "-c", 'echo ran "$1"; exit 3', "_", "a b"],
                              capture_output=True, text=True, check=False, env=environment, timeout=30)

    def test_a_command_runs_only_with_room(self):
        result = self.command("--once")
        self.assertEqual((result.returncode, result.stdout), (3, "ran a b\n"), result.stderr)
        self.machine(16)
        result = self.command("--once")
        self.assertEqual((result.returncode, result.stdout), (75, ""), result.stderr)

    @unittest.skipUnless(shutil.which("flock"), "needs flock")
    def test_a_command_runs_under_the_build_lock(self):
        lock = self.root / "lock"
        result = subprocess.run([TOOL, "--once", "8", "session", "5", "--", "flock", "-n", str(lock), "true"], check=False,
                                env={**os.environ, "BUILD_LOCK": str(lock), "HEAVY_ROOM_CGROUPS": str(self.root),
                                     "HEAVY_ROOM_NOW": "1200", "HEAVY_ROOM_MEMINFO": str(self.root / "meminfo")}, timeout=30)
        self.assertEqual(result.returncode, 1)
        self.machine(16)
        self.assertEqual(self.command("--once", lock=lock).returncode, 75)

    def test_arguments(self):
        self.assertEqual(self.run_tool(minutes="").returncode, 2)
        self.assertEqual(self.run_tool(need="x").returncode, 2)
        self.assertEqual(self.run_tool(kind="other").returncode, 2)


if __name__ == "__main__":
    unittest.main()
