"""Synthetic HTTPS origin and watcher sink, confined to the isolated proof network."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import sys

import monitor_receive

BASE = Path("/root/heartbeat-proof")
PROBE = BASE / "probe-bearer"
WATCH = BASE / "watch-bearer"
LEDGER = BASE / "events.sqlite"
MONITOR = "edge-fixture"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        ready = 503 if (BASE / "outage").exists() else 204
        self.send_response(ready if self.path == "/ready" else 404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        peer = self.client_address[0]
        if (peer not in {"127.0.0.1", socket.gethostbyname("checker")}
                or self.path != "/v1/terrace-monitor/events"
                or not 0 < length <= monitor_receive.MAX_BODY):
            self.send_error(400)
            return
        source, credential = ("watch", WATCH) if peer == "127.0.0.1" else ("probe", PROBE)
        receipt = monitor_receive.accept_once(
            self.rfile.read(length), self.headers.get("Authorization"),
            token=credential.read_bytes(), monitor=MONITOR, source=source, database=LEDGER,
        )
        payload = json.dumps(receipt).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def configure(address, credential):
    (BASE / "delivery.json").write_text(json.dumps({
        "schema": 1, "host": "observer", "address": address, "port": 9444,
        "caFile": str(BASE / "ca.pem"), "bearerFile": str(credential),
    }))


def serve():
    for credential in (WATCH, PROBE):
        credential.write_text(secrets.token_hex(32))
    configure("127.0.0.1", WATCH)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(BASE / "observer.pem", BASE / "observer.key")
    with HTTPServer(("0.0.0.0", 9444), Handler) as server:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.serve_forever()


def checker(start, end, run):
    configure(socket.gethostbyname("observer"), PROBE)
    (BASE / "checks.json").write_text(json.dumps([{
        "surface": "public", "id": "ready", "host": "observer",
        "path": "/ready", "port": 9444, "expect": 204,
    }]))
    (BASE / "publish.json").write_text(json.dumps({
        "schema": 1, "pairRun": run, "notBefore": start, "expiresAt": end,
        "url": "https://observer:9443/v1/heartbeat", "caFile": str(BASE / "ca.pem"),
        "certFile": str(BASE / "checker.pem"), "keyFile": str(BASE / "checker.key"),
        "sequenceFile": str(BASE / "sequence.json"),
    }))


def verify():
    import sqlite3

    with sqlite3.connect(f"file:{LEDGER}?mode=ro", uri=True) as database:
        rows = database.execute(
            "SELECT source, payload FROM accepted_events ORDER BY event_id"
        ).fetchall()
    assert len(rows) == 4
    for source, subject, reason in (
        ("probe", "https/public/ready", "https_failed"),
        ("watch", "checker-heartbeat", "heartbeat_stale"),
    ):
        opened, recovered = [json.loads(data) for kind, data in rows if kind == source]
        assert opened["subject"] == recovered["subject"] == subject
        assert opened["phase"] == "opened" and opened["reason"] == reason
        assert recovered["phase"] == "recovered" and recovered["incident_id"] == opened["incident_id"]
    assert json.loads((BASE / "incidents.json").read_text())["pending_events"] == []


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1] == "checker":
        checker(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4])
    elif sys.argv[1] == "serve":
        serve()
    elif sys.argv[1] == "verify":
        verify()
    else:
        raise SystemExit(2)
