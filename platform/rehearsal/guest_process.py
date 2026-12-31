# The real QEMU process of a test driver's machine, for proofs that a guest is
# gone. The full and migration rehearsals receive this file's text. The driver
# starts QEMU through wrapper programs, so its own process may only be a parent.
import pathlib


def guest_process(started: int, proc: pathlib.Path = pathlib.Path('/proc')) -> int:
    """PID of the one QEMU that is this process or descends from it."""
    parents, guests = {}, []
    for entry in proc.glob('[0-9]*/stat'):
        try:
            name, fields = entry.read_text().split('(', 1)[1].rsplit(') ', 1)
        except (FileNotFoundError, ProcessLookupError):
            continue
        pid = int(entry.parent.name)
        parents[pid] = int(fields.split()[1])
        if name.startswith('qemu-system'):
            guests.append(pid)

    def descends(pid: int) -> bool:
        while pid != started and pid in parents:
            pid = parents[pid]
        return pid == started

    [found] = [pid for pid in guests if descends(pid)]
    return found
