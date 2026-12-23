"""Run the migration rehearsal against a stock Debian SFTP host on the same builder.

The host is the image, first boot and SFTP setup of the leased storage host, with
its own disk and a pinned key. Only the site and the provider differ.
"""

import argparse
from functools import partial
import os
from pathlib import Path
import secrets
import signal
import sys
import tempfile
import time
from types import SimpleNamespace

import test_pair_sftp_vm as fixture

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cloud"))
import rehearsal_pair_sftp_host as sftp_host  # noqa: E402
import rehearsal_production_pair as pair  # noqa: E402
from rehearsal_storage_target import LOG, RehearsalTarget, exercise  # noqa: E402

install, stock = fixture.install, fixture.stock
RECEIPT = "local-storage-target.json"
# Queue, rehearsal and cleanup, below the sudo and lease limits of the cloud leg.
SECONDS = 4 * 3600


def rehearse(args, output, scratch, rehearsal, facts):
    run = secrets.token_hex(16)
    directory = scratch / run
    directory.mkdir(mode=0o700)
    expires = int(time.time()) + SECONDS + 600
    plan = SimpleNamespace(run=run, expires_at=expires)

    def call(step, seconds):
        return pair.Call(plan, directory, step, seconds, lambda: False, time.monotonic() + seconds, time.monotonic)

    with fixture.storage_host(args, scratch, facts) as (operator, public, _root_ssh):
        endpoint = SimpleNamespace(run=run, host=fixture.LOOPBACK, expires_at=expires, admin_identity=operator,
                                   known_hosts=f"{fixture.LOOPBACK} ssh-ed25519 {public}\n".encode())
        target = RehearsalTarget(endpoint, directory, port=args.port,
                                 execute=partial(sftp_host._ssh_execute, port=args.port))
        facts["stage"] = "prepare"
        witness = target.prepare(call("prepare-sftp", 150))
        try:
            facts["stage"] = "rehearsal"
            exercise(target, rehearsal, directory, time.monotonic() + SECONDS, lambda: False, facts)
            facts["stage"] = "purge"
        finally:
            if (directory / LOG).exists():
                os.replace(directory / LOG, output / LOG)
            facts["purged"] = target.purge(call("purge-storage", 110), witness, synthetic_only=True).purged
            facts["keysGone"] = not any(path.exists() for path in (target.path, *target.keys.values()))
    install.require(facts["purged"] and facts["keysGone"], "storage purge not verified")


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__, epilog="The rehearsal command follows a separate --.")
    fixture.add_guest_arguments(parser)
    split = argv.index("--") if "--" in argv else len(argv)
    return parser.parse_args(argv[:split]), argv[split + 1:]


def main():
    args, command = arguments(sys.argv[1:])
    facts = {"stage": "inputs"}
    try:
        output = install.private_directory(args.output)
        install.require(sys.platform == "linux" and os.getuid() != 0 and 1024 <= args.port <= 65535
                        and "," not in str(output) and command and "--offsiteStore" not in command,
                        "local storage target needs the Linux builder and a rehearsal command")
        install.require(args.base.is_absolute() and args.base.resolve() == args.base
                        and stock.base_digest(args.base) == stock.BASE_SHA512, "stock Debian image digest rejected")
        with tempfile.TemporaryDirectory(prefix="guest-", dir=output) as scratch:
            rehearse(args, output, Path(scratch).resolve(), command, facts)
        install.require(stock.base_digest(args.base) == stock.BASE_SHA512, "base image changed")
        facts["stage"] = "complete"
        install.write_private(output / RECEIPT, facts)
        print(f"Local off-site rehearsal passed: {facts['steps']} steps, {facts['snapshotsReadBack']} snapshots read back, "
              "store purged and off.")
        return 0
    except (Exception, KeyboardInterrupt, SystemExit) as error:
        facts["failure"] = pair.failure_site(error)
        if "output" in locals():
            install.write_private(output / ("failed-" + RECEIPT), facts)
        print("Local off-site rehearsal failed at stage " + facts["stage"] + ". Private details suppressed.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    os.umask(0o077)
    for name in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(name, stock.stop)
    raise SystemExit(main())
