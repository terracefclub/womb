#!/usr/bin/env python3
"""Turn one scoped cross-host heartbeat evaluation into the durable watch queue."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

from monitor_heartbeat import LABEL, MAX_AGE, RUN, _private_parent, evaluate_heartbeat
import monitor_incidents


def bind_session(path, identity):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        if Path(identity["incidents_state"]).exists():
            raise ValueError
        if len(json.dumps(identity, separators=(",", ":")).encode()) > 4096:
            raise ValueError
        monitor_incidents.save_state(path, identity)
        return
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size > 4096
                or stream.read(4097) != json.dumps(identity, separators=(",", ":")).encode()):
            raise ValueError


def evaluate(args, *, now=None):
    now = int(time.time()) if now is None else now
    heartbeat = _private_parent(args.heartbeat_state)
    incidents = _private_parent(args.incidents_state)
    session = incidents.with_name(incidents.name + ".heartbeat-session")
    if not re.fullmatch(LABEL, args.monitor) or not re.fullmatch(RUN, args.pair_run):
        raise ValueError
    paths = [incidents, session, heartbeat]
    if len(set(paths + [p.with_name(p.name + ".lock") for p in paths])) != 6:
        raise ValueError
    identity = {"schema": 1, "monitor": args.monitor, "pair_run": args.pair_run,
                "not_before": args.not_before, "expires_at": args.expires_at,
                "max_age": args.max_age, "heartbeat_state": str(heartbeat),
                "incidents_state": str(incidents)}
    with monitor_incidents.locked_state(incidents):
        result = evaluate_heartbeat(heartbeat, monitor=args.monitor, pair_run=args.pair_run,
                                    not_before=args.not_before, expires_at=args.expires_at,
                                    now=now, max_age=args.max_age)
        status = result["status"]
        if status in {"not_started", "expired"}:
            return {"status": status, "events": 0}
        bind_session(session, identity)
        events = monitor_incidents.observe_heartbeat(incidents, args.monitor, status, now)
    return {"status": status, "events": len(events)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monitor", required=True)
    parser.add_argument("--pair-run", required=True)
    parser.add_argument("--not-before", type=int, required=True)
    parser.add_argument("--expires-at", type=int, required=True)
    parser.add_argument("--max-age", type=int, required=True)
    parser.add_argument("--heartbeat-state", type=Path, required=True)
    parser.add_argument("--incidents-state", type=Path, required=True)
    args = parser.parse_args(argv)
    if (not re.fullmatch(LABEL, args.monitor) or not re.fullmatch(RUN, args.pair_run)
            or args.max_age > MAX_AGE or not 1 <= args.max_age
            or not 1 <= args.not_before < args.expires_at <= 2**53 - 1):
        parser.error("heartbeat window or age is outside its permitted bound")
    try:
        print(json.dumps(evaluate(args), sort_keys=True))
        return 0
    except (OSError, ValueError, TypeError, RecursionError):
        print("Heartbeat observer state unavailable or rejected.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
