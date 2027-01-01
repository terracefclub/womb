#!/usr/bin/env python3
"""Synthetic process/lock regression; no provider, real data or VM is touched."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

RUNNER = Path(__file__).with_name("run-check")


def alive(pid):
    try:
        # A terminated zombie consumes no compute, but still reap owned leaders.
        return Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


HOLDER = """
import fcntl, sys, time
lock = open(sys.argv[1], "a")
fcntl.flock(lock, fcntl.LOCK_EX)
print("held", flush=True)
time.sleep(float(sys.argv[2]))
"""


def queued(case, lock, pid):
    """Wait until the kernel lists this process as blocked on the lock."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        inode = str(lock.stat().st_ino)
        for line in Path("/proc/locks").read_text().splitlines():
            fields = line.split()
            if fields[1] == "->" and fields[5] == str(pid) and fields[6].rsplit(":", 1)[1] == inode:
                return
        time.sleep(0.02)
    case.fail("process never queued on the lock")


@unittest.skipUnless(sys.platform == "linux", "Linux process/lock semantics")
class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="terrace-runner-test-")
        self.root = Path(self.temporary.name)
        self.lock = self.root / "lock"
        self.record = self.root / "pids.json"
        self.env = {**os.environ, "PATH": str(self.root) + os.pathsep + os.environ["PATH"],
                    "BUILD_LOCK": str(self.lock), "CHECK_TIMEOUT": "3", "CHECK_BUILD_TIMEOUT": "2",
                    "CHECK_STOP_GRACE": "1", "BUILD_LOCK_TIMEOUT": "2", "RECORD": str(self.record),
                    # A made-up builder with room, at noon: every run asks heavy-room, never this machine's own figures.
                    "HEAVY_ROOM_NOW": "1200", "HEAVY_ROOM_CGROUPS": str(self.root),
                    "HEAVY_ROOM_MEMINFO": str(self.root / "meminfo")}
        self.env.pop("CHECK_ROOM", None)
        self.env.pop("CHECK_ROOM_GIB", None)
        self.meminfo(40)
        self.children = []

    def meminfo(self, gib):
        (self.root / "meminfo").write_text(f"MemAvailable: {gib * 1024 ** 2} kB\n")

    def tearDown(self):
        for child in self.children:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
        # A broken supervisor must not leave its synthetic fixtures running.
        try:
            records = json.loads(self.record.read_text())
            for record in records:
                if not isinstance(record, dict):
                    continue
                pid = record["pid"]
                try:
                    fd = os.pidfd_open(pid)
                    try:
                        current = Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1].split()[19]
                        if current == record["start"]:
                            signal.pidfd_send_signal(fd, signal.SIGKILL)
                    finally:
                        os.close(fd)
                except (FileNotFoundError, ProcessLookupError):
                    pass
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        self.temporary.cleanup()

    def fake(self, body):
        path = self.root / "nix"
        path.write_text(f"#!{sys.executable}\nimport os,json,signal,subprocess,sys,time\nfrom pathlib import Path\n"
                        "def record(pids):\n records=[{'pid':p,'start':Path(f'/proc/{p}/stat').read_text().split(') ',1)[1].split()[19]} for p in pids]\n open(os.environ['RECORD'],'w').write(json.dumps(records))\n" + body)
        path.chmod(0o700)

    def start(self, *arguments, **changes):
        child = subprocess.Popen([str(RUNNER), *(arguments or ("synthetic-check",))], env={**self.env, **changes},
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.children.append(child)
        return child

    def result(self, child):
        out, err = child.communicate(timeout=10)
        return child.returncode, out, err

    def wait_record(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                return json.loads(self.record.read_text())
            except (FileNotFoundError, json.JSONDecodeError):
                time.sleep(0.02)
        self.fail("synthetic child did not start")

    def unlocked(self):
        with self.lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_exit_status_and_nix_build_deadline(self):
        self.fake("open(os.environ['RECORD'],'w').write(json.dumps(sys.argv[1:]));sys.exit(7)\n")
        code, _, _ = self.result(self.start())
        self.assertEqual(code, 7)
        args = json.loads(self.record.read_text())
        self.assertEqual(args[0:2], ["build", "synthetic-check"])
        self.assertEqual(args[args.index("--timeout") + 1], "2")
        self.assertEqual(args[args.index("--cores") + 1], "2")
        self.assertIn("--no-link", args)
        self.unlocked()

    def test_cold_mode_uses_fixed_resources_for_only_the_pinned_server(self):
        self.fake("open(os.environ['RECORD'],'w').write(json.dumps(sys.argv[1:]))\n")
        code, _, _ = self.result(self.start("--warm-vaultwarden", CHECK_BUILD_TIMEOUT="1", CHECK_CORES="99"))
        self.assertEqual(code, 0)
        args = json.loads(self.record.read_text())
        self.assertEqual(args[:3], ["build", "--impure", "--expr"])
        self.assertIn("(import ./vaultwarden/release.nix { inherit pkgs; }).server", args[3])
        for flag, expected in [("--cores", "8"), ("--max-jobs", "1"), ("--timeout", "1800")]:
            self.assertEqual(args[args.index(flag) + 1], expected)
        self.record.unlink()
        code, _, _ = self.result(self.start("--warm-vaultwarden", "arbitrary-target"))
        self.assertEqual(code, 2)
        self.assertFalse(self.record.exists())
        self.unlocked()

    def test_optional_out_link_roots_the_result_in_a_private_directory(self):
        self.fake("open(os.environ['RECORD'],'w').write(json.dumps(sys.argv[1:]))\n")
        private = self.root / "run"
        private.mkdir(mode=0o700)
        code, _, _ = self.result(self.start(CHECK_OUT_LINK=str(private / "driver")))
        self.assertEqual(code, 0)
        args = json.loads(self.record.read_text())
        self.assertEqual(args[args.index("--out-link") + 1], str(private / "driver"))
        self.assertNotIn("--no-link", args)
        self.record.unlink()
        private.chmod(0o755)
        for link in [str(private / "driver"), "relative/driver", str(private) + "/../run/driver"]:
            with self.subTest(link=link):
                code, out, _ = self.result(self.start(CHECK_OUT_LINK=link))
                self.assertEqual(code, 2)
                self.assertFalse(self.record.exists())
        self.unlocked()

    def test_invalid_limits_do_not_start_a_child_or_echo_input(self):
        self.fake("open(os.environ['RECORD'],'w').write('started')\n")
        for key, value in [("CHECK_TIMEOUT", "0"), ("CHECK_TIMEOUT", "14401"),
                           ("CHECK_TIMEOUT", "PRIVATE_LIMIT_MARKER"), ("CHECK_BUILD_TIMEOUT", "4"),
                           ("CHECK_STOP_GRACE", "0"), ("BUILD_LOCK_TIMEOUT", "0")]:
            with self.subTest(key=key, shape=len(value)):
                code, out, err = self.result(self.start(**{key: value}))
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertNotIn(value, err)
                self.assertFalse(self.record.exists())

    def holder(self, seconds=60):
        """A process outside the runner's ancestry that queues for the lock and then holds it."""
        child = subprocess.Popen([sys.executable, "-c", HOLDER, str(self.lock), str(seconds)],
                                 stdout=subprocess.PIPE, text=True)
        self.children.append(child)
        self.addCleanup(child.stdout.close)
        return child

    def test_lock_timeout_never_launches_a_build(self):
        self.fake("open(os.environ['RECORD'],'w').write('started')\n")
        self.assertEqual(self.holder().stdout.readline(), "held\n")
        code, _, err = self.result(self.start(BUILD_LOCK_TIMEOUT="1"))
        self.assertEqual(code, 75)
        self.assertIn("lock wait expired", err)
        self.assertFalse(self.record.exists())

    def test_cancelling_a_waiting_runner_starts_nothing(self):
        self.fake("open(os.environ['RECORD'],'w').write('started')\n")
        self.assertEqual(self.holder().stdout.readline(), "held\n")
        child = self.start(BUILD_LOCK_TIMEOUT="30")
        queued(self, self.lock, child.pid)
        child.send_signal(signal.SIGTERM)
        self.assertEqual(self.result(child)[0], 143)
        self.assertFalse(self.record.exists())

    def test_without_room_the_lock_goes_back_and_nothing_starts(self):
        self.fake("open(os.environ['RECORD'],'w').write('started')\n")
        meminfo = self.root / "meminfo"
        meminfo.write_text("MemAvailable: 1024 kB\n")
        room = {"CHECK_ROOM": "8 session 60", "CHECK_ROOM_PAUSE": "0.5", "HEAVY_ROOM_NOW": "1200",
                "HEAVY_ROOM_MEMINFO": str(meminfo), "HEAVY_ROOM_CGROUPS": str(self.root)}
        code, _, err = self.result(self.start(**room))
        self.assertEqual(code, 75)
        self.assertIn("no room on the builder", err)
        self.assertFalse(self.record.exists())
        child = self.start(**room, BUILD_LOCK_TIMEOUT="30")
        time.sleep(1)
        deadline = time.monotonic() + 5  # another check gets the lock between two looks
        while time.monotonic() < deadline:
            try:
                self.unlocked()
                break
            except BlockingIOError:
                time.sleep(0.02)
        else:
            self.fail("the lock was never free")
        meminfo.write_text(f"MemAvailable: {40 * 1024 ** 2} kB\n")
        self.assertEqual(self.result(child)[0], 0)
        self.assertTrue(self.record.exists())
        self.assertEqual(self.result(self.start(CHECK_ROOM="8 session"))[0], 2)

    def test_a_run_without_check_room_still_asks(self):
        self.fake("open(os.environ['RECORD'],'w').write('started')\n")
        self.meminfo(16)  # 8 GiB for the build beside the 9 GiB floor does not fit
        code, _, err = self.result(self.start(BUILD_LOCK_TIMEOUT="1", CHECK_ROOM_PAUSE="0.2"))
        self.assertEqual(code, 75)
        self.assertIn("17408 needed", err)
        self.assertFalse(self.record.exists())
        # A check script's own figure replaces the 8.
        self.assertEqual(self.result(self.start(CHECK_ROOM_GIB="4"))[0], 0)
        self.assertTrue(self.record.exists())
        self.record.unlink()
        # The run may take CHECK_TIMEOUT, rounded up to minutes: from 03:14 that reaches the reserved window.
        code, _, err = self.result(self.start(CHECK_ROOM_GIB="4", HEAVY_ROOM_NOW="0314", CHECK_TIMEOUT="90",
                                              CHECK_BUILD_TIMEOUT="60", BUILD_LOCK_TIMEOUT="1", CHECK_ROOM_PAUSE="0.2"))
        self.assertEqual(code, 75)
        self.assertIn("this run may take 2 minutes", err)
        self.assertFalse(self.record.exists())

    def test_arriving_blocking_waiters_cannot_starve_the_runner(self):
        self.fake("open(os.environ['RECORD'],'w').write('started')\n")
        self.assertEqual(self.holder(0.5).stdout.readline(), "held\n")
        child = self.start(BUILD_LOCK_TIMEOUT="8")
        queued(self, self.lock, child.pid)
        # Later arrivals keep the lock continuously contended for longer than the runner may wait.
        deadline = time.monotonic() + 10
        while child.poll() is None and time.monotonic() < deadline:
            self.holder(0.3)
            time.sleep(0.2)
        self.assertEqual(self.result(child)[0], 0)

    def test_refuses_a_lock_its_own_parent_holds(self):
        self.fake("open(os.environ['RECORD'],'w').write('started')\n")
        with self.lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            code, _, err = self.result(self.start(BUILD_LOCK_TIMEOUT="30"))
        self.assertEqual(code, 75)
        self.assertIn("parent process", err)
        self.assertFalse(self.record.exists())

    def test_timeout_rejects_graceful_exit_zero(self):
        self.fake("signal.signal(signal.SIGTERM,lambda *_:sys.exit(0))\nrecord([os.getpid()])\ntime.sleep(60)\n")
        child = self.start(CHECK_TIMEOUT="1", CHECK_BUILD_TIMEOUT="1")
        pids = self.wait_record()
        self.assertEqual(self.result(child)[0], 124)
        self.assertTrue(all(not alive(record["pid"]) for record in pids))
        self.unlocked()

    def test_cancellation_escalates_only_owned_group(self):
        sentinel = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)"])
        self.children.append(sentinel)
        self.fake("signal.signal(signal.SIGTERM,signal.SIG_IGN)\nchild=subprocess.Popen([sys.executable,'-c','import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print(\"READY\",flush=True);time.sleep(60)'],stdout=subprocess.PIPE)\nchild.stdout.readline()\nrecord([os.getpid(),child.pid])\ntime.sleep(60)\n")
        child = self.start(CHECK_TIMEOUT="10")
        pids = self.wait_record()
        child.send_signal(signal.SIGTERM)
        self.assertEqual(self.result(child)[0], 143)
        self.assertTrue(all(not alive(record["pid"]) for record in pids))
        self.assertIsNone(sentinel.poll())
        self.unlocked()

    def test_success_still_stops_stray_owned_child(self):
        self.fake("child=subprocess.Popen([sys.executable,'-c','import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print(\"READY\",flush=True);time.sleep(60)'],stdout=subprocess.PIPE)\nchild.stdout.readline()\nrecord([child.pid])\nsys.exit(0)\n")
        child = self.start()
        records = self.wait_record()
        self.assertEqual(self.result(child)[0], 0)
        self.assertTrue(all(not alive(record["pid"]) for record in records))
        self.unlocked()

    def daemon(self, other_gib=4, stops=True, succeeds_on=0):
        """A fake `nix build` whose daemon's limit is all but reached while it builds, and a made-up /proc with the
        daemon's process for it and another project's build. That build's PID is a real process of this test's."""
        proc, group = self.root / "proc", self.root / "user.slice/user-builds.slice/nix-daemon.service"
        other = subprocess.Popen(["sleep", "60"])
        self.children.append(other)
        group.mkdir(parents=True)
        for name, value in [("memory.high", 16 * 1024 ** 3), ("memory.max", "max"), ("memory.current", 1024 ** 3), ("memory.stat", "anon 1")]:
            (group / name).write_text(f"{value}\n")
        self.fake(f"""proc, group, other = Path({str(proc)!r}), Path({str(group)!r}), {other.pid}
def entry(pid, parent, gib, command):
    (proc / str(pid)).mkdir(parents=True, exist_ok=True)
    (proc / str(pid) / 'status').write_text(f'Name:\\tp\\nPPid:\\t{{parent}}\\nRssAnon:\\t{{gib * 1024 ** 2}} kB\\n')
    (proc / str(pid) / 'cmdline').write_bytes(command.encode() + b'\\0')
    (proc / str(pid) / 'cgroup').write_text('0::/user.slice/user-builds.slice/nix-daemon.service\\n')
starts = Path({str(self.root / 'starts')!r})
with starts.open('a') as log: log.write('x')
if len(starts.read_text()) == {succeeds_on}: sys.exit(0)
def stop(*_):
    Path({str(self.root / 'stopping')!r}).write_text('x')
    if {stops}:
        for path in (proc / '900001').iterdir(): path.unlink()
        (proc / '900001').rmdir()
        (group / 'memory.current').write_text(str(1024 ** 3))
    sys.exit(1)
signal.signal(signal.SIGTERM, stop)
entry(900001, 1, 0, f'nix-daemon.worker-{{os.getpid()}}')
entry(other, 1, {other_gib}, 'another-build')
(group / 'memory.current').write_text(str(16 * 1024 ** 3))
time.sleep(1.5)
""")
        self.env.update(CHECK_WATCH_PROC=str(proc), CHECK_WATCH_INTERVAL="0.2", CHECK_ROOM_PAUSE="0.5",
                        CHECK_TIMEOUT="10", CHECK_BUILD_TIMEOUT="10")
        return other

    def starts(self):
        return len((self.root / "starts").read_text())

    def test_stalled_build_backs_off_and_retries_without_the_lock(self):
        other = self.daemon(succeeds_on=2)
        runner = self.start()
        deadline = time.monotonic() + 5
        while not (self.root / "starts").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        waiting = self.holder(0.1)  # gets the lock only if the stalled check gives it back
        code, _, err = self.result(runner)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.starts(), 2)
        self.assertEqual(waiting.communicate(timeout=5)[0], "held\n")
        self.assertIn("Terrace check stalled: the Nix daemon's memory", err)
        self.assertIn(f"PID {other.pid} ", err)
        self.assertNotIn("Nothing was stopped", err)
        self.assertIsNone(other.poll())
        self.unlocked()

    def test_stalled_build_gives_up_after_bounded_retries(self):
        other = self.daemon()
        code, _, err = self.result(self.start(CHECK_STALL_RETRIES="1"))
        self.assertEqual(code, 75, err)
        self.assertEqual(self.starts(), 2)
        self.assertIn("gave up: stalled 2 times", err)
        self.assertIsNone(other.poll())
        self.unlocked()

    def test_a_build_that_fills_the_daemon_alone_goes_on(self):
        self.daemon(other_gib=1)
        code, _, err = self.result(self.start())
        self.assertEqual(code, 0, err)
        self.assertEqual(self.starts(), 1)
        self.assertNotIn("stalled", err)

    def test_no_retry_while_the_daemon_still_builds(self):
        self.daemon(stops=False)
        code, _, err = self.result(self.start())
        self.assertEqual(code, 75, err)
        self.assertEqual(self.starts(), 1)
        self.assertIn("still working for the stopped client", err)
        self.unlocked()

    def test_cancelling_during_a_stall_reports_the_signal(self):
        self.daemon(stops=False)
        for number in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=number):
                (self.root / "stopping").unlink(missing_ok=True)
                (self.root / "user.slice/user-builds.slice/nix-daemon.service/memory.current").write_text(str(1024 ** 3))
                runner = self.start()
                deadline = time.monotonic() + 5
                while not (self.root / "stopping").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                runner.send_signal(number)
                code, _, err = self.result(runner)
                self.assertEqual(code, 128 + number, err)
                self.unlocked()

    def test_a_build_that_ends_during_the_probe_keeps_its_result(self):
        self.fake("time.sleep(0.5)\nsys.exit(7)\n")
        # The second reading, which would call the build stalled, returns only once the build has ended.
        probe = """
import os, runpy, sys
sys.path.insert(0, sys.argv.pop(1))
import user_memory
def late(client, *_, **__):
    if late.calls:
        os.waitid(os.P_PID, client, os.WEXITED | os.WNOWAIT)
    late.calls += 1
    return "short."
late.calls = 0
user_memory.build_problem = late
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name="__main__")
"""
        library = RUNNER.resolve().parents[1] / "infra" / "nixos"
        done = subprocess.run([sys.executable, "-B", "-c", probe, str(library), str(RUNNER), "synthetic-check"],
                              env={**self.env, "CHECK_WATCH_INTERVAL": "0.1"}, capture_output=True, text=True, timeout=10)
        self.assertEqual(done.returncode, 7, done.stderr)
        self.assertNotIn("stalled", done.stderr)

    def test_build_cannot_inherit_lock_descriptor(self):
        self.fake("fds=[]\nfor name in os.listdir('/proc/self/fd'):\n try:\n  if os.path.realpath('/proc/self/fd/'+name)==os.environ['BUILD_LOCK']:fds.append(name)\n except OSError:pass\nopen(os.environ['RECORD'],'w').write(json.dumps(fds))\n")
        self.assertEqual(self.result(self.start())[0], 0)
        self.assertEqual(json.loads(self.record.read_text()), [])
        self.unlocked()


