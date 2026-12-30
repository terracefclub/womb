#!/usr/bin/env python3
"""user_memory.py in a real shortage, made inside a small cgroup of this proof's own.

    python3 -B infra/nixos/user_memory_proof.py

Linux builder only. A transient user unit with MemoryHigh=3G, MemoryMax=3.5G, no swap and a three-minute limit holds a
process that takes 2.9 GiB of it. The watch reads that cgroup in place of this user's slice (a link in a temporary
directory), so the user's and the machine's memory are never filled. It proves that the watch speaks, names the holder,
stops waiting work quickly, names a holder that launched the run, and stays quiet once the memory is back.
"""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import user_memory  # noqa: E402

GIB = 1024 ** 3
LIMITS = ["--property=MemoryHigh=3G", "--property=MemoryMax=3584M", "--property=MemorySwapMax=0",
          "--property=RuntimeMaxSec=180", "--property=TimeoutStopSec=5"]
# Takes the memory, says so in a file, then holds it. Its command line does not name the run.
HOG = "import sys,time\nheld=bytearray(b'x')*int(sys.argv[1])\nopen(sys.argv[2],'w').write('ready')\ntime.sleep(150)\n"
# The same, but it then starts the run below itself: whoever launched the run is the holder.
LAUNCHER = ("import subprocess,sys,time\nheld=bytearray(b'x')*int(sys.argv[1])\n"
            "subprocess.run([sys.executable,'-B',sys.argv[3],'--inside',sys.argv[4]],stdout=open(sys.argv[2],'w'))\n")


def wait_for(path, seconds=90):
    deadline = time.monotonic() + seconds
    while not (path.exists() and path.stat().st_size):
        assert time.monotonic() < deadline, "the unit did not get its memory in time"
        time.sleep(0.5)


def property_of(unit, name):
    return subprocess.run(["systemctl", "--user", "show", unit, f"--property={name}", "--value"], capture_output=True,
                          text=True, check=True, timeout=30).stdout.strip()


def fake_root(base, group):
    """A cgroup root whose `user.slice/user-<uid>.slice` is the unit's cgroup."""
    root = base / f"cgroups-{uuid.uuid4().hex}"
    (root / "user.slice").mkdir(parents=True)
    (root / "user.slice" / f"user-{os.getuid()}.slice").symlink_to(Path("/sys/fs/cgroup") / group.lstrip("/"))
    return root


def probe_of(base, group):
    """`user_memory.problem` over the unit's cgroup and only the processes in it (and this one): the builder's other
    jobs run under the same user, and must not decide what this proof sees."""
    root = fake_root(base, group)

    def probe(run, markers):
        proc = base / f"proc-{uuid.uuid4().hex}"
        proc.mkdir()
        members = (Path("/sys/fs/cgroup") / group.lstrip("/") / "cgroup.procs").read_text().split()
        for pid in {*members, str(os.getpid())}:
            (proc / pid).symlink_to(f"/proc/{pid}")
        return user_memory.problem(run, markers, cgroups=root, proc=proc)

    return root, probe


def inside(base):
    """The run launched from inside the limited unit: its own cgroup stands for the slice."""
    group = next(line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::"))
    _, probe = probe_of(Path(base), group)
    print(user_memory.Watch(os.getpid(), [str(Path(base) / "run")], probe=probe, interval=5).look(before=True))


def unit(base, name, *command):
    subprocess.run(["systemd-run", "--user", "--quiet", "--collect", f"--unit={name}", *LIMITS,
                    f"--setenv=PATH={os.environ['PATH']}", *command], check=True, timeout=30)


def stop(name):
    subprocess.run(["systemctl", "--user", "stop", f"{name}.service"], check=False, timeout=60, capture_output=True)


def main():
    assert sys.platform == "linux", "run this on the Linux builder"
    name = f"terrace-memory-proof-{uuid.uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix="terrace-memory-proof-") as directory:
        base = Path(directory)
        ready = base / "ready"
        try:
            unit(base, name, sys.executable, "-c", HOG, str(int(2.9 * GIB)), str(ready))
            wait_for(ready)
            hog = int(property_of(name, "MainPID"))
            root, probe = probe_of(base, property_of(name, "ControlGroup"))
            limit, held, pressure = user_memory.read_slice(root, os.getuid())
            print(f"unit limit {limit // user_memory.MIB} MiB, held {held // user_memory.MIB} MiB, pressure {pressure:.0f}")
            run = str(base / "run")

            started = time.monotonic()
            message = user_memory.Watch(os.getpid(), [run], probe=probe).look(before=True)
            print(f"before a step, after {time.monotonic() - started:.0f} s: {message}")
            assert message and f"PID {hog} (" in message, "the holder is not named"

            child = subprocess.Popen(["sleep", "120"])
            spoken = []
            started = time.monotonic()
            try:
                with user_memory.guard(user_memory.Watch(os.getpid(), [run], probe=probe),
                                       lambda text: (spoken.append(text), child.terminate())):
                    child.wait(timeout=90)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait()
            seconds = time.monotonic() - started
            print(f"waiting work stopped after {seconds:.0f} s: {spoken}")
            assert spoken and f"PID {hog} (" in spoken[0] and seconds < 45, "waiting work was not stopped quickly"
            stop(name)

            report = base / "report"
            launched = name + "-launcher"
            try:
                unit(base, launched, sys.executable, "-c", LAUNCHER, str(int(2.9 * GIB)), str(report),
                     str(Path(__file__).resolve()), str(base))
                wait_for(report)
            finally:
                stop(launched)
            text = report.read_text().strip()
            print(f"launched by the holder: {text}")
            assert ", which started this run," in text, "the launching process was not named"

            quiet = user_memory.Watch(os.getpid(), [run]).look(before=True)
            assert quiet is None, quiet
            print("with the memory back, the watch on the real user slice is quiet")
        finally:
            stop(name)
    print("Memory watch proof passed.")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--inside"]:
        inside(sys.argv[2])
    else:
        main()
