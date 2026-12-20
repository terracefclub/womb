"""End-to-end monitoring drill with synthetic inputs and two loopback TLS listeners."""

from argparse import Namespace
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))
import monitor_collect
import monitor_deliver
import monitor_receive
import monitor_schedule

MONITOR = "fixture-app"
# Delivery drains and acknowledges against its real wall clock.
BASE = int(time.time()) - 120
APP_HOST = "app-drill.invalid"
SINK_HOST = "sink-drill.invalid"
PRIVATE_MARKER = b"private-synthetic-app-response"


class ResponseHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def respond(self, code, body=b""):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def loopback_tls(tls, handler):
    class Server(HTTPServer):
        timeout = 0.05

        def get_request(self):
            client, address = super().get_request()
            try:
                client.settimeout(2)
                return tls.wrap_socket(client, server_side=True), address
            except OSError:
                client.close()
                raise

        def handle_error(self, *_args):
            # The client checks the fixed result. Avoid dumping request details.
            pass

    with Server(("127.0.0.1", 0), handler) as server:
        done = threading.Event()

        def serve():
            while not done.is_set():
                server.handle_request()

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        try:
            yield server.server_port
        finally:
            done.set()
            worker.join(timeout=6)
            if worker.is_alive():
                raise AssertionError("loopback monitoring fixture did not stop")


def write_private(path, text):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        stream.write(text)
    return path


