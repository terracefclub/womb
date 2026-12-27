"""Records peak memory and disk use of the demonstration's app host until STOP exists (root, inside the guest).

    measure.py OUTPUT_JSON STOP

`usedMiB` is MemTotal minus MemAvailable: what a server needs beyond its reclaimable cache. A service's figure is its
control group without inactive file cache; a container's memory is in its own group, not in its service's. `ceilings` is
that figure as a share of the group's limit, and `killed` counts processes the kernel ended because a group was full.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

CGROUP = Path("/sys/fs/cgroup")
UNITS = ["postgresql", "keycloak", "terrace-cms", "terrace-web", "nginx", "vaultwarden", "terrace-documenso", "terrace-backup", "terrace-backup-check",
         "terrace-cms-migrate", "terrace-documenso-migrate", "terrace-documenso-bootstrap", "terrace-windmill-migrate", "terrace-vaultwarden-migrate"]


def working_set(group):
    try:
        statistics = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
        return max(0, int((group / "memory.current").read_text()) - int(statistics["inactive_file"]))
    except (OSError, ValueError, KeyError):
        return None  # the group ended between the listing and the read


def limit(group):
    try:
        value = (group / "memory.max").read_text().strip()
        return None if value == "max" else int(value)
    except OSError:
        return None


def killed(group):
    try:
        return int(dict(line.split() for line in (group / "memory.events").read_text().splitlines())["oom_kill"])
    except (OSError, KeyError):
        return 0


def containers():
    listing = subprocess.run(["podman", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"], capture_output=True, text=True, timeout=30)
    return dict(line.split(" ", 1) for line in listing.stdout.splitlines())


def groups(names):
    found = {unit: CGROUP / "system.slice" / (unit + ".service") for unit in UNITS}
    for scope in CGROUP.glob("machine.slice/libpod-*.scope"):
        identifier = scope.name.removeprefix("libpod-").removesuffix(".scope")
        if not identifier.startswith("conmon"):
            found["container " + names.get(identifier, "one-off")] = scope
    return found


def main(output, stop):
    peak = {"usedMiB": 0, "services": {}, "ceilings": {}, "killed": {}}
    names, tick = {}, 0
    while True:
        if tick % 10 == 0:
            try:
                names = containers()
            except (OSError, subprocess.SubprocessError):
                pass  # a busy moment: the names of ten seconds ago still fit
        meminfo = {line.split(":")[0]: int(line.split()[1]) // 1024 for line in Path("/proc/meminfo").read_text().splitlines()}
        peak["totalMiB"] = meminfo["MemTotal"]
        peak["usedMiB"] = max(peak["usedMiB"], meminfo["MemTotal"] - meminfo["MemAvailable"])
        for name, group in groups(names).items():
            value = working_set(group)
            if value is not None:
                peak["services"][name] = max(peak["services"].get(name, 0), value // 1024 // 1024)
                if ceiling := limit(group):
                    peak["ceilings"][name] = max(peak["ceilings"].get(name, 0), round(value / ceiling, 2))
                if ended := killed(group):
                    peak["killed"][name] = max(peak["killed"].get(name, 0), ended)
        disk = os.statvfs("/")
        peak["diskUsedMiB"] = max(peak.get("diskUsedMiB", 0), (disk.f_blocks - disk.f_bfree) * disk.f_frsize // 1024 // 1024)
        temporary = Path(output + ".new")
        temporary.write_text(json.dumps(peak))
        temporary.replace(output)
        if Path(stop).exists():
            return
        tick += 1
        time.sleep(1)


if __name__ == "__main__":
    main(*sys.argv[1:])
