#!/usr/bin/env python3
"""Classify captured native backup metrics and app unit metadata in one offline receipt."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys


HOUR = 3600
SECOND_USEC = 1_000_000
MAX_NUMBER = 2**53 - 1
UINT = r"(?:0|[1-9][0-9]{0,15})"
TARGET_METRICS = {
    "backup": ("terrace_backup_last_success_timestamp_seconds", "terrace_backup_last_run_ok", 26 * HOUR),
    "integrity": ("terrace_backup_check_last_success_timestamp_seconds", "terrace_backup_check_last_ok", 8 * 24 * HOUR),
}
METRICS = {metric for success, result, _limit in TARGET_METRICS.values() for metric in (success, result)}
METRICS.update(("terrace_backup_last_duration_seconds", "terrace_backup_repository_bytes"))
SAMPLE = re.compile(rf'([a-z_]+)\{{target="(primary|secondary)"\}} ({UINT})')
IDENTITY = "terrace-identity-health.service"
SWEEP = "terrace-cms-sweep.service"
FIELDS = {"Id", "LoadState", "ActiveState", "Result", "ExecMainExitTimestampMonotonic"}
UNIT_STATE = {"inactive", "active", "activating", "deactivating", "reloading", "refreshing", "failed", "maintenance"}


def read_lines(path, limit):
    if path is None:
        raise ValueError
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        first = os.fstat(stream.fileno())
        if (not stat.S_ISREG(first.st_mode) or first.st_nlink != 1 or first.st_mode & 0o022
                or not 0 < first.st_size <= limit):
            raise ValueError
        data = stream.read(limit + 1)
        last = os.fstat(stream.fileno())
        if (len(data) != first.st_size or first.st_ctime_ns != last.st_ctime_ns
                or first.st_mtime_ns != last.st_mtime_ns or not data.endswith(b"\n")):
            raise ValueError
    return data.decode("ascii").split("\n")[:-1]


def backup_metrics(path, targets):
    values = {}
    for line in read_lines(path, 8192):
        if not line or line.startswith("#"):
            continue
        match = SAMPLE.fullmatch(line)
        if not match:
            raise ValueError
        metric, target, raw = match.groups()
        key = (target, metric)
        if metric not in METRICS or target not in targets or key in values or int(raw) > MAX_NUMBER:
            raise ValueError
        values[key] = int(raw)
    return values


def target_signals(values, target, now):
    signals = {}
    for label, (success, result, age) in TARGET_METRICS.items():
        last, ok = values.get((target, success)), values.get((target, result))
        freshness = latest = "unavailable"
        if last is not None and last <= now and (last or ok != 1):
            if last == 0:
                # Native zero/zero cannot distinguish a failed first attempt from no attempt.
                freshness = "never_succeeded"
                if ok == 0:
                    latest = "unknown"
            else:
                freshness = "stale" if now - last > age else "ok"
                latest = {0: "last_failed", 1: "ok"}.get(ok, "unavailable")
        signals[f"{label}-freshness/{target}"] = freshness
        signals[f"{label}-result/{target}"] = latest
    return signals


def unit_observation(path, unit, monotonic_usec):
    values = {}
    for line in read_lines(path, 2048):
        key, separator, value = line.partition("=")
        if not separator or key not in FIELDS or key in values:
            raise ValueError
        values[key] = value
    if (values.keys() != FIELDS or values["Id"] != unit or values["LoadState"] != "loaded"
            or values["ActiveState"] not in UNIT_STATE
            or not re.fullmatch(r"[a-z0-9-]{1,32}", values["Result"])
            or not re.fullmatch(UINT, values["ExecMainExitTimestampMonotonic"])):
        raise ValueError
    last = int(values["ExecMainExitTimestampMonotonic"])
    if last > monotonic_usec:
        raise ValueError
    return values["ActiveState"], values["Result"], last


def unit_signal(path, unit, monotonic_usec):
    try:
        state, result, last = unit_observation(path, unit, monotonic_usec)
    except (OSError, ValueError):
        return "unavailable"
    if state == "failed" or (result != "success" and (unit != SWEEP or result != "exec-condition")):
        return "last_failed"
    if result == "exec-condition":
        return "skipped"
    if last == 0:
        return "pending"
    if unit == IDENTITY and monotonic_usec - last > 5 * 60 * SECOND_USEC:
        return "stale"
    return "ok" if state == "inactive" else "pending"


def positive_clock(value):
    return type(value) is int and 0 < value <= MAX_NUMBER


def collect(role, metrics, *, observed_at, secondary=False, monotonic_usec=None, identity=None, sweep=None):
    """Return fixed labels and reasons without querying services or persisting state."""
    if role not in ("app", "relay") or not positive_clock(observed_at) or type(secondary) is not bool:
        raise ValueError
    if role == "app" and not positive_clock(monotonic_usec):
        raise ValueError
    if role == "relay" and (secondary or any(value is not None for value in (monotonic_usec, identity, sweep))):
        raise ValueError
    targets = ("primary", "secondary") if secondary else ("primary",)
    try:
        values = backup_metrics(metrics, targets)
    except (OSError, ValueError):
        values = {}

    signals = {}
    for target in targets:
        signals.update(target_signals(values, target, observed_at))
    if role == "app":
        signals["identity-readiness"] = unit_signal(identity, IDENTITY, monotonic_usec)
        signals["cms-sweep"] = unit_signal(sweep, SWEEP, monotonic_usec)
    return {"version": 1, "role": role, "observed_at": observed_at, "signals": signals}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", choices=("app", "relay"), required=True)
    parser.add_argument("--metrics", type=Path, required=True)
    parser.add_argument("--as-of", type=int, required=True, help="capture time in epoch seconds")
    parser.add_argument("--secondary", action="store_true", help="expect the app's configured secondary target")
    parser.add_argument("--monotonic-usec", type=int, help="same-boot capture time for app unit observations")
    parser.add_argument("--identity-show", type=Path)
    parser.add_argument("--sweep-show", type=Path)
    args = parser.parse_args(argv)
    try:
        receipt = collect(args.role, args.metrics, observed_at=args.as_of, secondary=args.secondary,
                          monotonic_usec=args.monotonic_usec, identity=args.identity_show, sweep=args.sweep_show)
    except ValueError:
        parser.error("invalid role or capture clock configuration")
    print(json.dumps(receipt, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
