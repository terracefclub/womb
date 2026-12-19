"""Loopback-only HTTPS delivery tests with a durable synthetic receiver."""

from contextlib import closing, redirect_stderr, redirect_stdout
import http.server
import io
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
import sys
sys.path.insert(0, str(ROOT / "tools"))
import monitor_deliver
import monitor_incidents
import monitor_receive

BASE = int(time.time()) - 10
TOKEN = "synthetic-loopback-bearer-credential"


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = True


class DeliveryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("openssl"):
            raise unittest.SkipTest("openssl required for disposable TLS certificate")

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.root.chmod(0o700)
        self.state = self.root / "check.state"
        self.probe = self.root / "probe.json"
        self.probe.write_text(json.dumps([{
            "id": "home", "surface": "origin", "expected_status": 200,
            "status": 503, "https": "unexpected_status", "tls": "ok",
        }]))
        self._evaluate()
        self.ledger = self.root / "receiver.sqlite"
        self.cert = self.root / "server.pem"
        self.key = self.root / "server.key"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-keyout", str(self.key), "-out", str(self.cert),
        ], cwd=self.root, env={"PATH": os.environ["PATH"]}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20, check=True)
        self.key.chmod(0o600)
        self.cert.chmod(0o600)
        self.server = None

    def _evaluate(self):
        self.out, self.err = io.StringIO(), io.StringIO()
        with patch.object(monitor_incidents.time, "time", return_value=BASE):
            with redirect_stdout(self.out), redirect_stderr(self.err):
                result = monitor_incidents.main([
                    "evaluate", "--monitor", "fixture-app", "--state", str(self.state),
                    "--probe", str(self.probe), "--health-exit", "1",
                ])
        self.assertEqual(result, 0, self.err.getvalue())
        self.events = json.loads(self.out.getvalue())["events"]
        self.assertEqual(len(self.events), 2)

    def _config(self, port, token=TOKEN, ca=None):
        bearer = self.root / ("bearer-" + str(len(list(self.root.glob("bearer-*")))))
        bearer.write_text(token, encoding="ascii")
        bearer.chmod(0o600)
        config = self.root / ("delivery-" + str(port) + ".json")
        value = {
            "schema": 1, "host": "localhost", "address": "127.0.0.1", "port": port,
            "caFile": str(ca or self.cert), "bearerFile": str(bearer),
        }
        fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
        return config

    def _start(self, *, drop_first=False, reject=False, delay=0, wrong_receipt=False):
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_error(self, *_args):
                pass

            def log_message(self, *_args):
                pass

            def do_POST(self):
                if self.path != monitor_deliver.ENDPOINT_PATH:
                    self.send_error(404)
                    return
                if self.headers.get("Authorization") != "Bearer " + TOKEN or reject:
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= monitor_deliver.MAX_BODY:
                    self.send_error(413)
                    return
                body = self.rfile.read(length)
                try:
                    receipt = monitor_receive.accept_once(
                        body, self.headers.get("Authorization"), token=TOKEN.encode(),
                        monitor="fixture-app", source="evaluate", database=test.ledger,
                    )
                except monitor_receive.ReceiveError:
                    self.send_response(400)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                events = json.loads(body)["events"]
                if drop_first and not getattr(test, "dropped", False):
                    test.dropped = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                if delay:
                    time.sleep(delay)
                ack_ids = receipt["acceptedEventIds"]
                if wrong_receipt and ack_ids:
                    ack_ids[0] = "not-the-event"
                result = json.dumps({"schema": 1, "durable": True, "acceptedEventIds": ack_ids}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(result)))
                self.end_headers()
                self.wfile.write(result)

        server = Server(("127.0.0.1", 0), Handler)
        server.handle_error = lambda *_args: None
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert, self.key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.server = server
        self.server_thread = thread
        self.addCleanup(self._stop_server)
        return server.server_address[1]

    def _stop_server(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server_thread.join(timeout=2)
            self.server = None

    def _queue(self):
        result = monitor_deliver._cli([
            "drain", "--source", "evaluate", "--monitor", "fixture-app", "--state", str(self.state),
        ])
        return result["events"]

    def test_capacity_during_approved_hold_reaches_receiver_without_history(self):
        self.state = self.root / "healthy.state"
        approval = self.root / "approved.json"
        approval.write_text(json.dumps({"approved_at": BASE, "expires_at": BASE + 60}))
        self.probe.write_text(json.dumps([{
            "id": "home", "surface": "origin", "expected_status": 200,
            "status": 200, "https": "ok", "tls": "ok",
        }]))
        for free in (40, 40, 400):
            with patch.object(monitor_incidents.capacity, "sample", return_value=[BASE, 7, 1000, free]), \
                    patch.object(monitor_incidents.time, "time", return_value=BASE), redirect_stdout(io.StringIO()):
                self.assertEqual(monitor_incidents.main([
                    "evaluate", "--monitor", "fixture-app", "--state", str(self.state),
                    "--probe", str(self.probe), "--health-exit", "3",
                    "--approval", str(approval), "--capacity",
                ]), 0)
        cfg = self._config(self._start())
        result = monitor_deliver.deliver_once(self.state, "fixture-app", "evaluate", cfg)
        self.assertEqual(result, {"status": "delivered", "delivered": 2})
        self.assertEqual(self._queue(), [])
        with closing(sqlite3.connect(self.ledger)) as db, db:
            received = [json.loads(row[0]) for row in db.execute("select payload from accepted_events order by event_id")]
        self.assertEqual([event["reason"] for event in received], ["space_low", "healthy"])
        self.assertEqual(received[0]["incident_id"], received[1]["incident_id"])
        for event in received:
            self.assertEqual(event["subject"], "host-capacity")
            self.assertEqual(set(event), {"event_id", "incident_id", "subject", "phase", "reason", "observed_at"})

    def test_commit_lost_receipt_receiver_restart_retries_idempotently(self):
        port = self._start(drop_first=True)
        config = self._config(port)
        with self.assertRaises(monitor_deliver.DeliveryError):
            monitor_deliver.deliver_once(self.state, "fixture-app", "evaluate", config)
        self.assertEqual([event["event_id"] for event in self._queue()],
                         [event["event_id"] for event in self.events])
        # Receiver process stops and restarts with its committed ledger intact.
        self._stop_server()
        port = self._start()
        config = self._config(port)
        result = monitor_deliver.deliver_once(self.state, "fixture-app", "evaluate", config)
        self.assertEqual(result, {"status": "delivered", "delivered": 2})
        self.assertEqual(self._queue(), [])
        with closing(sqlite3.connect(self.ledger)) as db, db:
            ids = [row[0] for row in db.execute(
                "select event_id from accepted_events where monitor=? and source=? order by event_id",
                ("fixture-app", "evaluate"),
            )]
            self.assertEqual(ids, [event["event_id"] for event in self.events])
            self.assertEqual(len(ids), 2)

    def test_rejection_and_slow_receipt_preserve_queue(self):
        port = self._start(reject=True)
        with self.assertRaises(monitor_deliver.DeliveryError):
            monitor_deliver.deliver_once(self.state, "fixture-app", "evaluate", self._config(port))
        self.assertEqual(len(self._queue()), 2)
        self._stop_server()
        port = self._start(delay=0.4)
        with patch.object(monitor_deliver, "REQUEST_SECONDS", 0.05):
            with self.assertRaises(monitor_deliver.DeliveryError):
                monitor_deliver.deliver_once(self.state, "fixture-app", "evaluate", self._config(port))
        self.assertEqual(len(self._queue()), 2)

    def test_wrong_tls_identity_is_refused_before_sending_events(self):
        config = self._config(self._start())
        value = json.loads(config.read_text())
        value["host"] = "wrong.terrace.invalid"
        config.write_text(json.dumps(value))
        with self.assertRaises(monitor_deliver.DeliveryError):
            monitor_deliver.deliver_once(self.state, "fixture-app", "evaluate", config)
        self.assertEqual(len(self._queue()), 2)
        with closing(sqlite3.connect(self.ledger)) as db, db:
            self.assertEqual(db.execute(
                "select count(*) from sqlite_master where type='table' and name='accepted_events'"
            ).fetchone()[0], 0)

    def test_deadline_restores_process_handler_and_does_not_steal_existing_alarm(self):
        previous = signal.getsignal(signal.SIGALRM)
        config = self._config(self._start(delay=0.3))
        with patch.object(monitor_deliver, "REQUEST_SECONDS", 0.1):
            with self.assertRaises(monitor_deliver.DeliveryError):
                monitor_deliver.deliver_once(self.state, "fixture-app", "evaluate", config)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        self.assertEqual(signal.getsignal(signal.SIGALRM), previous)
        with patch.object(signal, "getitimer", return_value=(2.0, 0.0)):
            with self.assertRaisesRegex(monitor_deliver.DeliveryError, "deadline unavailable"):
                monitor_deliver.deliver_once(self.state, "fixture-app", "evaluate", config)
        self.assertEqual(len(self._queue()), 2)

    def test_mismatched_durable_receipt_does_not_ack_queue(self):
        port = self._start(wrong_receipt=True)
        with self.assertRaises(monitor_deliver.DeliveryError):
            monitor_deliver.deliver_once(self.state, "fixture-app", "evaluate", self._config(port))
        self.assertEqual(len(self._queue()), 2)


if __name__ == "__main__":
    unittest.main()
