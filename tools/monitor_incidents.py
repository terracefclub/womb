#!/usr/bin/env python3
"""Evaluate monitoring receipts and observe checker freshness independently."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

from https_probe import ALLOWED_STATUSES, MAX_CHECKS, unique_keys

MAX_BYTES = 16_384
MAX_HOLD_SECONDS = 86_400
LABEL = r"[a-z][a-z0-9-]{0,31}"
PROBE_SIGNAL = rf"https/(origin|public|private)/{LABEL}"
HTTPS_RESULTS = {
    "ok", "unexpected_status", "timeout", "unreachable", "response_error", "not_checked", "probe_error"
}
TLS_RESULTS = {"ok", "expiring", "verification_failed", "handshake_failed", "not_checked", "trust_store_error"}
EVALUATOR_SUBJECTS = {"host-health", "probe-input"}
WATCHER_SUBJECTS = {"checker-heartbeat"}


def read_json(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError
    return json.loads(data, object_pairs_hook=unique_keys)


def integer(value, minimum=0, maximum=2**53 - 1):
    return type(value) is int and minimum <= value <= maximum


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def valid_hold(window):
    return (
        isinstance(window, list) and len(window) == 2
        and all(integer(timestamp, 1) for timestamp in window)
        and 0 < window[1] - window[0] <= MAX_HOLD_SECONDS
    )


def load_approval(path):
    if path is None:
        return None
    try:
        approval = read_json(path)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(approval, dict) or approval.keys() != {"approved_at", "expires_at"}:
        return None
    window = [approval["approved_at"], approval["expires_at"]]
    return window if valid_hold(window) else None


def probe_signals(probes):
    if not isinstance(probes, list) or len(probes) > MAX_CHECKS:
        raise ValueError
    signals = {}
    ids = set()
    for probe in probes:
        if not isinstance(probe, dict) or not matches(LABEL, probe.get("id")):
            raise ValueError
        subject = f'https/{probe.get("surface")}/{probe["id"]}'
        if not matches(PROBE_SIGNAL, subject) or probe["id"] in ids:
            raise ValueError
        ids.add(probe["id"])
        https, tls = probe.get("https"), probe.get("tls")
        status, expected = probe.get("status"), probe.get("expected_status")
        if not integer(expected) or expected not in ALLOWED_STATUSES or https not in HTTPS_RESULTS or tls not in TLS_RESULTS:
            raise ValueError
        if https == "ok":
            if not integer(status) or status != expected or tls not in {"ok", "expiring"}:
                raise ValueError
        elif https == "unexpected_status":
            if not integer(status, 100, 999) or status == expected or tls not in {"ok", "expiring"}:
                raise ValueError
        elif status is not None:
            raise ValueError
        if tls not in {"ok", "not_checked"}:
            signals[subject] = "tls_" + tls
        elif https != "ok":
            signals[subject] = "https_failed"
        else:
            signals[subject] = None
    return signals


def evaluate_probes(state, path):
    known = set(state["subjects"]) - EVALUATOR_SUBJECTS
    try:
        observed = probe_signals(read_json(path))
    except (OSError, ValueError, TypeError, RecursionError):
        return {"probe-input": "probe_receipt_missing_or_invalid"}
    if not known:
        if not observed:
            return {"probe-input": "probe_receipt_missing_or_invalid"}
        known = set(observed)
        state["subjects"] = sorted(EVALUATOR_SUBJECTS | known)
    signals = {subject: observed.get(subject, "probe_observation_missing") for subject in known}
    signals["probe-input"] = "probe_inventory_changed" if observed.keys() - known else None
    return signals


def host_signal(state, health_exit, approval, now):
    if health_exit == 0:
        state["hold"] = None
        return None
    # A failed health check can still have held timers. Only exit 0 clears that history.
    if state["hold"] and state["hold"] != approval:
        state["hold"] = []
    if health_exit == 1:
        return "host_failed"
    if health_exit != 3:
        return "host_unavailable"

    if state["hold"] is None:
        state["hold"] = approval if approval and approval[0] <= now else []
    if not state["hold"]:
        return "hold_unapproved"
    return "hold_expired" if now >= state["hold"][1] else None


def heartbeat_signal(path, monitor, max_age, now):
    try:
        snapshot = read_json(path)
        validate_state(snapshot, "evaluate", monitor)
    except (OSError, ValueError, RecursionError):
        return "heartbeat_missing_or_invalid"
    age = now - snapshot["observed_at"]
    if age < 0:
        return "heartbeat_future"
    return "heartbeat_stale" if age >= max_age else None


@contextmanager
def locked_state(path):
    lock = path.with_name(path.name + ".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def validate_state(state, mode, monitor):
    required = EVALUATOR_SUBJECTS if mode == "evaluate" else WATCHER_SUBJECTS
    if not isinstance(state, dict) or state.keys() != {
        "version", "mode", "monitor", "observed_at", "subjects", "active", "sequence", "hold"
    }:
        raise ValueError
    active, sequence, hold = state["active"], state["sequence"], state["hold"]
    subjects, observed_at = state["subjects"], state["observed_at"]
    if not (
        isinstance(subjects, list) and len(subjects) <= len(required) + MAX_CHECKS
        and all(isinstance(subject, str) for subject in subjects)
    ):
        raise ValueError
    extras = set(subjects) - required
    if subjects != sorted(required | extras):
        raise ValueError
    if extras and (mode != "evaluate" or not all(matches(PROBE_SIGNAL, item) for item in extras)):
        raise ValueError
    if not (
        integer(state["version"], 1, 1) and state["mode"] == mode and state["monitor"] == monitor
        and integer(observed_at, 1)
        and integer(sequence) and isinstance(active, dict) and active.keys() <= set(subjects)
        and all(integer(value, 1, sequence) for value in active.values())
        and len(set(active.values())) == len(active)
    ):
        raise ValueError
    if hold is not None:
        if mode != "evaluate" or (hold != [] and not (valid_hold(hold) and hold[0] <= observed_at)):
            raise ValueError


def load_state(path, mode, monitor, now):
    try:
        state = read_json(path)
    except FileNotFoundError:
        required = EVALUATOR_SUBJECTS if mode == "evaluate" else WATCHER_SUBJECTS
        return {
            "version": 1, "mode": mode, "monitor": monitor, "observed_at": now,
            "subjects": sorted(required), "active": {}, "sequence": 0, "hold": None,
        }
    validate_state(state, mode, monitor)
    if state["observed_at"] > now:
        raise ValueError
    return state


def transitions(state, signals, now):
    events = []
    active = state["active"]
    prefix = f'{state["monitor"]}:{state["mode"]}:'
    for subject, reason in sorted(signals.items()):
        failed = reason is not None
        if failed == (subject in active):
            continue
        state["sequence"] += 1
        sequence = state["sequence"]
        if reason is None:
            opened_at_sequence = active.pop(subject)
            phase = "recovered"
        else:
            opened_at_sequence = active[subject] = sequence
            phase = "opened"
        events.append({
            "event_id": prefix + str(sequence),
            "incident_id": prefix + str(opened_at_sequence),
            "subject": subject,
            "phase": phase,
            "reason": reason if reason else "healthy",
            "observed_at": now,
        })
    return events


def save_state(path, state):
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="mode", required=True)
    evaluator = subcommands.add_parser("evaluate")
    evaluator.add_argument("--probe", type=Path, required=True)
    evaluator.add_argument("--health-exit", type=int, required=True)
    evaluator.add_argument("--approval", type=Path)
    watcher = subcommands.add_parser("watch")
    watcher.add_argument("--heartbeat", type=Path, required=True)
    watcher.add_argument("--max-age", type=int, required=True, metavar="SECONDS")
    for command in (evaluator, watcher):
        command.add_argument("--monitor", required=True)
        command.add_argument("--state", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        if not matches(LABEL, args.monitor):
            raise ValueError
        if args.mode == "evaluate":
            if not integer(args.health_exit, 0, 255):
                raise ValueError
            inputs = [args.probe, args.approval]
        else:
            if not integer(args.max_age, 1, MAX_HOLD_SECONDS):
                raise ValueError
            inputs = [args.heartbeat]
        if args.state.resolve() in {path.resolve() for path in inputs if path is not None}:
            raise ValueError

        with locked_state(args.state):
            now = int(time.time())
            state = load_state(args.state, args.mode, args.monitor, now)
            if args.mode == "evaluate":
                signals = evaluate_probes(state, args.probe)
                signals["host-health"] = host_signal(state, args.health_exit, load_approval(args.approval), now)
            else:
                signals = {"checker-heartbeat": heartbeat_signal(args.heartbeat, args.monitor, args.max_age, now)}
            events = transitions(state, signals, now)
            state["observed_at"] = now
            save_state(args.state, state)
    except (ValueError, TypeError, OSError, RuntimeError):
        print("Invalid or unavailable monitoring input or state.", file=sys.stderr)
        return 2

    print(json.dumps({
        "version": 1, "mode": args.mode, "monitor": args.monitor, "observed_at": now,
        "events": events,
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
