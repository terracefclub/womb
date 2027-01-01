"""Read-only watch on this user's memory limit, for the drivers that run on a shared builder.

Everything a user runs there shares one limit (`user-<uid>.slice`). Above it the kernel holds every one of those
processes back: a test browser then stands still until its step's time limit, and the log says nothing about why.
This looks at the slice and names the largest process that is not the run's own. It never signals anything.
Guests run in system.slice are outside that limit; for them `machine_problem` looks at the machine's own memory.

`build_problem` is for a `nix build` client (platform/run-check): its builders run under the Nix daemon, in the
daemon's own cgroup, below the daemon process that serves that client.

Only PIDs, memory and program names are reported: another job's arguments may be private.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import threading
import time

MIB = 1024 ** 2
# Short of memory: the slice's processes waited for memory this share of the last minute, or (all but) nothing is
# left below the limit that the kernel could take back (file caches and reclaimable kernel memory count as free).
# Merely being tight is not enough.
MARGIN = 256 * MIB
PRESSURE = 20
# Pressure alone counts only when this little is left: a neighbour held back by its own limit raises the figure too.
NEAR = 2048 * MIB
# A run that is short on its own goes on; it fails only when others hold at least this much.
OUTSIDE = 2048 * MIB
INTERVAL = 15
# Guests in system.slice share only the machine: short when this little is left, or (above) under pressure.
MACHINE_MARGIN = 2048 * MIB


def read_slice(cgroups, uid):
    """(limit, held, pressure) of the user's slice; None when there is no readable limit."""
    return read_group(Path(cgroups) / "user.slice" / f"user-{uid}.slice")


def read_group(group):
    """`read_slice` for any cgroup directory."""
    limits = []
    try:
        for name in ("memory.high", "memory.max"):
            value = (group / name).read_text().strip()
            if value.isdigit():
                limits.append(int(value))
        stat = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
        held = int((group / "memory.current").read_text()) - sum(int(stat.get(key, 0)) for key in ("active_file", "inactive_file", "slab_reclaimable"))
    except (OSError, ValueError):
        return None
    if not limits:
        return None
    return min(limits), held, read_pressure(group / "memory.pressure")


def read_pressure(path):
    """The share of the last minute in which something waited for memory; 0 when it cannot be read."""
    try:
        for line in Path(path).read_text().splitlines():
            if line.startswith("some "):
                return float(line.split("avg60=")[1].split()[0])
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def processes(proc, uid=None):
    """{pid: (parent, bytes, program, command line, cgroup)} of the processes in the user's slice (all processes
    without a uid). The program is the kernel's short name: a program may rewrite its command line, arguments
    and all."""
    found = {}
    for entry in Path(proc).iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cgroup = (entry / "cgroup").read_text()
            if uid is not None and f"/user-{uid}.slice/" not in cgroup:
                continue
            status = dict(line.split(":", 1) for line in (entry / "status").read_text().splitlines() if ":" in line)
            size = sum(int(status.get(key, "0").split()[0]) for key in ("RssAnon", "RssShmem")) * 1024
            parts = (entry / "cmdline").read_bytes().split(b"\0")
            found[int(entry.name)] = (int(status["PPid"]), size, status["Name"].strip(), b"\0".join(parts), cgroup)
        except (OSError, ValueError, KeyError, IndexError):
            continue  # it ended while being read, or is not ours to read
    return found


def own(table, root, markers):
    """The run's processes: `root` and everything below it, and every process whose command line names one of
    `markers` (the run directory: guests and user units are not children of the driver) with what is below those.
    `root`'s parents are not: whoever launched the run may be what holds the memory."""
    wanted = [marker.encode() for marker in markers]
    mine = {pid for pid, entry in table.items() if pid == root or any(marker in entry[3] for marker in wanted)}
    children = {}
    for pid, entry in table.items():
        children.setdefault(entry[0], []).append(pid)
    todo = list(mine | {root})
    while todo:
        for child in children.get(todo.pop(), []):
            if child not in mine:
                mine.add(child)
                todo.append(child)
    return mine


def largest(table, mine, root):
    """(total bytes outside the run, the largest such process in words); None below `OUTSIDE`."""
    others = {pid: entry for pid, entry in table.items() if pid not in mine}
    total = sum(entry[1] for entry in others.values())
    if total < OUTSIDE:
        return None
    pid = max(others, key=lambda number: others[number][1])
    above, launchers = table.get(root), set()
    while above and above[0] in table and above[0] not in launchers:
        launchers.add(above[0])
        above = table[above[0]]
    started = ", which started this run," if pid in launchers else ""
    return total, f"PID {pid} ({others[pid][2]}){started} with {others[pid][1] // MIB} MiB"


def short_of(reading):
    limit, held, pressure = reading
    return limit - held <= MARGIN or (pressure >= PRESSURE and limit - held <= NEAR)


def problem(root, markers, *, cgroups="/sys/fs/cgroup", proc="/proc", uid=None):
    """Why this run cannot go on, as one line; None while there is memory, or only the run itself fills it."""
    uid = os.getuid() if uid is None else uid
    reading = read_slice(cgroups, uid)
    if reading is None:
        return None
    limit, held, pressure = reading
    if not short_of(reading):
        return None
    try:
        table = processes(proc, uid)
    except OSError:
        return None
    found = largest(table, own(table, root, markers), root)
    if found is None:
        return None
    return (f"this user's memory on the builder is short ({held // MIB} of {limit // MIB} MiB held, pressure "
            f"{pressure:.0f} percent), and processes that are not this run's hold {found[0] // MIB} MiB; the largest is "
            f"{found[1]}. Nothing was stopped.")


