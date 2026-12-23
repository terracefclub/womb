"""Exercise mTLS and durable heartbeat acceptance on real loopback sockets."""

from http.client import HTTPSConnection, HTTPException
import json
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

from monitor_heartbeat import evaluate_heartbeat
import monitor_heartbeat_transport as transport


def openssl(*args):
    subprocess.run(
        ["openssl", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        check=True, timeout=10,
    )


def issue(directory, name, ca, ca_key, usage, san=""):
    key = directory / (name + ".key")
    csr = directory / (name + ".csr")
    cert = directory / (name + ".pem")
    ext = directory / (name + ".ext")
    ext.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature\n"
        f"extendedKeyUsage={usage}\n"
        "subjectKeyIdentifier=hash\n"
        "authorityKeyIdentifier=keyid,issuer\n"
        + san
    )
    openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=" + name,
            "-keyout", key, "-out", csr)
    openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key,
            "-CAcreateserial", "-days", "2", "-extfile", ext, "-out", cert)
    return cert, key


class TransportTest(unittest.TestCase):
    def test_invalid_local_payload_cannot_open_network_connection(self):
        payload = dict(schema=1, monitor="fixture", pair_run="a" * 32,
                       sequence=1, observed_at=1, unexpected="private data")
        with patch.object(transport, "HTTPSConnection") as connect:
            with self.assertRaisesRegex(ValueError, "payload rejected"):
                transport.client_send("https://observer/v1/heartbeat", "", "", "", payload)
            connect.assert_not_called()

    def test_mutual_tls_and_durable_acceptance(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary).resolve()
            ca = directory / "ca.pem"
            ca_key = directory / "ca.key"
            openssl(
                "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
                "-subj", "/CN=fixture-ca", "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                "-addext", "subjectKeyIdentifier=hash", "-keyout", ca_key, "-out", ca,
            )
            cert, key = issue(directory, "observer", ca, ca_key, "serverAuth",
                              "subjectAltName=DNS:localhost\n")
            client, client_key = issue(directory, "checker", ca, ca_key, "clientAuth")
            state = directory / "heartbeat.json"
            now = int(time.time())
            scope = dict(monitor="fixture", pair_run="a" * 32, not_before=now - 5, expires_at=now + 100)
            payload = dict(schema=1, monitor="fixture", pair_run="a" * 32, sequence=1, observed_at=now)

            with transport.HeartbeatServer(("127.0.0.1", 0), state, scope, ca, cert, key) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    url = f"https://localhost:{server.server_port}/v1/heartbeat"
                    with self.assertRaises(ssl.SSLCertVerificationError):
                        transport.client_send(url.replace("localhost", "127.0.0.1"), ca, client, client_key, payload)
                    context = ssl.create_default_context(cafile=str(ca))
                    unauthenticated = HTTPSConnection("localhost", server.server_port, context=context, timeout=2)
                    try:
                        with self.assertRaises((OSError, HTTPException)):
                            unauthenticated.request("POST", transport.ENDPOINT, body=b"{}",
                                                    headers={"Content-Type": "application/json"})
                            unauthenticated.getresponse()
                    finally:
                        unauthenticated.close()
                    with self.assertRaises((OSError, HTTPException)):
                        transport.client_send(url, ca, cert, key, payload)
                    self.assertFalse(state.exists())
                    payload_file = directory / "payload.json"
                    payload_file.write_text(json.dumps(payload))
                    sent = subprocess.run(
                        [sys.executable, "-B", ROOT / "tools/monitor_heartbeat_transport.py", "send",
                         "--url", url, "--ca", ca, "--cert", client, "--key", client_key,
                         "--payload", payload_file],
                        capture_output=True, check=True, timeout=10,
                    )
                    self.assertEqual(json.loads(sent.stdout), {"accepted": True, "sequence": 1})
                    with self.assertRaisesRegex(ValueError, "observer rejected"):
                        transport.client_send(url, ca, client, client_key, payload)
                    with self.assertRaisesRegex(ValueError, "observer rejected"):
                        transport.client_send(url, ca, client, client_key, dict(payload, pair_run="b" * 32))
                finally:
                    server.shutdown()
                    thread.join(timeout=2)
                self.assertFalse(thread.is_alive())

            self.assert_receiver_expires(directory, ca, cert, key)

            self.assertEqual(evaluate_heartbeat(state, **scope, now=now + 1, max_age=5), {"status": "fresh"})
            self.assertEqual(evaluate_heartbeat(state, **scope, now=now + 5, max_age=5), {"status": "stale"})
            self.assertEqual(evaluate_heartbeat(state, **scope, now=now + 100, max_age=5), {"status": "expired"})

    def assert_receiver_expires(self, directory, ca, cert, key):
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        expires = int(time.time()) + 8
        with subprocess.Popen(
            [sys.executable, "-B", ROOT / "tools/monitor_heartbeat_transport.py", "receive",
             "--bind", "127.0.0.1", "--port", str(port), "--ca", ca, "--cert", cert,
             "--key", key, "--state", directory / "expiry.json", "--monitor", "fixture",
             "--pair-run", "a" * 32, "--not-before", str(expires - 10), "--expires-at", str(expires)],
        ) as receiver:
            try:
                # A loaded machine can take seconds to start the receiver; it must still listen before it expires.
                deadline = time.monotonic() + 6
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                            break
                    except ConnectionRefusedError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.025)
                self.assertEqual(receiver.wait(timeout=12), 0)
                self.assertGreaterEqual(time.time(), expires)
            finally:
                if receiver.poll() is None:
                    receiver.kill()
                    receiver.wait(timeout=2)
        with self.assertRaises(ConnectionRefusedError):
            socket.create_connection(("127.0.0.1", port), timeout=0.25)


if __name__ == "__main__":
    unittest.main()
