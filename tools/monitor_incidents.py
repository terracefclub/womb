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

import monitor_capacity as capacity
from https_probe import ALLOWED_STATUSES, MAX_CHECKS, unique_keys

MAX_BYTES = 16_384
MAX_PENDING_EVENT_BYTES = 4 * 1024 * 1024
MAX_STATE_BYTES = MAX_PENDING_EVENT_BYTES + 32_768
MAX_HOLD_SECONDS = 86_400
LABEL = r"[a-z][a-z0-9-]{0,31}"
PROBE_SIGNAL = rf"https/(origin|public|private)/{LABEL}"
EDGE_SIGNAL = rf"https/(origin|public)/{LABEL}"
HTTPS_RESULTS = {
    "ok", "unexpected_status", "timeout", "unreachable", "response_error", "not_checked", "probe_error"
}
TLS_RESULTS = {"ok", "expiring", "verification_failed", "handshake_failed", "not_checked", "trust_store_error"}
EVALUATOR_SUBJECTS = {"host-health", "probe-input"}
WATCHER_SUBJECTS = {"checker-heartbeat"}
UNIT_SIGNAL = r"unit/[a-z][a-z0-9-]{0,63}"
UNIT_OK = {"active", "reloading"}
MAX_UNITS = 32
# Host mode keeps the queue bounded and reports its own backlog.
BACKLOG_SUBJECT = "monitor-backlog"
BACKLOG_ALERT = 200
QUEUE_LIMIT = 1000
UNIT_REASONS = {"unit_failed", "unit_inactive", "unit_observation_missing"}


def read_json(path, max_bytes=MAX_BYTES):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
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


def unit_signals(rows):
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_UNITS:
        raise ValueError
    signals = {}
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"unit", "state"}:
            raise ValueError
        subject, state = f'unit/{row["unit"]}', row["state"]
        if not matches(UNIT_SIGNAL, subject) or subject in signals or not matches(r"[a-z-]{1,32}", state):
            raise ValueError
        signals[subject] = None if state in UNIT_OK else "unit_failed" if state == "failed" else "unit_inactive"
    return signals


def evaluate_units(state, path):
    """Each declared unit is its own incident; a unit that stops being reported stays visible."""
    known = {subject for subject in state["subjects"] if matches(UNIT_SIGNAL, subject)}
    try:
        observed = unit_signals(read_json(path))
    except (OSError, ValueError, TypeError, RecursionError):
        if not known:
            raise ValueError from None
        observed = {}
    state["subjects"] = sorted(set(state["subjects"]) | observed.keys())
    return {subject: observed.get(subject, "unit_observation_missing") for subject in known | observed.keys()}


def probe_pattern(mode):
    return EDGE_SIGNAL if mode == "probe" else PROBE_SIGNAL


def required_subjects(mode):
    return {"probe": {"probe-input"}, "evaluate": EVALUATOR_SUBJECTS, "watch": WATCHER_SUBJECTS}[mode]


def evaluate_probes(state, path):
    known = {subject for subject in state["subjects"] if matches(probe_pattern(state["mode"]), subject)}
    try:
        observed = probe_signals(read_json(path))
    except (OSError, ValueError, TypeError, RecursionError):
        return {"probe-input": "probe_receipt_missing_or_invalid"}
    if any(not matches(probe_pattern(state["mode"]), subject) for subject in observed):
        raise ValueError
    if not known:
        if not observed:
            return {"probe-input": "probe_receipt_missing_or_invalid"}
        known = set(observed)
        state["subjects"] = sorted(set(state["subjects"]) | known)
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


def heartbeat_signal(path, monitor, max_age, now, source="evaluate"):
    try:
        snapshot = read_json(path, MAX_STATE_BYTES)
        validate_state(snapshot, source, monitor)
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
    required = required_subjects(mode)
    keys = {"version", "mode", "monitor", "observed_at", "subjects", "active", "sequence", "hold"}
    if not isinstance(state, dict) or state.keys() - {"pending_events", "capacity", "dropped"} != keys:
        raise ValueError
    if "dropped" in state and not (mode in {"evaluate", "watch"} and integer(state["dropped"], 1)):
        raise ValueError
    if "capacity" in state:
        if mode != "evaluate" or not integer(state["observed_at"], 1):
            raise ValueError
        required = required | {capacity.SUBJECT}
        capacity.validate(state["capacity"], state["observed_at"])
    active, sequence, hold = state["active"], state["sequence"], state["hold"]
    subjects, observed_at = state["subjects"], state["observed_at"]
    if not (
        isinstance(subjects, list) and len(subjects) <= len(required) + MAX_CHECKS + MAX_UNITS + 1
        and all(isinstance(subject, str) for subject in subjects)
    ):
        raise ValueError
    extras = set(subjects) - required
    if subjects != sorted(required | extras) or len({s for s in extras if not matches(UNIT_SIGNAL, s) and s != BACKLOG_SUBJECT}) > MAX_CHECKS:
        raise ValueError
    if extras and (mode not in {"evaluate", "probe"} or not all(
        matches(probe_pattern(mode), item)
        or (mode == "evaluate" and (matches(UNIT_SIGNAL, item) or item == BACKLOG_SUBJECT)) for item in extras
    )):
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
    validate_events(state.get("pending_events", []), mode, monitor, subjects, sequence, observed_at)