def machine_problem(root, markers, *, meminfo="/proc/meminfo", pressure_file="/proc/pressure/memory", proc="/proc", also=(), baseline=0):
    """`problem` for guests in system.slice: `markers` also match a process's cgroup (the run's own unit). `also`
    names further roots of the run's processes. Others must hold `OUTSIDE` more than `baseline`."""
    try:
        available = next(int(line.split()[1]) * 1024 for line in Path(meminfo).read_text().splitlines()
                         if line.startswith("MemAvailable:"))
    except (OSError, ValueError, IndexError, StopIteration):
        return None
    pressure = read_pressure(pressure_file)
    if available > MACHINE_MARGIN and (pressure < PRESSURE or available > 2 * MACHINE_MARGIN):
        return None
    try:
        table = processes(proc)
    except OSError:
        return None
    mine = own(table, root, markers)
    mine |= {pid for pid, entry in table.items() if any(marker in entry[4] for marker in markers)}
    for other in also:
        mine |= own(table, other, [])
    found = largest(table, mine, root)
    if found is None or found[0] - baseline < OUTSIDE:
        return None
    return (f"the builder's memory is short ({available // MIB} MiB available, pressure {pressure:.0f} percent), and "
            f"processes that are not this run's hold {found[0] // MIB} MiB; the largest is {found[1]}. "
            "Nothing was stopped.")


DAEMON = "/nix-daemon.service"


def daemon_worker(client, proc="/proc"):
    """The Nix daemon's process for the client with PID `client`; None without one. The daemon puts that PID in the
    process's arguments, and everything it builds for the client runs below it."""
    try:
        table = processes(proc)
    except OSError:
        return None
    for pid, entry in table.items():
        parts = entry[3].split(b"\0")
        if DAEMON in entry[4] and (parts[0] == b"nix-daemon.worker-%d" % client  # Nix 2.36
                                   or (parts[0].endswith(b"nix-daemon") and parts[1:2] == [b"%d" % client])):
            return pid
    return None


def build_problem(client, markers, *, state, cgroups="/sys/fs/cgroup", meminfo="/proc/meminfo", proc="/proc", uid=None):
    """`problem` for a running `nix build`. `state` is a dict that lasts as long as this one build.

    This user's slice counts only while the client evaluates: once the Nix daemon's process for it has started
    something, the work is in the daemon's cgroup. From then on it is the daemon's limit, which every user's builds
    share, and the machine. Services always hold memory on the machine, so there others must have grown by `OUTSIDE`
    since the first reading: a build that fills the machine itself is not stopped. Without the daemon's process for
    this client its builds cannot be told from others', so only the user's slice is looked at."""
    try:
        table = processes(proc)
    except OSError:
        return None
    worker = daemon_worker(client, proc)
    mine = own(table, client, []) | (own(table, worker, []) if worker is not None else set())
    state.setdefault("others", sum(entry[1] for pid, entry in table.items() if pid not in mine))
    if worker is not None and any(entry[0] == worker for entry in table.values()):
        state["building"] = True
    if not state.get("building"):
        message = problem(client, markers, cgroups=cgroups, proc=proc, uid=uid)
        if message:
            return message
    if worker is None:
        return None
    reading = read_group(Path(cgroups) / "user.slice" / "user-builds.slice" / DAEMON[1:])
    if reading is not None and short_of(reading):
        try:
            table = {pid: entry for pid, entry in processes(proc).items() if DAEMON in entry[4]}
        except OSError:
            return None
        found = largest(table, own(table, worker, []), worker)
        if found is not None:
            limit, held, pressure = reading
            return (f"the Nix daemon's memory on the builder is short ({held // MIB} of {limit // MIB} MiB held, pressure "
                    f"{pressure:.0f} percent), and builds that are not this run's hold {found[0] // MIB} MiB; the largest "
                    f"is {found[1]}. Nothing was stopped.")
    return machine_problem(worker, [], meminfo=meminfo, pressure_file=Path(proc) / "pressure" / "memory", proc=proc,
                           also=[client], baseline=state["others"])


class Watch:
    """`look()` before and during long work. It answers a message once, then stays quiet, so that the clean-up
    that follows is never refused."""

    def __init__(self, root, markers, *, interval=INTERVAL, probe=problem, sleep=time.sleep):
        self.root, self.markers, self.interval, self.probe, self.sleep = root, list(markers), interval, probe, sleep
        self.last, self.short, self.fired = None, 0, False

    def look(self, before=False):
        """It takes two short readings in a row, `interval` apart, so a passing spike fails nothing. During a step
        the second is a later call's; before one, this call waits for it."""
        now = time.monotonic()
        if self.fired or (not before and self.last is not None and now - self.last < self.interval):
            return None
        message = self.probe(self.root, self.markers)
        if message and before:
            self.sleep(self.interval)
            message = self.probe(self.root, self.markers)
            self.short = 1 if message else 0
        self.last = time.monotonic()
        self.short = self.short + 1 if message else 0
        if message and self.short >= 2:
            self.fired = True
            return message
        return None


@contextmanager
def guard(watch, stop):
    """Look from a thread while work that cannot look for itself runs; `stop(message)` is called at most once."""
    done = threading.Event()

    def keep():
        while not done.wait(watch.interval):
            message = watch.look()
            if message:
                stop(message)
                return

    keeper = threading.Thread(target=keep, daemon=True)
    keeper.start()
    try:
        yield
    finally:
        done.set()
        keeper.join(timeout=30)
