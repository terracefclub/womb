#!/usr/bin/env python3
"""Durable synthetic heartbeat acceptance and expiry-aware freshness evaluation."""

import fcntl
import json
import os
from pathlib import Path
import re
import stat
import tempfile

LABEL = r"[a-z][a-z0-9-]{0,31}"
RUN = r"[a-f0-9]{32}"
MAX_AGE = 86_400


class HeartbeatError(ValueError):
    pass


def _integer(value, minimum=0):
    return type(value) is int and minimum <= value <= 2**53 - 1


def validate_heartbeat_payload(payload):
    """Validate the wire schema before accepting or transmitting a heartbeat."""
    if (
        type(payload) is not dict
        or payload.keys() != {"schema", "monitor", "pair_run", "sequence", "observed_at"}
        or payload["schema"] != 1
        or type(payload["schema"]) is not int
        or not isinstance(payload["monitor"], str)
        or re.fullmatch(LABEL, payload["monitor"]) is None
        or type(payload["pair_run"]) is not str
        or re.fullmatch(RUN, payload["pair_run"]) is None
        or not _integer(payload["sequence"], 1)
        or not _integer(payload["observed_at"], 1)
    ):
        raise HeartbeatError("heartbeat payload rejected")
    return payload


def _validate_payload(payload, monitor, pair_run, not_before, expires_at, now):
    validate_heartbeat_payload(payload)
    if (
        payload["monitor"] != monitor
        or payload["pair_run"] != pair_run
        or not _integer(not_before, 1)
        or not _integer(expires_at, not_before + 1)
        or not _integer(now, 1)
    ):
        raise HeartbeatError("heartbeat scope rejected")
    if not not_before <= now < expires_at or not not_before <= payload["observed_at"] <= now:
        raise HeartbeatError("heartbeat outside active synthetic window")
    return payload


def _private_parent(path):
    path = Path(path)
    if not path.is_absolute() or path != path.resolve():
        raise HeartbeatError("heartbeat state path rejected")
    info = path.parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise HeartbeatError("heartbeat state directory rejected")
    return path


def _load(path):
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise HeartbeatError("heartbeat durable state rejected")
        with path.open("rb") as stream:
            raw = stream.read(4097)
        if len(raw) > 4096:
            raise HeartbeatError("heartbeat durable state too large")
        state = json.loads(raw)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise HeartbeatError("heartbeat durable state unavailable") from None
    if (
        type(state) is not dict
        or state.keys() != {"schema", "monitor", "pair_run", "sequence", "observed_at"}
        or type(state["schema"]) is not int
        or state["schema"] != 1
        or not _integer(state["sequence"], 1)
        or not _integer(state["observed_at"], 1)
        or type(state["monitor"]) is not str
        or re.fullmatch(LABEL, state["monitor"]) is None
        or type(state["pair_run"]) is not str
        or re.fullmatch(RUN, state["pair_run"]) is None
    ):
        raise HeartbeatError("heartbeat durable state malformed")
    return state


def _save(path, state):
    fd, temporary = tempfile.mkstemp(prefix=".heartbeat-", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as out:
            fd = -1
            out.write(json.dumps(state, sort_keys=True, separators=(",", ":")).encode())
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
        dfd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if fd >= 0:
            os.close(fd)
        Path(temporary).unlink(missing_ok=True)


def accept_heartbeat(path, payload, *, monitor, pair_run, not_before, expires_at, now):
    """Durably accept a current synthetic heartbeat; reject replay and failure closed."""
    path = _private_parent(path)
    payload = _validate_payload(payload, monitor, pair_run, not_before, expires_at, now)
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        lock = os.fstat(fd)
        if (
            not stat.S_ISREG(lock.st_mode)
            or lock.st_uid != os.geteuid()
            or lock.st_nlink != 1
            or lock.st_mode & 0o077
        ):
            raise HeartbeatError("heartbeat lock rejected")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = _load(path)
        if previous is not None:
            if (previous["monitor"], previous["pair_run"]) != (monitor, pair_run):
                raise HeartbeatError("heartbeat durable scope changed")
            if payload["sequence"] <= previous["sequence"] or payload["observed_at"] < previous["observed_at"]:
                raise HeartbeatError("heartbeat replay rejected")
        state = {
            "schema": 1,
            "monitor": monitor,
            "pair_run": pair_run,
            "sequence": payload["sequence"],
            "observed_at": payload["observed_at"],
        }
        _save(path, state)
        return {"accepted": True, "sequence": state["sequence"]}
    except OSError:
        raise HeartbeatError("heartbeat durable receiver failed") from None
    finally:
        os.close(fd)


def evaluate_heartbeat(path, *, monitor, pair_run, not_before, expires_at, now, max_age):
    """Return only a privacy-safe status; an expired transient pair is intentionally inactive."""
    if (
        not _integer(now, 1)
        or not _integer(not_before, 1)
        or not _integer(expires_at, not_before + 1)
        or not _integer(max_age, 1)
        or max_age > MAX_AGE
    ):
        raise HeartbeatError("heartbeat evaluator bounds rejected")
    if now < not_before:
        return {"status": "not_started"}
    if now >= expires_at:
        return {"status": "expired"}
    path = _private_parent(path)
    try:
        state = _load(path)
    except HeartbeatError:
        return {"status": "invalid"}
    if state is None:
        return {"status": "missing"}
    if (state["monitor"], state["pair_run"]) != (monitor, pair_run):
        return {"status": "invalid"}
    if not not_before <= state["observed_at"] < expires_at:
        return {"status": "invalid"}
    age = now - state["observed_at"]
    if age < 0:
        return {"status": "future"}
    return {"status": "fresh" if age < max_age else "stale"}