def validate_events(pending, mode, monitor, subjects, sequence=2**53 - 1, observed_at=2**53 - 1):
    """Validate the same ordered events in a local queue or a delivered batch."""
    if not isinstance(pending, list) or len(pending) > 4096:
        raise ValueError
    prefix = f"{monitor}:{mode}:"
    allowed_reasons = {
        capacity.SUBJECT: capacity.REASONS,
        "host-health": {"host_failed", "host_unavailable", "hold_unapproved", "hold_expired"},
        "probe-input": {"probe_receipt_missing_or_invalid", "probe_inventory_changed"},
        "checker-heartbeat": {"heartbeat_missing_or_invalid", "heartbeat_future", "heartbeat_stale"},
        BACKLOG_SUBJECT: {"queue_backlog"},
    }
    allowed_reasons.update({subject: {"https_failed", "probe_observation_missing"} |
                            {"tls_" + result for result in TLS_RESULTS - {"ok", "not_checked"}} for subject in subjects
                            if matches(PROBE_SIGNAL, subject)})
    allowed_reasons.update({subject: UNIT_REASONS for subject in subjects if matches(UNIT_SIGNAL, subject)})
    previous_sequence = previous_time = 0
    for event in pending:
        if not isinstance(event, dict) or event.keys() != {
            "event_id", "incident_id", "subject", "phase", "reason", "observed_at"
        }:
            raise ValueError
        event_id, incident_id, subject = event["event_id"], event["incident_id"], event["subject"]
        event_match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*)", event_id) if isinstance(event_id, str) else None
        incident_match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*)", incident_id) if isinstance(incident_id, str) else None
        if not event_match or not incident_match:
            raise ValueError
        event_sequence, incident_sequence = int(event_match[1]), int(incident_match[1])
        phase, reason = event["phase"], event["reason"]
        if (not isinstance(subject, str) or not isinstance(phase, str) or not isinstance(reason, str) or
            event_sequence <= previous_sequence or event_sequence > sequence or
            subject not in subjects or phase not in {"opened", "recovered"} or
            not integer(event["observed_at"], max(1, previous_time), observed_at) or
            reason not in ({"healthy"} if phase == "recovered" else allowed_reasons.get(subject, set())) or
            (phase == "opened" and incident_sequence != event_sequence) or
            (phase == "recovered" and incident_sequence >= event_sequence)):
            raise ValueError
        previous_sequence, previous_time = event_sequence, event["observed_at"]
    if len(json.dumps(pending, separators=(",", ":")).encode()) > MAX_PENDING_EVENT_BYTES:
        raise ValueError


