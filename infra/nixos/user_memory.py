"""Read-only watch on this user's memory limit, for the drivers that run on a shared builder.

Everything a user runs there shares one limit (`user-<uid>.slice`). Above it the kernel holds every one of those
processes back: a test browser then stands still until its step's time limit, and the log says nothing about why.
This looks at the slice and names the largest process that is not the run's own. It never signals anything.

Only PIDs, memory and program names are reported: another job's arguments may be private.
"""
import os
from pathlib import Path
import time

MIB = 1024 ** 2
# Short of memory: the slice's processes waited for memory this share of the last minute, or (all but) nothing is
# left below the limit that the kernel could take back (file caches and reclaimable kernel memory count as free).
# Merely being tight is not enough: a run that stalls nobody goes on.
MARGIN = 256 * MIB
PRESSURE = 20
# A run that is short on its own goes on; it fails only when others hold at least this much.
OUTSIDE = 2048 * MIB
INTERVAL = 15


def read_slice(cgroups, uid):
    """(limit, held, pressure) of the user's slice; None when there is no readable limit."""
    group = Path(cgroups) / "user.slice" / f"user-{uid}.slice"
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
    pressure = 0.0
    try:
        for line in (group / "memory.pressure").read_text().splitlines():
            if line.startswith("some "):
                pressure = float(line.split("avg60=")[1].split()[0])
    except (OSError, ValueError, IndexError):
        pass
    return min(limits), held, pressure


def processes(proc, uid):
    """{pid: (parent, bytes, program, command line)} of the processes in the user's slice. The program is the
    kernel's short name: a program may rewrite its command line, arguments and all."""
    found = {}
    for entry in Path(proc).iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if f"/user-{uid}.slice/" not in (entry / "cgroup").read_text():
                continue
            status = dict(line.split(":", 1) for line in (entry / "status").read_text().splitlines() if ":" in line)
            size = sum(int(status.get(key, "0").split()[0]) for key in ("RssAnon", "RssShmem")) * 1024
            parts = (entry / "cmdline").read_bytes().split(b"\0")
            found[int(entry.name)] = (int(status["PPid"]), size, status["Name"].strip(), b"\0".join(parts))
        except (OSError, ValueError, KeyError, IndexError):
            continue  # it ended while being read, or is not ours to read
    return found


def own(table, root, markers):
    """The run's processes: `root` and everything below it, every process whose command line names one of
    `markers` (the run directory: guests and user units are not children of the driver) with what is below those,
    and `root`'s parents themselves (the scripts that started the run), not their other children."""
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
    above = table.get(root)
    while above and above[0] in table and above[0] not in mine:
        mine.add(above[0])
        above = table[above[0]]
    return mine


def problem(root, markers, *, cgroups="/sys/fs/cgroup", proc="/proc", uid=None):
    """Why this run cannot go on, as one line; None while there is memory, or only the run itself fills it."""
    uid = os.getuid() if uid is None else uid
    reading = read_slice(cgroups, uid)
    if reading is None:
        return None
    limit, held, pressure = reading
    if limit - held > MARGIN and pressure < PRESSURE:
        return None
    try:
        table = processes(proc, uid)
    except OSError:
        return None
    mine = own(table, root, markers)
    others = {pid: entry for pid, entry in table.items() if pid not in mine}
    total = sum(entry[1] for entry in others.values())
    if total < OUTSIDE:
        return None
    pid = max(others, key=lambda number: others[number][1])
    return (f"this user's memory on the builder is short ({held // MIB} of {limit // MIB} MiB held, pressure "
            f"{pressure:.0f} percent), and processes that are not this run's hold {total // MIB} MiB; the largest is "
            f"PID {pid} ({others[pid][2]}) with {others[pid][1] // MIB} MiB. Nothing was stopped.")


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
