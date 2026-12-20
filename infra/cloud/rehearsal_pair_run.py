"""Linux half of the interactive rehearsal. Receives the initial document over a pinned SSH channel."""

import argparse
import fcntl
import stat
import os
from pathlib import Path
import resource
import signal
import sys
import time

import rehearsal_lease as lease
from rehearsal_pair_channel import Supervision, encode, send
from rehearsal_pair_inputs import load_prepared_inputs, sha_private
from rehearsal_pair_live import Live
from rehearsal_pair_operations import Placement
from rehearsal_pair_stage import PREWARM
from rehearsal_pair_writer import approval_key
import rehearsal_production_pair as pair
from rehearsal_production_pair import require


def ready(root, digest):
    inputs = load_prepared_inputs(root, digest)
    return dict(
        prepared=digest,
        warm=pair.private_json(inputs.pair_directory, PREWARM),
        inputs=pair.private_json(inputs.stage_spec.parent, inputs.stage_spec.name),
        prewarm_key=approval_key(lease.read_private(inputs.prewarm_host_key, 4096).decode().strip()),
        pair_key=approval_key(lease.read_private(inputs.pair_bootstrap_public, 4096).decode().strip()),
        storage_key=approval_key(lease.read_private(inputs.storage_bootstrap_public, 4096).decode().strip()),
        nonce=inputs.storage_nonce_sha256,
    )


def receive():
    # Do not prefetch heartbeat bytes into a Python buffered reader. The watchdog inherits fd 0.
    data = bytearray()
    while len(data) < 131072:
        ch = os.read(0, 1)
        require(ch, "truncated controller configuration")
        if ch == b"\n":
            return lease.parse_json(bytes(data))
        data.extend(ch)
    raise pair.Refused("oversized controller configuration")


def execute(root, digest, request, *, lock=None):
    prepared = ready(root, digest)
    require(
        type(request) is dict
        and set(request) == {"placement", "storage", "reader_keys", "prepared"}
        and request["prepared"] == digest
        and request["storage"]["plan"]["run"] == prepared["warm"]["storageRun"],
        "controller request rejected",
    )
    config = request["storage"]["config"]
    require(
        config["credential_file"] == str(root / "provider-token")
        and prepared["inputs"]["credential_file"] == config["credential_file"],
        "provider credential must be a private run-local file",
    )
    placement = Placement(**request["placement"])
    placement.validate()
    readers = {role: value.encode("ascii") for role, value in request["reader_keys"].items()}

    def exchange(event, body, deadline, interrupted):
        if event == "prepare-pair" and not guard.closed:
            guard.close()
        return supervisor(event, body, deadline, interrupted)

    require(lock is not None and lock.is_absolute() and lock.resolve() == lock, "shared Linux build lock required")
    with os.fdopen(os.open(lock, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK), "rb+") as guard:
        info = os.fstat(guard.fileno())
        require(
            stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1,
            "invalid shared Linux lock",
        )
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        settings = root / "storage-settings"
        settings.mkdir(mode=0o700)
        path = settings / "config.json"
        lease.write_private(path, request["storage"])

        live = Live(root, digest, path, sha_private(path), placement, readers, exchange)
        with Supervision(live.storage.cfg, live.storage.approver) as supervisor:
            return live.run()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["ready", "execute"])
    parser.add_argument("root", type=Path)
    parser.add_argument("digest")
    parser.add_argument("--lock", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    require(
        sys.platform == "linux" and os.getuid() != 0 and not sys.stdin.isatty(), "requires supervised Linux pipes"
    )
    if args.action == "ready":
        result = ready(args.root, args.digest)
    else:
        signal.alarm(40)
        request = receive()
        signal.alarm(0)
        result = {"final": execute(args.root, args.digest, request, lock=args.lock)}
    send(1, encode(result), time.monotonic() + 10)


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as exc:
        import traceback

        # Only implementation locations are safe to surface, never exception messages or local values.
        for f in traceback.extract_tb(exc.__traceback__):
            if Path(f.filename).name.startswith("rehearsal_"):
                print(Path(f.filename).name, f.lineno, file=sys.stderr)
        raise SystemExit(1)