def load_state(path, mode, monitor, now):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError
        state = read_json(path, MAX_STATE_BYTES)
    except FileNotFoundError:
        required = required_subjects(mode)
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
            json.dump(state, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        Path(temporary).unlink(missing_ok=True)


def backlog_signal(state):
    state["subjects"] = sorted(set(state["subjects"]) | {BACKLOG_SUBJECT})
    return "queue_backlog" if len(state.get("pending_events", [])) >= BACKLOG_ALERT else None


def record_observation(path, state, signals, now, limit=None):
    events = transitions(state, signals, now)
    state["observed_at"] = now
    state.setdefault("pending_events", []).extend(events)
    if limit is not None and len(state["pending_events"]) > limit:
        # Oldest first, but never a subject's newest event: an open incident or
        # its recovery still has to arrive. The loss is counted.
        pending = state["pending_events"]
        newest = {event["subject"]: event["event_id"] for event in pending}
        keep = set(newest.values())
        excess = len(pending) - limit
        state["pending_events"] = []
        for event in pending:
            if excess and event["event_id"] not in keep:
                excess -= 1
                state["dropped"] = state.get("dropped", 0) + 1
            else:
                state["pending_events"].append(event)
    validate_state(state, state["mode"], state["monitor"])
    save_state(path, state)
    return events


def observe_heartbeat(state_path, monitor, status, now, limit=None):
    """Apply an already-scoped heartbeat status to the standard watch queue."""
    reasons = {
        "fresh": None,
        "stale": "heartbeat_stale",
        "future": "heartbeat_future",
        "missing": "heartbeat_missing_or_invalid",
        "invalid": "heartbeat_missing_or_invalid",
    }
    if status not in reasons or not integer(now, 1):
        raise ValueError
    state = load_state(state_path, "watch", monitor, now)
    return record_observation(state_path, state, {"checker-heartbeat": reasons[status]}, now, limit)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="mode", required=True)
    evaluator = subcommands.add_parser("evaluate")
    evaluator.add_argument("--probe", type=Path)
    evaluator.add_argument("--units", type=Path, help="local systemd unit states, one incident per unit")
    signals = evaluator.add_mutually_exclusive_group()
    signals.add_argument("--health-exit", type=int)
    evaluator.add_argument("--approval", type=Path)
    evaluator.add_argument("--capacity", action="store_true", help="enable local /var/lib sampling for this state")
    signals.add_argument("--probe-only", action="store_true", help="isolated independent probe state; no host signals")
    evaluator.add_argument("--bounded-queue", action="store_true",
                           help="drop the oldest queued events past the limit and report the backlog")
    watcher = subcommands.add_parser("watch")
    watcher.add_argument("--heartbeat-source", choices=("evaluate", "probe"), default="evaluate")
    watcher.add_argument("--heartbeat", type=Path, required=True)
    watcher.add_argument("--max-age", type=int, required=True, metavar="SECONDS")
    drain = subcommands.add_parser("drain")
    drain.add_argument("--source", choices=("evaluate", "watch", "probe"), default="evaluate")
    drain.add_argument("--ack-event", action="append", default=[])
    for command in (evaluator, watcher, drain):
        command.add_argument("--monitor", required=True)
        command.add_argument("--state", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        if not matches(LABEL, args.monitor):
            raise ValueError
        if args.mode == "evaluate":
            if args.health_exit is not None and not integer(args.health_exit, 0, 255):
                raise ValueError
            # Without unit states a host cycle still needs the probe receipt and the health status.
            if args.units is None and (args.probe is None or (args.health_exit is None and not args.probe_only)):
                raise ValueError
            if args.probe_only and (not args.monitor.startswith("edge-") or args.capacity or args.approval
                                    or args.units or args.probe is None):
                raise ValueError
            inputs = [args.probe, args.units, args.approval]
        elif args.mode == "watch":
            if args.heartbeat_source == "probe" and not args.monitor.startswith("edge-"):
                raise ValueError
            if not integer(args.max_age, 1, MAX_HOLD_SECONDS):
                raise ValueError
            inputs = [args.heartbeat]
        if args.mode == "drain":
            inputs = []
        if args.state.resolve() in {path.resolve() for path in inputs if path is not None}:
            raise ValueError

        with locked_state(args.state):
            now = int(time.time())
            state_mode = args.source if args.mode == "drain" else ("probe" if getattr(args, "probe_only", False) else args.mode)
            if state_mode == "probe" and not args.monitor.startswith("edge-"):
                raise ValueError
            state = load_state(args.state, state_mode, args.monitor, now)
            extra = {}
            if args.mode == "watch" and args.state.with_name(args.state.name + ".heartbeat-session").exists():
                raise ValueError
            if args.mode == "drain":
                events = list(state.get("pending_events", []))
                if args.ack_event:
                    pending_ids = {event["event_id"] for event in events}
                    if not set(args.ack_event) <= pending_ids:
                        raise ValueError
                    acknowledged = set(args.ack_event)
                    state["pending_events"] = [event for event in events if event["event_id"] not in acknowledged]
                    save_state(args.state, state)
            elif args.mode == "evaluate":
                signals = evaluate_probes(state, args.probe) if args.probe else {}
                if args.units:
                    signals.update(evaluate_units(state, args.units))
                if args.capacity or "capacity" in state:
                    signals[capacity.SUBJECT], extra["capacity"] = capacity.observe(state, now)
                if args.health_exit is not None:
                    signals["host-health"] = host_signal(state, args.health_exit, load_approval(args.approval), now)
            else:
                signals = {"checker-heartbeat": heartbeat_signal(
                    args.heartbeat, args.monitor, args.max_age, now, args.heartbeat_source)}
            if args.mode != "drain":
                limit = None
                if getattr(args, "bounded_queue", False):
                    limit = QUEUE_LIMIT
                    # A reinstalled host must not reuse the event IDs its receiver
                    # already holds, so a new state numbers from the clock.
                    if not args.state.exists():
                        state["sequence"] = now
                    signals[BACKLOG_SUBJECT] = backlog_signal(state)
                events = record_observation(args.state, state, signals, now, limit)
                if limit is not None:
                    extra["queue"] = {
                        "pending": len(state["pending_events"]), "dropped": state.get("dropped", 0),
                        "backlog": BACKLOG_SUBJECT in state["active"],
                    }
    except (ValueError, TypeError, OSError, RuntimeError):
        print("Invalid or unavailable monitoring input or state.", file=sys.stderr)
        return 2

    print(json.dumps({
        **extra, "version": 1, "mode": args.mode, "monitor": args.monitor, "observed_at": now,
        "events": state.get("pending_events", []) if args.mode == "drain" else events,
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