# tools/build-farm sends a commit to a builder and runs one of these checks there.
TOOL = Path(__file__).resolve().parents[1] / "tools" / "build-farm"
# Stands in for ssh: drop the host and run the rest in a throwaway home.
FAKE_SSH = """#!/usr/bin/env bash
host=$1; shift
export HOME={remote}
cd "$HOME"
exec bash -c "$*"
"""


@unittest.skipUnless(shutil.which("git") and shutil.which("df") and subprocess.run(
    ["df", "-BG", "--output=avail", "/"], capture_output=True).returncode == 0, "needs git and GNU df")
class BuildFarmTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.remote, self.source = root / "remote", root / "source"
        self.remote.mkdir()
        self.source.mkdir()
        ssh = root / "ssh"
        ssh.write_text(FAKE_SSH.format(remote=self.remote))
        ssh.chmod(0o700)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(BUILD_FARM_SSH=str(ssh), GIT_SSH_VARIANT="simple", GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                        GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        stand_ins = root / "bin"
        stand_ins.mkdir()
        (stand_ins / "nix").write_text('#!/bin/sh\necho "${FAKE_FEATURES-benchmark kvm}"\n')
        (stand_ins / "nix").chmod(0o700)
        self.env["PATH"] = f"{stand_ins}{os.pathsep}{self.env['PATH']}"
        (self.source / "check").write_text('#!/bin/sh\necho "arg=$1 lock=$BUILD_LOCK extra=$EXTRA"\nexit "${2:-0}"\n')
        (self.source / "check").chmod(0o755)
        (self.source / "platform").mkdir()
        (self.source / "platform/heavy-room").write_text('#!/bin/sh\necho "room=$*" >&2\nexit "${ROOM_EXIT:-0}"\n')
        (self.source / "platform/heavy-room").chmod(0o755)
        for command in (["init", "-q"], ["add", "check", "platform"], ["commit", "-qm", "x"]):
            subprocess.run(["git", *command], cwd=self.source, env=self.env, check=True)

    def farm(self, *arguments):
        return subprocess.run([str(TOOL), "--min-free-gb", "0", *arguments], cwd=self.source, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def checkouts(self):
        work = self.remote / "terrace-work"
        return list(work.iterdir()) if work.exists() else []

    def test_runs_the_commit_with_quoting_and_removes_the_checkout(self):
        result = self.farm("--env", "EXTRA=a b;$HOME", "builder", "--", "./check", "two words")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"arg=two words lock={self.remote}/.terrace-build.lock extra=a b;$HOME", result.stdout)
        self.assertEqual(self.checkouts(), [])

    def test_transfers_the_exact_commit_without_bypassing_hooks(self):
        # Every git call, local and on the stand-in builder, goes through this recorder.
        bin_dir, log = self.source.parent / "git-bin", self.source.parent / "git.log"
        bin_dir.mkdir()
        (bin_dir / "git").write_text(f'#!/bin/sh\necho "$@" >>"{log}"\nexec "{shutil.which("git")}" "$@"\n')
        (bin_dir / "git").chmod(0o700)
        self.env["PATH"] = f"{bin_dir}{os.pathsep}{self.env['PATH']}"
        result = self.farm("--keep", "builder", "--", "./check", "x")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = log.read_text()
        for bypass in ("--no-verify", "--no-signed", "core.hooksPath"):
            self.assertNotIn(bypass, calls)
        [checkout] = self.checkouts()

        def git(directory, *arguments):
            return subprocess.run(["git", *arguments], cwd=directory, env=self.env, check=True,
                                  capture_output=True, text=True).stdout

        self.assertEqual(git(checkout, "rev-parse", "HEAD"), git(self.source, "rev-parse", "HEAD"))
        self.assertEqual(git(checkout, "status", "--porcelain"), "")

    def test_no_command_starts_without_room(self):
        result = self.farm("builder", "--", "./check", "x")
        self.assertIn("room=8 daemon 30", result.stderr)
        # Only a stated --room reaches run-check; otherwise the check's own figure stands.
        (self.source / "check").write_text('#!/bin/sh\necho "arg=${CHECK_ROOM-own} lock=$BUILD_LOCK extra=${EXTRA-}"\n')
        subprocess.run(["git", "commit", "-qam", "w"], cwd=self.source, env=self.env, check=True)
        self.assertIn("arg=own", self.farm("builder", "--", "./check").stdout)
        self.assertIn("arg=8 daemon 40", self.farm("--room", "8 daemon 40", "builder", "--", "./check").stdout)
        result = self.farm("--room", "10 session 90", "--env", "ROOM_EXIT=75", "builder", "--", "./check", "x")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertIn("room=10 session 90", result.stderr)
        self.assertNotIn("arg=", result.stdout)
        self.assertEqual(self.farm("--room", "8 other 1", "builder", "--", "./check").returncode, 2)
        subprocess.run(["git", "rm", "-q", "platform/heavy-room"], cwd=self.source, env=self.env, check=True)
        subprocess.run(["git", "commit", "-qm", "y"], cwd=self.source, env=self.env, check=True)
        result = self.farm("builder", "--", "./check", "x")
        self.assertEqual(result.returncode, 69, result.stderr)
        self.assertIn("free memory cannot be checked", result.stderr)
        self.assertNotIn("arg=", result.stdout)

    def test_keeps_the_exit_status_and_honours_keep_and_lock(self):
        result = self.farm("--keep", "--lock", "/shared/lock", "builder", "--", "./check", "x", "7")
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("lock=/shared/lock", result.stdout)
        self.assertEqual(len(self.checkouts()), 1)

    def test_refuses_uncommitted_changes_and_low_disk(self):
        (self.source / "new").write_text("x")
        self.assertEqual(self.farm("builder", "--", "./check").returncode, 1)
        (self.source / "new").unlink()
        self.assertEqual(self.farm("--min-free-gb", "99999999", "builder", "--", "./check").returncode, 75)
        self.assertEqual(self.checkouts(), [])

    @unittest.skipUnless(sys.platform == "linux", "reads /proc/locks")
    def test_status_shows_the_lock_holder_and_queue(self):
        lock = self.source.parent / "shared.lock"
        jobs = []
        for _ in range(2):
            jobs.append(subprocess.Popen([sys.executable, "-c", HOLDER, str(lock), "60"],
                                         stdout=subprocess.PIPE, text=True))
            self.addCleanup(jobs[-1].wait)
            self.addCleanup(jobs[-1].kill)
            self.addCleanup(jobs[-1].stdout.close)
            if len(jobs) == 1:
                self.assertEqual(jobs[0].stdout.readline(), "held\n")
        queued(self, lock, jobs[1].pid)
        result = self.farm("--lock", str(lock), "--status", "builder")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"holder pid={jobs[0].pid} ", result.stdout)
        self.assertIn(f"waiting pid={jobs[1].pid} ", result.stdout)
        self.assertNotIn("fcntl", result.stdout)

    def test_refuses_a_builder_without_kvm_before_sending_anything(self):
        for features in ("benchmark big-parallel", ""):
            with self.subTest(features=features):
                self.env["FAKE_FEATURES"] = features
                result = self.farm("builder", "--", "./check", "x")
                self.assertEqual(result.returncode, 69, result.stderr)
                self.assertIn("does not offer kvm", result.stderr)
                self.assertEqual(self.checkouts(), [])

    def test_evaluation_only_runs_nix_eval_without_building(self):
        self.env["FAKE_FEATURES"] = "benchmark"
        nix = self.source.parent / "bin" / "nix"
        nix.write_text('#!/bin/sh\n[ "$1" = config ] && { echo "$FAKE_FEATURES"; exit; }\necho "$NIX_CONFIG"\n')
        result = self.farm("--eval-only", "builder", "--", "nix", "eval", "--raw", "x")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "max-jobs = 0\nbuilders =\n")
        for command in (["./check", "x"], ["nix", "build"], ["platform/run-check"]):
            with self.subTest(command=command):
                self.assertEqual(self.farm("--eval-only", "builder", "--", *command).returncode, 2)
        self.assertEqual(self.checkouts(), [])

    def test_rejects_option_like_host(self):
        self.assertEqual(self.farm("-oProxyCommand=x", "--", "./check").returncode, 2)


if __name__ == "__main__":
    unittest.main()
