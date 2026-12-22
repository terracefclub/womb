"""Synthetic monitoring receiver on loopback for platform/monitor-check.nix."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import ssl

import monitor_receive

BASE = Path("/var/lib/monitor-fixture")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        if self.path != "/v1/terrace-monitor/events" or not 0 < length <= monitor_receive.MAX_BODY:
            self.send_error(400)
            return
        receipt = monitor_receive.accept_once(
            self.rfile.read(length), self.headers.get("Authorization"),
            token=(BASE / "bearer").read_bytes().strip(), monitor="app", source="evaluate",
            database=BASE / "events.sqlite",
        )
        payload = json.dumps(receipt).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
tls.load_cert_chain(BASE / "server.pem", BASE / "server.key")
with HTTPServer(("127.0.0.1", 9444), Handler) as server:
    server.socket = tls.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