class MonitorDrillTest(unittest.TestCase):
    def setUp(self):
        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("OpenSSL required for the temporary loopback certificate")
        scratch = tempfile.TemporaryDirectory(prefix="terrace-monitor-drill-")
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.root), "PYTHONDONTWRITEBYTECODE": "1"}
        self.checker = self.root / "checker"
        self.observer = self.root / "observer"
        self.receiver = self.root / "receiver"
        self.delivery_tools = self.root / "delivery-tools"
        for directory in (self.checker, self.observer, self.receiver, self.delivery_tools):
            directory.mkdir(mode=0o700)
        # The sender's drain subprocess can write bytecode. Stage exact source copies privately.
        for name in ("monitor_deliver.py", "monitor_incidents.py", "monitor_capacity.py", "https_probe.py"):
            shutil.copyfile(TOOLS / name, self.delivery_tools / name)
        self.state = self.checker / "evaluate.state"
        self.watch_state = self.observer / "watch.state"
        self.heartbeat = self.observer / "checker-copy.state"
        self.ledger = self.receiver / "sink.sqlite"
        self.health = write_private(self.checker / "health-exit", "0\n")
        self.check_clock = write_private(self.checker / "clock", f"{BASE}\n")
        self.watch_clock = write_private(self.observer / "clock", f"{BASE}\n")
        self.approval = self.checker / "hold.json"
        self.tokens = {source: secrets.token_hex(32) for source in ("evaluate", "watch", "probe")}
        self.app_down = threading.Event()
        self.evaluator = write_private(self.root / "clocked_evaluator.py", f"""
from pathlib import Path
import sys
from unittest.mock import patch
sys.path.insert(0, {str(TOOLS)!r})
import monitor_incidents
clock = Path({str(self.watch_clock)!r} if sys.argv[1] == "watch" else {str(self.check_clock)!r})
with patch.object(monitor_incidents.time, "time", return_value=int(clock.read_text())):
    raise SystemExit(monitor_incidents.main())
""")
        self.health_script = write_private(self.root / "fixture_health.py", """
from pathlib import Path
import sys
result = int(Path(sys.argv[1]).read_text())
raise SystemExit(result if result in (0, 1, 3) else 125)
""")
        self.cert = self.root / "tls.pem"
        key = self.root / "tls.key"
        config = write_private(self.root / "openssl.conf", f"""
[req]
distinguished_name=dn
x509_extensions=extensions
[dn]
[extensions]
basicConstraints=critical,CA:TRUE
subjectAltName=DNS:{APP_HOST},DNS:{SINK_HOST}
""")
        result = subprocess.run(
            [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
             "-subj", f"/CN={APP_HOST}", "-config", str(config), "-keyout", str(key), "-out", str(self.cert)],
            env=self.env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
        )
        self.assertEqual(result.returncode, 0, "loopback TLS certificate generation failed")
        self.cert.chmod(0o600)
        key.chmod(0o600)
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(self.cert, key)

    def app_handler(self):
        down = self.app_down

        class App(ResponseHandler):
            def do_GET(self):
                code = (503 if down.is_set() else 200) if self.path == "/ready" else 404
                self.respond(code, PRIVATE_MARKER)

        return App

    def sink_handler(self):
        credentials = {"Bearer " + token: (source, token.encode()) for source, token in self.tokens.items()}
        ledger = self.ledger

        class Sink(ResponseHandler):
            def do_POST(self):
                if self.path != monitor_deliver.ENDPOINT_PATH:
                    self.respond(404)
                    return
                authorization = self.headers.get("Authorization")
                scope = credentials.get(authorization)
                if scope is None:
                    self.respond(401)
                    return
                length = self.headers.get("Content-Length", "")
                if (len(length) > 7 or not length.isascii() or not length.isdecimal()
                        or not 0 < int(length) <= monitor_deliver.MAX_BODY):
                    self.respond(400)
                    return
                source, token = scope
                try:
                    receipt = monitor_receive.accept_once(
                        self.rfile.read(int(length)), authorization, token=token,
                        monitor="edge-fixture" if source == "probe" else MONITOR,
                        source=source, database=ledger,
                    )
                except monitor_receive.ReceiveError:
                    self.respond(400)
                    return
                self.respond(200, json.dumps(receipt).encode())

        return Sink

    def configure(self, app_port, sink_port):
        self.probe_config = write_private(self.checker / "probe.json", json.dumps([{
            "id": "ready", "surface": "origin", "host": APP_HOST, "address": "127.0.0.1",
            "port": app_port, "path": "/ready", "expect": 200,
        }]))
        self.delivery = {}
        for source, directory in (("evaluate", self.checker), ("watch", self.observer), ("probe", self.checker)):
            token = write_private(directory / f"bearer-{source}", self.tokens[source])
            self.delivery[source] = write_private(directory / f"delivery-{source}.json", json.dumps({
                "schema": 1, "host": SINK_HOST, "address": "127.0.0.1", "port": sink_port,
                "caFile": str(self.cert), "bearerFile": str(token),
            }))

    def receipt(self, output):
        self.assertTrue(PRIVATE_MARKER not in output, "app response leaked into monitoring output")
        self.assertTrue(all(token.encode() not in output for token in self.tokens.values()),
                        "fixture credentials leaked into monitoring output")
        return json.loads(output)

    def cli(self, script, *arguments, timeout=12):
        result = subprocess.run(
            [sys.executable, "-B", str(script), *map(str, arguments)], env=self.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout,
        )
        self.assertEqual(result.returncode, 0, "monitor fixture command failed")
        return self.receipt(result.stdout)

    def deliver(self, source, events):
        state = self.state if source == "evaluate" else self.watch_state if source == "watch" else self.edge_state
        monitor = "edge-fixture" if source == "probe" else MONITOR
        result = self.cli(self.delivery_tools / "monitor_deliver.py", "--config", self.delivery[source],
                          "--source", source, "--monitor", monitor, "--state", state, timeout=35)
        self.assertEqual(result, {"status": "delivered" if events else "empty", "delivered": len(events)})
        queue = self.cli(TOOLS / "monitor_incidents.py", "drain", "--source", source,
                         "--monitor", monitor, "--state", state)
        self.assertEqual(queue["events"], [])

    def collect(self, seconds, health):
        self.check_clock.write_text(f"{BASE + seconds}\n")
        self.health.write_text(f"{health}\n")
        output = io.StringIO()
        with (
            patch.dict(os.environ, self.env, clear=True),
            patch.object(monitor_collect, "health_command",
                         return_value=[sys.executable, "-IB", str(self.health_script), str(self.health)]),
            patch.object(monitor_collect, "EVALUATOR", self.evaluator),
            redirect_stdout(output), redirect_stderr(io.StringIO()),
        ):
            status = monitor_collect.main([
                "--monitor", MONITOR, "--state", str(self.state), "--scope", "independent",
                "--config", str(self.probe_config), "--ca-file", str(self.cert), "--warn-days", "1",
                "--approval", str(self.approval),
            ])
        self.assertEqual(status, 0, "collector did not complete")
        receipt = self.receipt(output.getvalue().encode())
        self.deliver("evaluate", receipt["events"])
        return receipt["events"]

    def publish(self):
        candidate = self.heartbeat.with_suffix(".incoming")
        write_private(candidate, self.state.read_text())
        candidate.replace(self.heartbeat)

    def watch(self, seconds):
        self.watch_clock.write_text(f"{BASE + seconds}\n")
        receipt = self.cli(self.evaluator, "watch", "--monitor", MONITOR, "--state", self.watch_state,
                           "--heartbeat", self.heartbeat, "--max-age", 60)
        self.deliver("watch", receipt["events"])
        return receipt["events"]

    def active(self, seconds, health=0):
        events = self.collect(seconds, health)
        self.publish()
        self.assertEqual(self.watch(seconds), [])
        return events

    def transition(self, events, subject, phase, reason, incident=None):
        self.assertEqual(len(events), 1)
        event, = events
        self.assertEqual((event["subject"], event["phase"], event["reason"]), (subject, phase, reason))
        if incident is not None:
            self.assertEqual(event["incident_id"], incident)
        return event

    def test_real_probe_delivery_and_independent_watcher_each_deduplicate_recovery(self):
        with loopback_tls(self.tls, self.app_handler()) as app, loopback_tls(self.tls, self.sink_handler()) as sink:
            self.configure(app, sink)
            self.assertEqual(self.active(0), [])
            route = "https/origin/ready"
            self.app_down.set()
            self.check_clock.write_text(f"{BASE + 1}\n")
            # Run the real collector with the fixture health command and evaluator clock.
            # The scheduler still launches both children and the sender drives the real drain CLI.
            collector = write_private(self.root / "schedule-collector.py", f"""
import sys
from unittest.mock import patch
sys.path.insert(0, {str(TOOLS)!r})
import monitor_collect
health = [sys.executable, "-IB", {str(self.health_script)!r}, {str(self.health)!r}]
with (
    patch.object(monitor_collect, "health_command", return_value=health),
    patch.object(monitor_collect, "EVALUATOR", {str(self.evaluator)!r}),
):
    raise SystemExit(monitor_collect.main())
""")
            args = Namespace(monitor=MONITOR, state=self.state, scope="independent",
                             probes=self.probe_config, delivery=self.delivery["evaluate"],
                             ca_file=self.cert)
            with (
                patch.dict(os.environ, self.env, clear=True),
                patch.object(monitor_schedule, "COLLECT", collector),
                patch.object(monitor_schedule, "DELIVER", self.delivery_tools / "monitor_deliver.py"),
            ):
                self.assertTrue(monitor_schedule.cycle(
                    args, deadline=time.monotonic() + 15, wall_deadline=time.time() + 15,
                ))
            state = json.loads(self.state.read_bytes())
            self.assertEqual(state["observed_at"], BASE + 1)
            self.assertEqual(state["active"], {route: 1})
            self.assertEqual(state["pending_events"], [])
            with closing(sqlite3.connect(self.ledger, timeout=2)) as database:
                rows = database.execute(
                    "SELECT payload FROM accepted_events WHERE monitor = ? AND source = ?",
                    (MONITOR, "evaluate"),
                ).fetchall()
            outage = self.transition([self.receipt(body.encode()) for body, in rows],
                                     route, "opened", "https_failed")
            self.assertEqual(outage["observed_at"], state["observed_at"])
            self.publish()
            self.assertEqual(self.watch(1), [])
            self.assertEqual(self.active(2), [])
            self.app_down.clear()
            app_back = self.transition(self.active(3), route, "recovered", "healthy", outage["incident_id"])

            write_private(self.approval, json.dumps({"approved_at": BASE + 4, "expires_at": BASE + 8}))
            self.assertEqual(self.active(4, health=3), [])
            self.assertEqual(self.active(7, health=3), [])
            held = self.transition(self.active(8, health=3), "host-health", "opened", "hold_expired")
            self.assertEqual(self.active(9, health=3), [])
            released = self.transition(self.active(10), "host-health", "recovered", "healthy", held["incident_id"])

            backup = self.transition(self.active(11, health=1), "host-health", "opened", "host_failed")
            self.assertEqual(self.active(12, health=1), [])
            caught_up = self.transition(self.active(13), "host-health", "recovered", "healthy", backup["incident_id"])

            # Stop calling the checker and leave the last observer-side receipt in place.
            self.assertEqual(self.watch(72), [])
            absent = self.transition(self.watch(73), "checker-heartbeat", "opened", "heartbeat_stale")
            self.assertEqual(self.watch(74), [])
            self.assertEqual(self.collect(75, health=0), [])
            self.assertEqual(self.watch(75), [])
            self.publish()
            resumed = self.transition(self.watch(75), "checker-heartbeat", "recovered", "healthy", absent["incident_id"])
            self.assertEqual(self.watch(76), [])

            expected = {
                event["event_id"]: ("evaluate", event)
                for event in (outage, app_back, held, released, backup, caught_up)
            }
            expected.update({event["event_id"]: ("watch", event) for event in (absent, resumed)})
            self.assertEqual(len(expected), 8)
            self.assertEqual(len({e["incident_id"] for e in (outage, held, backup, absent)}), 4)
            with closing(sqlite3.connect(self.ledger, timeout=2)) as database:
                rows = database.execute("SELECT event_id, source, payload FROM accepted_events").fetchall()
            self.assertEqual(len(rows), 8)
            self.assertEqual({key: (source, self.receipt(body.encode())) for key, source, body in rows}, expected)


    def test_probe_only_edge_schedule_delivers_durable_outage_and_recovery_without_host_health(self):
        with loopback_tls(self.tls, self.app_handler()) as app, loopback_tls(self.tls, self.sink_handler()) as sink:
            self.configure(app, sink)
            state_path = self.checker / "edge.state"
            monitor = "edge-fixture"
            route = "https/origin/ready"
            collector = write_private(self.root / "edge-collector.py", f"""
import sys
from unittest.mock import patch
sys.path.insert(0, {str(TOOLS)!r})
import monitor_collect
with (
    patch.object(monitor_collect, "capture_health", side_effect=AssertionError("host health called")),
    patch.object(monitor_collect, "EVALUATOR", {str(self.evaluator)!r}),
):
    raise SystemExit(monitor_collect.main())
""")
            args = Namespace(monitor=monitor, state=state_path, scope="independent", probe_only=True,
                             probes=self.probe_config, delivery=self.delivery["probe"], ca_file=self.cert)

            def tick(seconds, active):
                self.check_clock.write_text(f"{BASE + seconds}\n")
                self.assertTrue(monitor_schedule.cycle(
                    args, deadline=time.monotonic() + 15, wall_deadline=time.time() + 15,
                ))
                state = self.receipt(state_path.read_bytes())
                self.assertEqual(state["mode"], "probe")
                self.assertEqual(state["monitor"], monitor)
                self.assertEqual(state["observed_at"], BASE + seconds)
                self.assertEqual(state["subjects"], [route, "probe-input"])
                self.assertEqual(state["active"], active)
                self.assertEqual(state["sequence"], seconds)
                self.assertEqual(state["pending_events"], [])
                self.assertIsNone(state["hold"])
                self.assertNotIn("capacity", state)

            with (
                patch.dict(os.environ, self.env, clear=True),
                patch.object(monitor_schedule, "COLLECT", collector),
                patch.object(monitor_schedule, "DELIVER", self.delivery_tools / "monitor_deliver.py"),
            ):
                self.app_down.set()
                tick(1, {route: 1})
                self.app_down.clear()
                tick(2, {})

            with closing(sqlite3.connect(self.ledger, timeout=2)) as database:
                rows = database.execute(
                    "SELECT monitor, source, event_id, payload FROM accepted_events ORDER BY event_id",
                ).fetchall()
            prefix = f"{monitor}:probe:"
            self.assertEqual([(label, source, event_id) for label, source, event_id, _ in rows],
                             [(monitor, "probe", prefix + "1"), (monitor, "probe", prefix + "2")])
            opened, recovered = [self.receipt(body.encode()) for _, _, _, body in rows]
            self.transition([opened], route, "opened", "https_failed", prefix + "1")
            self.transition([recovered], route, "recovered", "healthy", opened["incident_id"])
            self.assertEqual([opened["observed_at"], recovered["observed_at"]], [BASE + 1, BASE + 2])


if __name__ == "__main__":
    unittest.main()
