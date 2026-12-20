#!/usr/bin/env python3
"""Transport synthetic checker heartbeats to an independent observer over mTLS."""

import argparse
from http.client import HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import re
import signal
import ssl
import sys
import time
from urllib.parse import urlsplit

from https_probe import unique_keys
from monitor_heartbeat import LABEL, RUN, accept_heartbeat, validate_heartbeat_payload

MAX_BODY = 4096
TIMEOUT = 5
ENDPOINT = "/v1/heartbeat"


def client_send(url, ca, cert, key, payload, timeout=TIMEOUT):
    validate_heartbeat_payload(payload)
    target = urlsplit(url)
    if (
        target.scheme != "https"
        or not target.hostname
        or target.username is not None
        or target.path != ENDPOINT
        or target.query
        or target.fragment
    ):
        raise ValueError("observer URL rejected")
    context = ssl.create_default_context(cafile=str(ca))
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.hostname_checks_common_name = False
    context.load_cert_chain(str(cert), str(key))
    body = json.dumps(payload, separators=(",", ":")).encode()
    if len(body) > MAX_BODY:
        raise ValueError("heartbeat body too large")
    connection = HTTPSConnection(target.hostname, target.port, context=context, timeout=timeout)
    try:
        connection.request("POST", ENDPOINT, body=body, headers={"Content-Type": "application/json"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError("observer rejected heartbeat")
            raw = response.read(MAX_BODY + 1)
    finally:
        connection.close()
    if len(raw) > MAX_BODY:
        raise ValueError("observer receipt too large")
    receipt = json.loads(raw, object_pairs_hook=unique_keys)
    if (
        type(receipt) is not dict
        or receipt.keys() != {"accepted", "sequence"}
        or receipt["accepted"] is not True
        or type(receipt["sequence"]) is not int
        or receipt["sequence"] != payload.get("sequence")
    ):
        raise ValueError("observer receipt invalid")
    return receipt


def make_handler(state, scope):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != ENDPOINT:
                self.send_error(404)
                return
            lengths = self.headers.get_all("Content-Length", [])
            if (
                len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,4}", lengths[0])
                or self.headers.get("Transfer-Encoding") is not None
                or self.headers.get_content_type() != "application/json"
            ):
                self.send_error(400)
                return
            size = int(lengths[0])
            if not 1 <= size <= MAX_BODY:
                self.send_error(413)
                return
            try:
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise ValueError("incomplete heartbeat")
                payload = json.loads(raw, object_pairs_hook=unique_keys)
                receipt = accept_heartbeat(state, payload, now=int(time.time()), **scope)
            except (OSError, ValueError, RecursionError):
                body = b'{"accepted":false}'
                self.send_response(400)
            else:
                body = json.dumps(receipt, separators=(",", ":")).encode()
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    return Handler


class HeartbeatServer(HTTPServer):
    def __init__(self, address, state, scope, ca, cert, key):
        self.context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=str(ca))
        self.context.minimum_version = ssl.TLSVersion.TLSv1_3
        self.context.load_cert_chain(str(cert), str(key))
        self.context.verify_mode = ssl.CERT_REQUIRED
        super().__init__(address, make_handler(state, scope))

    def get_request(self):
        connection, address = super().get_request()
        try:
            connection.settimeout(TIMEOUT)
            return self.context.wrap_socket(connection, server_side=True), address
        except (OSError, ReceiveWindowEnded):
            connection.close()
            raise

    def handle_error(self, request, client_address):
        pass


class ReceiveWindowEnded(BaseException):
    pass


def end_receive_window(_signal, _frame):
    raise ReceiveWindowEnded


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    sender = modes.add_parser("send")
    receiver = modes.add_parser("receive")
    for mode in (sender, receiver):
        for name in ("ca", "cert", "key"):
            mode.add_argument("--" + name, required=True)
    sender.add_argument("--url", required=True)
    sender.add_argument("--payload", required=True, type=Path)
    for name in ("bind", "state", "monitor", "pair-run"):
        receiver.add_argument("--" + name, required=True)
    for name in ("port", "not-before", "expires-at"):
        receiver.add_argument("--" + name, required=True, type=int)
    args = parser.parse_args()

    try:
        if args.mode == "receive":
            if (
                not re.fullmatch(LABEL, args.monitor)
                or not re.fullmatch(RUN, args.pair_run)
                or not 1 <= args.port <= 65535
                or not 1 <= args.not_before < args.expires_at <= 2**53 - 1
            ):
                raise ValueError("receiver configuration rejected")
            scope = {
                "monitor": args.monitor,
                "pair_run": args.pair_run,
                "not_before": args.not_before,
                "expires_at": args.expires_at,
            }
            remaining = args.expires_at - time.time()
            if remaining <= 0:
                return 0
            with HeartbeatServer((args.bind, args.port), Path(args.state), scope,
                                 args.ca, args.cert, args.key) as server:
                previous = signal.signal(signal.SIGALRM, end_receive_window)
                try:
                    remaining = args.expires_at - time.time()
                    if remaining > 0:
                        signal.setitimer(signal.ITIMER_REAL, remaining)
                        server.serve_forever()
                except ReceiveWindowEnded:
                    pass
                finally:
                    signal.setitimer(signal.ITIMER_REAL, 0)
                    signal.signal(signal.SIGALRM, previous)
        else:
            with args.payload.open("rb") as stream:
                raw = stream.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise ValueError("heartbeat payload too large")
            payload = json.loads(raw, object_pairs_hook=unique_keys)
            print(json.dumps(client_send(args.url, args.ca, args.cert, args.key, payload)))
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, HTTPException, RecursionError):
        print("Heartbeat transport failed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
