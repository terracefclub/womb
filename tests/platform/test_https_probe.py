from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest

PROBE = Path(__file__).resolve().parents[2] / "tools" / "https_probe.py"
MARKER = "synthetic-private-fixture"
ORIGIN_NAME = "origin.invalid"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, dict(self.headers)))
        self.server.sni.append(self.connection.fixture_sni)
        if self.path == "/stall":
            self.server.release.wait(timeout=8)
            return
        status = self.server.statuses.get(self.path, 404)
        self.send_response(status)
        self.send_header("Set-Cookie", f"fixture={MARKER}")
        if status == 302:
            self.send_header("Location", f"/trap?fixture={MARKER}")
        self.end_headers()
        try:
            self.wfile.write(MARKER.encode())
        except OSError:
            pass

    def log_message(self, *_args):
        pass


class HttpsProbeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        cls.scratch = Path(directory.name)
        cls.cert = cls.scratch / "cert.pem"
        key = cls.scratch / "key.pem"
        config = cls.scratch / "openssl.cnf"
        config.write_text(
            f"[req]\ndistinguished_name=dn\nx509_extensions=extensions\n"
            f"[dn]\n[extensions]\nsubjectAltName=DNS:localhost,DNS:{ORIGIN_NAME}\n",
            encoding="utf-8",
        )
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "7",
                "-subj", "/CN=localhost", "-config", str(config),
                "-keyout", str(key), "-out", str(cls.cert),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=10,
        )
        cls.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.context.load_cert_chain(cls.cert, key)
        cls.context.sni_callback = cls.capture_sni

    @staticmethod
    def capture_sni(connection, hostname, _context):
        connection.fixture_sni = hostname

    @contextmanager
    def fixture(self):
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            server.socket = self.context.wrap_socket(server.socket, server_side=True)
            server.socket.settimeout(2)
            server.requests = []
            server.sni = []
            server.statuses = {"/ready": 200, "/admin": 403, "/redirect": 302}
            server.release = threading.Event()
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                yield server
            finally:
                server.release.set()
                server.shutdown()
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive())

    @staticmethod
    def check(port, surface, path, status):
        entry = {
            "id": surface + path.replace("/", "-"),
            "surface": surface,
            "host": "localhost",
            "path": path,
            "expect": status,
            "port": port,
        }
        if surface == "origin":
            entry.update(host=ORIGIN_NAME, address="127.0.0.1")
        return entry

    def invoke(self, checks, scope="independent", *flags):
        config = self.scratch / "probe.json"
        config.write_text(checks if isinstance(checks, str) else json.dumps(checks), encoding="utf-8")
        return subprocess.run(
            [
                sys.executable, "-I", str(PROBE), "--scope", scope,
                "--config", str(config), *map(str, flags),
            ],
            capture_output=True,
            text=True,
            timeout=45,
            env={
                **os.environ,
                "HTTPS_PROXY": "http://127.0.0.1:1",
                "SSLKEYLOGFILE": str(self.scratch / "tls-keys"),
            },
        )

    def run_probe(self, checks, scope="independent", warn_days=1):
        run = self.invoke(checks, scope, "--ca-file", self.cert, "--warn-days", warn_days)
        self.assertEqual(run.stderr, "")
        self.assertNotIn(MARKER, run.stdout)
        self.assertNotIn(ORIGIN_NAME, run.stdout)
        self.assertNotIn("localhost", run.stdout)
        self.assertFalse((self.scratch / "tls-keys").exists())
        return run.returncode, json.loads(run.stdout)

    def test_origin_and_public_paths_fail_independently_and_recover(self):
        with self.fixture() as origin, self.fixture() as public:
            checks = [
                self.check(origin.server_port, "origin", "/ready", 200),
                self.check(public.server_port, "public", "/ready", 200),
            ]
            self.assertEqual(self.run_probe(checks)[0], 0)
            self.assertEqual(origin.requests[0][1]["Host"], f"{ORIGIN_NAME}:{origin.server_port}")
            self.assertEqual(origin.sni, [ORIGIN_NAME])

            origin.statuses["/ready"] = 503
            code, results = self.run_probe(checks)
            self.assertEqual(code, 1)
            self.assertEqual([result["https"] for result in results], ["unexpected_status", "ok"])
            self.assertEqual([result["tls"] for result in results], ["ok", "ok"])

            origin.statuses["/ready"] = 200
            self.assertEqual(self.run_probe(checks)[0], 0)

    def test_unexpected_public_access_and_redirect_never_leak_content_or_credentials(self):
        with self.fixture() as public:
            check = self.check(public.server_port, "public", "/admin", 403)
            self.assertEqual(self.run_probe([check])[0], 0)
            for unexpected_status in (200, 302, 404):
                with self.subTest(unexpected_status=unexpected_status):
                    public.statuses["/admin"] = unexpected_status
                    code, results = self.run_probe([check])
                    self.assertEqual(code, 1)
                    self.assertEqual(results[0]["https"], "unexpected_status")
                    self.assertEqual(results[0]["status"], unexpected_status)
            self.assertEqual([path for path, _ in public.requests], ["/admin"] * 4)
            for _, headers in public.requests:
                self.assertFalse({"Authorization", "Proxy-Authorization", "Cookie"}.intersection(headers))

    def test_private_scope_accepts_its_own_positive_and_negative_paths(self):
        with self.fixture() as private:
            entries = [
                self.check(private.server_port, "private", "/ready", 200),
                self.check(private.server_port, "private", "/admin", 403),
            ]
            self.assertEqual(self.invoke(entries, "independent").returncode, 2)
            self.assertEqual(private.requests, [])
            self.assertEqual(self.run_probe(entries, "private")[0], 0)

    def test_bad_trust_and_hostname_fail_before_request(self):
        with self.fixture() as origin:
            check = self.check(origin.server_port, "origin", "/ready", 200)
            unknown_ca = self.invoke([check])
            self.assertEqual(unknown_ca.returncode, 1)
            self.assertEqual(json.loads(unknown_ca.stdout)[0]["tls"], "verification_failed")
            check["host"] = "wrong.invalid"
            code, results = self.run_probe([check])
            self.assertEqual(code, 1)
            self.assertEqual(results[0]["tls"], "verification_failed")
            self.assertEqual(origin.requests, [])

    def test_certificate_warning_is_independent_of_healthy_https(self):
        with self.fixture() as public:
            check = self.check(public.server_port, "public", "/ready", 200)
            code, results = self.run_probe([check], warn_days=8)
            self.assertEqual((code, results[0]["https"], results[0]["tls"]), (1, "ok", "expiring"))

    def test_missing_listener_and_stalled_response(self):
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            missing = self.check(unused.getsockname()[1], "origin", "/ready", 200)
        self.assertEqual(self.run_probe([missing])[1][0]["https"], "unreachable")
        with self.fixture() as public:
            stalled = self.check(public.server_port, "public", "/stall", 200)
            code, results = self.run_probe([stalled])
            self.assertEqual((code, results[0]["https"]), (1, "timeout"))
            self.assertEqual([path for path, _ in public.requests], ["/stall"])

    def test_config_rejects_unsafe_or_ambiguous_checks_before_making_requests(self):
        with self.fixture() as public:
            check = self.check(public.server_port, "public", "/ready", 200)
            bad_configs = [
                [check, {**check, "path": f"/ready?fixture={MARKER}"}],
                [{**check, "host": f"{MARKER}@localhost"}],
                [{**check, "headers": {"Cookie": MARKER}}],
                [{**check, "address": "127.0.0.1"}],
                [{**check, "surface": "origin"}],
                [check, check],
                json.dumps([check]).replace('"host":', '"host": "localhost", "host":'),
            ]
            for config in bad_configs:
                run = self.invoke(config)
                self.assertEqual((run.returncode, run.stdout), (2, ""))
                self.assertEqual(run.stderr, "Invalid HTTPS probe configuration.\n")
            self.assertEqual(public.requests, [])


if __name__ == "__main__":
    unittest.main()
