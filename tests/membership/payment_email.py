"""Send the unfinished payment email to a local mail server, with the script's own locked packages.

Not named test_*: it needs another lock than the other tests here. Run it directly; docs/membership-roster.md has the
command. The script's real mail relay is never contacted.
"""
import base64
import email
import email.policy
import importlib.util
import json
import os
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from stand_ins import serve

SCRIPT = (Path(__file__).resolve().parents[2]
          / "windmill/f/Membership/documenso_document_completed.flow/email_quickbooks_payment_link.inline_script.py")
MEMBER = {"name": "Example Member", "email": "member@example.invalid", "membership": "standard", "installments": 2}
connect = socket.create_connection


class MailServer:
    """One SMTP session with STARTTLS and a login, kept in `seen`."""

    def __init__(self, case):
        self.seen, folder = {}, tempfile.TemporaryDirectory()
        case.addCleanup(folder.cleanup)
        self.pem = Path(folder.name) / "mail.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=mail.invalid",
                        "-keyout", self.pem, "-out", self.pem.with_suffix(".crt")], check=True, capture_output=True)
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.thread = threading.Thread(target=self.session, daemon=True)
        self.thread.start()
        case.addCleanup(self.socket.close)

    def session(self):
        connection, _ = self.socket.accept()
        connection.settimeout(20)
        connection.sendall(b"220 mail.invalid\r\n")
        lines = connection.makefile("rb")
        while line := lines.readline():
            verb = line.split()[0].upper().decode()
            if verb == "EHLO":
                secure = isinstance(connection, ssl.SSLSocket)
                connection.sendall(b"250-mail.invalid\r\n250 " + (b"AUTH PLAIN" if secure else b"STARTTLS") + b"\r\n")
            elif verb == "STARTTLS":
                connection.sendall(b"220 ready\r\n")
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(self.pem.with_suffix(".crt"), self.pem)
                connection = context.wrap_socket(connection, server_side=True)
                lines = connection.makefile("rb")
            elif verb == "AUTH":
                self.seen["login"] = base64.b64decode(line.split()[2]).decode().split("\0")[1:]
                connection.sendall(b"235 accepted\r\n")
            elif verb == "DATA":
                connection.sendall(b"354 go on\r\n")
                data = b"".join(iter(lines.readline, b".\r\n"))
                self.seen["message"] = email.message_from_bytes(data, policy=email.policy.default)
                connection.sendall(b"250 accepted\r\n")
            else:
                if verb == "RCPT":
                    self.seen.setdefault("to", []).append(line.decode().strip().lower())
                connection.sendall(b"221 bye\r\n" if verb == "QUIT" else b"250 fine\r\n")
                if verb == "QUIT":
                    break
        connection.close()


class PaymentEmailTests(unittest.TestCase):
    def test_script_reads_its_secret_and_sends_one_message_over_tls(self):
        mail, asked = MailServer(self), []

        def windmill(method, path, headers, body):
            asked.append(path)
            if headers["Authorization"] != "Bearer synthetic-job-token":
                return 401, "unauthenticated"
            return 200, json.dumps({"user": "synthetic-user", "password": "synthetic-password"})

        def route(address, *args, **kwargs):
            if address[0] == "127.0.0.1":
                return connect(address, *args, **kwargs)
            self.assertEqual(address, ("smtp-relay.gmail.com", 587))
            return connect(mail.socket.getsockname(), *args, **kwargs)

        port = serve(self, windmill)
        with patch.dict(os.environ, {"BASE_INTERNAL_URL": f"http://127.0.0.1:{port}", "WM_TOKEN": "synthetic-job-token",
                                     "WM_WORKSPACE": "terrace"}), patch("socket.create_connection", route):
            spec = importlib.util.spec_from_file_location("payment_email_script", SCRIPT)
            script = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(script)
            script.main(MEMBER)
        mail.thread.join(20)
        self.assertTrue(any(path.split("?")[0].endswith("/variables/get_value/u/tristanschrader/smtp") for path in asked), asked)
        self.assertEqual(mail.seen["login"], ["synthetic-user", "synthetic-password"])
        self.assertEqual(mail.seen["to"], [f"rcpt to:<{MEMBER['email']}>"])
        message = mail.seen["message"]
        self.assertEqual((message["Subject"], message["To"]), ("Welcome to Terrace", MEMBER["email"]))
        self.assertEqual([part.get_content_type() for part in message.iter_parts()], ["text/plain", "text/html"])
        self.assertIn("Hi Example Member", message.get_body(("plain",)).get_content())
        self.assertIn("line-height: 1.6;", message.get_body(("html",)).get_content())


if __name__ == "__main__":
    unittest.main()
