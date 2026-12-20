#!/usr/bin/env python3
"""Reduce protected synthetic paired-session receipts to aggregate monitoring evidence."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys

from rehearsal_evidence import unique_keys


RECEIPT = "production-pair-session-result.json"
MAX_BYTES = 65536
MAX_RECEIPTS = 128
MAX_HOLD_SECONDS = 21600
STATUSES = ("passed", "failed", "interrupted", "teardown-unverified", "evidence-incomplete")
RUN_ID = re.compile(r"[a-f0-9]{32}")
SITE_FILE = re.compile(r"rehearsal_[a-z_]{1,72}[.]py")
SESSION_STEPS = ("start-storage", "prepare-sftp", "compose-pair", "paired-workflow")
SESSION_TEARDOWN = ("pair-absence-unverified", "cleanup-storage", "storage-manifest-unavailable",
                    "audit-initial-baseline")
PAIR_STEPS = (
    "preflight", "arm-expiry", "create-original", "install-original-app", "install-original-relay",
    "seed-and-check", "hold-original", "backup-app", "backup-relay", "check-before-retire",
    "confirm-original-hold", "retire-original", "create-replacement", "install-replacement-app",
    "install-replacement-relay", "check-before-restore", "restore-app", "restore-relay", "verify-replacement",
)
PAIR_TEARDOWN = ("stop-local-writers", "cleanup", "audit", "verify-local", "disarm-expiry", "verify-expiry-inactive")
SESSION_FIELDS = {
    "run", "storageRun", "pair", "failedStep", "teardownFailures", "filePurgeVerified", "storagePurgeFailed",
    "storageDeleted", "initialBaselineVerified", "status",
}
PAIR_FIELDS = {"run", "status", "failedStep", "passedSteps", "teardownFailures", "recovery", "storageDisposition"}


class Rejected(ValueError):
    """Missing, invalid or inconsistent protected receipt."""


def require(condition):
    if not condition:
        raise Rejected()


def unexpected_constant(_value):
    raise Rejected()


def protected_receipt(path):
    """Read one exact immutable owner-private receipt and its directory identity."""
    path = Path(path)
    require(path.name == RECEIPT and path.is_absolute() and path == path.resolve(strict=True)
            and RUN_ID.fullmatch(path.parent.name))
    dirfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        directory = os.fstat(dirfd)
        require(stat.S_ISDIR(directory.st_mode) and directory.st_uid == os.geteuid()
                and stat.S_IMODE(directory.st_mode) == 0o700)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dirfd)
        with os.fdopen(fd, "rb") as stream:
            start = os.fstat(stream.fileno())
            require(stat.S_ISREG(start.st_mode) and start.st_uid == os.geteuid()
                    and stat.S_IMODE(start.st_mode) == 0o600 and start.st_nlink == 1
                    and 0 < start.st_size <= MAX_BYTES)
            data = stream.read(MAX_BYTES + 1)
            finish = os.fstat(stream.fileno())
            require(len(data) == start.st_size == finish.st_size and finish.st_nlink == 1
                    and start.st_mtime_ns == finish.st_mtime_ns and start.st_ctime_ns == finish.st_ctime_ns)
        present = os.stat(path.name, dir_fd=dirfd, follow_symlinks=False)
        require((present.st_dev, present.st_ino) == (finish.st_dev, finish.st_ino)
                and present.st_ctime_ns == finish.st_ctime_ns)
        current = path.parent.lstat()
        require((current.st_dev, current.st_ino) == (directory.st_dev, directory.st_ino)
                and current.st_uid == directory.st_uid and current.st_mode == directory.st_mode
                and path == path.resolve(strict=True))
    finally:
        os.close(dirfd)
    result = json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys, parse_constant=unexpected_constant)
    return path.parent.name, result


def fields(value, required, optional=()):
    require(type(value) is dict and required <= value.keys() and value.keys() <= required.union(optional))


def run_id(value):
    return type(value) is str and RUN_ID.fullmatch(value) is not None


def integer(value, minimum, maximum):
    return type(value) is int and minimum <= value <= maximum


def ordered_steps(values, known):
    require(type(values) is list and len(values) <= len(known))
    require(all(type(value) is str and value in known for value in values))
    positions = [known.index(value) for value in values]
    require(positions == sorted(set(positions)))


def diagnostics(value, allowed_steps):
    if "failedSites" not in value:
        return
    sites = value["failedSites"]
    require(type(sites) is dict and 0 < len(sites) <= len(allowed_steps) and sites.keys() <= allowed_steps)
    for frames in sites.values():
        require(type(frames) is list and len(frames) <= 8)
        for frame in frames:
            require(type(frame) is list and len(frame) == 2 and type(frame[0]) is str
                    and SITE_FILE.fullmatch(frame[0]) and integer(frame[1], 1, 2**31 - 1))


def recovery_hold(nested, run):
    fields(nested, PAIR_FIELDS, ("failedSites", "receiptWritten"))
    status = nested["status"]
    failed = nested["failedStep"]
    passed = nested["passedSteps"]
    failures = nested["teardownFailures"]
    require(nested["run"] == run and status in STATUSES and (failed is None or failed in PAIR_STEPS)
            and nested["storageDisposition"] == "preserve-run-storage")
    ordered_steps(passed, PAIR_STEPS + PAIR_TEARDOWN)
    ordered_steps(failures, PAIR_TEARDOWN)
    require(not set(passed).intersection(failures) and bool(failures) == (status == "teardown-unverified"))
    main_passed = [step for step in passed if step in PAIR_STEPS]
    require(main_passed == list(PAIR_STEPS[:len(main_passed)]))
    require({"stop-local-writers", "audit", "verify-local"} <= set(passed).union(failures))
    if "receiptWritten" in nested:
        require(nested["receiptWritten"] is False and status != "passed")
    if status == "evidence-incomplete":
        require(nested.get("receiptWritten") is False)
    if status == "failed":
        require(failed is not None)
    if status in ("passed", "evidence-incomplete"):
        require(passed == list(PAIR_STEPS + PAIR_TEARDOWN) and failed is None)
    diagnostics(nested, set(failures) | ({failed} if failed is not None else set()))
    recovery = nested["recovery"]
    if recovery is None:
        require("verify-replacement" not in passed)
        return None
    fields(recovery, {"heldUntilVerifiedSeconds", "lastCoveredWriteAt", "syntheticStateMatched"})
    hold = recovery["heldUntilVerifiedSeconds"]
    last = recovery["lastCoveredWriteAt"]
    fields(last, {"app", "relay"})
    require(passed[:len(PAIR_STEPS)] == list(PAIR_STEPS) and recovery["syntheticStateMatched"] is True
            and integer(hold, 0, MAX_HOLD_SECONDS)
            and all(integer(value, 1, 2**53 - 1) for value in last.values()))
    return hold


def session_values(directory_run, receipt):
    fields(receipt, SESSION_FIELDS, ("failedSites",))
    run, storage, status = (receipt[key] for key in ("run", "storageRun", "status"))
    failed = receipt["failedStep"]
    failures = receipt["teardownFailures"]
    nested = receipt["pair"]
    require(run_id(run) and run_id(storage) and run != storage and storage == directory_run
            and status in STATUSES and (failed is None or failed in SESSION_STEPS))
    ordered_steps(failures, SESSION_TEARDOWN)
    require(sum(phase in failures for phase in SESSION_TEARDOWN[:3]) <= 1)
    flags = ("filePurgeVerified", "storagePurgeFailed", "storageDeleted", "initialBaselineVerified")
    require(all(type(receipt[flag]) is bool for flag in flags))
    purged, purge_failed, deleted, baseline = (receipt[flag] for flag in flags)
    require(not (purged and purge_failed) and baseline == ("audit-initial-baseline" not in failures)
            and not (deleted and any(phase in failures for phase in SESSION_TEARDOWN[:3])))
    if failed in ("start-storage", "prepare-sftp"):
        require(not (purged or purge_failed))
    diagnostic_steps = set(failures)
    if failed is not None:
        diagnostic_steps.add(failed)
    if purge_failed:
        diagnostic_steps.add("purge-storage")
    diagnostics(receipt, diagnostic_steps)
    if nested is None:
        require(failed is not None)
        hold, pair_status = None, "failed"
    else:
        require(failed is None)
        hold = recovery_hold(nested, run)
        pair_status = nested["status"]
    incomplete = bool(failures) or pair_status == "teardown-unverified"
    require(incomplete == (status == "teardown-unverified"))
    if not incomplete and status != "interrupted":
        expected = "failed" if pair_status == "passed" and not (purged and deleted) else pair_status
        require(status == expected)
    if status == "passed":
        require(hold is not None and purged and deleted and baseline)
    return run, storage, status, hold, purged, purge_failed, deleted, baseline


def aggregate(paths):
    """Return fixed counters and synthetic writer-hold observations without source identifiers."""
    require(0 < len(paths) <= MAX_RECEIPTS)
    outcomes = dict.fromkeys(STATUSES, 0)
    seen = set()
    hold_count = hold_total = 0
    max_hold = None
    purge = dict.fromkeys(("verified", "failed", "unverified"), 0)
    deleted_count = baseline_count = 0
    for path in paths:
        directory_run, receipt = protected_receipt(path)
        run, storage, status, hold, purged, failed, deleted, baseline = session_values(directory_run, receipt)
        require(run not in seen and storage not in seen)
        seen.update((run, storage))
        outcomes[status] += 1
        if hold is not None:
            hold_count += 1
            hold_total += hold
            max_hold = hold if max_hold is None else max(max_hold, hold)
        purge["verified" if purged else "failed" if failed else "unverified"] += 1
        deleted_count += deleted
        baseline_count += baseline
    return {"schema": 1, "scope": "terrace-synthetic-paired-sessions", "sessions": len(paths), "outcomes": outcomes,
            "writerHold": {"samples": hold_count, "totalSeconds": hold_total, "maxSeconds": max_hold},
            "teardown": {"unverifiedSessions": outcomes["teardown-unverified"],
                         "storageDeleted": deleted_count, "initialBaselineVerified": baseline_count},
            "filePurge": purge}


class Parser(argparse.ArgumentParser):
    def error(self, _message):
        raise Rejected()


def main(argv=None):
    parser = Parser(description=__doc__)
    parser.add_argument("receipt", nargs="+", type=Path, help="absolute protected paired session receipt")
    try:
        result = aggregate(parser.parse_args(argv).receipt)
    except (OSError, ValueError, RecursionError, RuntimeError):
        print("Paired session evidence rejected.", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
