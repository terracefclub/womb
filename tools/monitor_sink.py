#!/usr/bin/env python3
"""Receive monitor events and heartbeats on a separate machine, watch for silence, and hand each event to a destination."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import subprocess
import sys
import threading
import time

import monitor_deliver as deliver
import monitor_incidents as incidents
import monitor_receive as receive

NOTIFY_SECONDS = 30
BATCH = 128


def monitors(tokens):
    """One token file per monitor identity; the files are the list of hosts expected to report."""
    found = {}
    for path in sorted(Path(tokens).iterdir()):
        if incidents.matches(incidents.LABEL, path.name):
            found[path.name] = path.read_bytes().strip()
    return found


def authenticated(found, authorization):
    for name, token in found.items():
        if authorization and hmac.compare_digest(authorization.encode(), b"Bearer " + token):
            return name
    return None


class Sink:
    def __init__(self, tokens, state, max_age, notify=None):
        self.tokens, self.state = Path(tokens), Path(state).resolve()
        self.max_age, self.notify = max_age, notify
        self.database = self.state / "events.sqlite"
        self.lock = threading.Lock()

    def accept(self, path, authorization, body):
        found = monitors(self.tokens)
        monitor = authenticated(found, authorization)
        if monitor is None:
            raise receive.ReceiveError("receiver authentication rejected")
        if path == deliver.HEARTBEAT_PATH:
            if json.loads(body) != {"schema": 1, "monitor": monitor}:
                raise receive.ReceiveError("heartbeat rejected")
            # The observer's own clock decides freshness.
            with self.lock:
                temporary = self.state / f"{monitor}.heartbeat.new"
                temporary.write_text(str(int(time.time())))
                temporary.replace(self.state / f"{monitor}.heartbeat")
            return {"schema": 1, "accepted": True}
        if path != deliver.ENDPOINT_PATH:
            raise receive.ReceiveError("unknown path")
        with self.lock:
            return receive.accept_once(body, authorization, token=found[monitor], monitor=monitor,
                                       source="evaluate", database=self.database)

    def age_status(self, monitor, now):
        try:
            seen = int((self.state / f"{monitor}.heartbeat").read_text())
        except (OSError, ValueError):
            return "missing"
        return "stale" if now - seen >= self.max_age else "fresh"

    def send(self, record):
        line = json.dumps(record, sort_keys=True, separators=(",", ":"))
        if not self.notify:
            print(line, flush=True)
            return True
        try:
            result = subprocess.run([self.notify], input=line.encode(), stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=NOTIFY_SECONDS, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def check(self, started=None, now=None):
        """One pass: judge every heartbeat, then forward what has not reached the destination yet."""
        now = int(time.time()) if now is None else now
        for monitor in monitors(self.tokens):
            # One host's broken state must not silence the others.
            try:
                self.watch(monitor, started, now)
            except (ValueError, OSError):
                print(f"Observer watch failed for {monitor}; it will run again.", file=sys.stderr, flush=True)
        self.forward_received()

    def watch(self, monitor, started, now):
        status = self.age_status(monitor, now)
        # Every host gets one window after the observer starts, also after its own outage.
        if status != "fresh" and started is not None and now - started < self.max_age:
            return
        watch = self.state / f"{monitor}.watch"
        with incidents.locked_state(watch):
            incidents.observe_heartbeat(watch, monitor, status, now, limit=incidents.QUEUE_LIMIT)
            state = incidents.load_state(watch, "watch", monitor, now)
            remaining = list(state.get("pending_events", []))
            while remaining and self.send({"monitor": monitor, "source": "watch", **remaining[0]}):
                remaining.pop(0)
            state["pending_events"] = remaining
            incidents.save_state(watch, state)

    def forward_received(self):
        with self.lock:
            if not self.database.exists():
                return
            database = sqlite3.connect(self.database, timeout=5)
        try:
            database.execute("CREATE TABLE IF NOT EXISTS forwarded (monitor TEXT NOT NULL, event_id TEXT NOT NULL, "
                             "PRIMARY KEY (monitor, event_id)) WITHOUT ROWID")
            rows = database.execute(
                "SELECT a.monitor, a.event_id, a.payload FROM accepted_events a LEFT JOIN forwarded f "
                "ON f.monitor=a.monitor AND f.event_id=a.event_id WHERE f.event_id IS NULL").fetchall()
            rows.sort(key=lambda row: (row[0], int(row[1].rsplit(":", 1)[1])))
            # A rejected event holds back only its own host, which keeps its order.
            sent, blocked = 0, set()
            for monitor, event_id, payload in rows:
                if sent >= BATCH:
                    break
                if monitor in blocked:
                    continue
                if not self.send({"monitor": monitor, "source": "evaluate", **json.loads(payload)}):
                    blocked.add(monitor)
                    continue
                with database:
                    database.execute("INSERT INTO forwarded VALUES (?, ?)", (monitor, event_id))
                sent += 1
        finally:
            database.close()


def server(sink, address, certificate, key):
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_3
    tls.load_cert_chain(certificate, key)
    listener = ThreadingHTTPServer(address, handler(sink))
    # The handshake runs in the request thread under its timeout, never in accept().
    listener.socket = tls.wrap_socket(listener.socket, server_side=True, do_handshake_on_connect=False)
    return listener


def handler(sink):
    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *_args):
            pass

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= receive.MAX_BODY:
                    raise ValueError
                receipt = sink.accept(self.path, self.headers.get("Authorization"), self.rfile.read(length))
            except (ValueError, OSError, UnicodeError, RecursionError):
                self.send_error(400)
                return
            payload = json.dumps(receipt).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=9444)
    parser.add_argument("--certificate", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--tokens", required=True, type=Path, help="directory with one bearer file per monitor")
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--max-age", type=int, default=300, help="seconds of silence before an alert")
    parser.add_argument("--interval", type=int, default=30)
    parser.add_argument("--notify", help="program that receives one JSON event on stdin; default is the journal")
    args = parser.parse_args(argv)
    os.umask(0o077)
    sink = Sink(args.tokens, args.state, args.max_age, args.notify)
    listener = server(sink, (args.listen, args.port), args.certificate, args.key)
    threading.Thread(target=listener.serve_forever, daemon=True).start()
    started = int(time.time())
    while True:
        try:
            sink.check(started)
        except (ValueError, OSError, sqlite3.Error):
            print("Observer check failed; it will run again.", file=sys.stderr, flush=True)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
