#!/usr/bin/env python3
"""One-shot durable local receiver for monitoring delivery envelopes."""

import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

import monitor_incidents as incidents

MAX_BODY = 4 * 1024 * 1024 + 65_536
MAX_EVENTS = 128
MAX_TOKEN = 4096
LABEL = incidents.LABEL


class ReceiveError(ValueError):
    pass


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ReceiveError("duplicate JSON key")
        value[key] = item
    return value


def _scope(value):
    if (not isinstance(value, dict) or value.keys() != {"schema", "monitor", "source", "events"}
            or type(value["schema"]) is not int or value["schema"] != 1
            or not isinstance(value["monitor"], str) or not re.fullmatch(LABEL, value["monitor"])
            or not isinstance(value["source"], str) or value["source"] not in {"evaluate", "watch", "probe"}
            or not isinstance(value["events"], list) or not 1 <= len(value["events"]) <= MAX_EVENTS):
        raise ReceiveError("delivery envelope rejected")
    events = value["events"]
    subjects = set(incidents.WATCHER_SUBJECTS)
    if value["source"] in {"evaluate", "probe"}:
        if value["source"] == "probe" and not value["monitor"].startswith("edge-"):
            raise ReceiveError("invalid probe identity")
        subjects = set(incidents.required_subjects(value["source"]))
        if value["source"] == "evaluate":
            subjects.add(incidents.capacity.SUBJECT)
        allowed = len(subjects) + incidents.MAX_CHECKS + incidents.MAX_UNITS + 1
        for event in events:
            if isinstance(event, dict) and (
                incidents.matches(incidents.probe_pattern(value["source"]), event.get("subject"))
                or (value["source"] == "evaluate" and (
                    incidents.matches(incidents.UNIT_SIGNAL, event.get("subject"))
                    or event.get("subject") == incidents.BACKLOG_SUBJECT
                ))
            ):
                subjects.add(event["subject"])
        if len(subjects) > allowed:
            raise ReceiveError("too many probe subjects")
    try:
        incidents.validate_events(events, value["source"], value["monitor"], subjects)
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ReceiveError("event batch rejected") from None
    return value


def _private_token(token):
    if not isinstance(token, bytes) or not re.fullmatch(rb"[A-Za-z0-9._~+/-]{16,4096}", token):
        raise ReceiveError("receiver credential rejected")
    return token


def _database(path):
    path = Path(path)
    if not path.is_absolute() or path != path.resolve():
        raise ReceiveError("database path rejected")
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise ReceiveError("database directory rejected")
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ReceiveError("database file rejected")
    except FileNotFoundError:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    return path


def accept_once(body, authorization, *, token, monitor, source, database):
    """Commit an exact scoped batch, then return the sender's durable receipt."""
    expected_token = _private_token(token)
    if not isinstance(authorization, str) or len(authorization) > 7 + MAX_TOKEN or not authorization.startswith("Bearer "):
        raise ReceiveError("receiver authentication rejected")
    try:
        supplied = authorization[7:].encode("ascii", errors="strict")
    except UnicodeError:
        raise ReceiveError("receiver authentication rejected") from None
    if not hmac.compare_digest(supplied, expected_token):
        raise ReceiveError("receiver authentication rejected")
    if (not isinstance(monitor, str) or not re.fullmatch(LABEL, monitor)
            or not isinstance(source, str) or source not in {"evaluate", "watch", "probe"}):
        raise ReceiveError("receiver scope rejected")
    if not isinstance(body, bytes) or not 1 <= len(body) <= MAX_BODY:
        raise ReceiveError("delivery body size rejected")
    try:
        envelope = json.loads(body, object_pairs_hook=_unique)
    except (ValueError, TypeError, RecursionError, UnicodeDecodeError):
        raise ReceiveError("delivery JSON rejected") from None
    envelope = _scope(envelope)
    if envelope["monitor"] != monitor or envelope["source"] != source:
        raise ReceiveError("receiver scope mismatch")
    path = _database(database)
    payloads = [(event["event_id"], json.dumps(event, sort_keys=True, separators=(",", ":")))
                for event in envelope["events"]]
    db = None
    try:
        db = sqlite3.connect(path, timeout=2, isolation_level=None)
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("CREATE TABLE IF NOT EXISTS accepted_events ("
                   "monitor TEXT NOT NULL, source TEXT NOT NULL, event_id TEXT NOT NULL, payload TEXT NOT NULL, "
                   "PRIMARY KEY (monitor, source, event_id)) WITHOUT ROWID")
        db.execute("BEGIN IMMEDIATE")
        for event_id, payload in payloads:
            existing = db.execute(
                "SELECT payload FROM accepted_events WHERE monitor=? AND source=? AND event_id=?",
                (monitor, source, event_id),
            ).fetchone()
            if existing is None:
                db.execute("INSERT INTO accepted_events VALUES (?, ?, ?, ?)",
                           (monitor, source, event_id, payload))
            elif existing[0] != payload:
                raise ReceiveError("event ID payload conflict")
        db.execute("COMMIT")
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except ReceiveError:
        if db is not None and db.in_transaction:
            db.execute("ROLLBACK")
        raise
    except sqlite3.Error:
        if db is not None and db.in_transaction:
            db.execute("ROLLBACK")
        raise ReceiveError("durable receiver storage failed") from None
    except OSError:
        raise ReceiveError("durable receiver storage failed") from None
    finally:
        if db is not None:
            db.close()
    return {"schema": 1, "durable": True, "acceptedEventIds": [event_id for event_id, _ in payloads]}
