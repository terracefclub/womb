#!/usr/bin/env python3
"""Run a bounded, credential-free HTTPS check from an independent host."""

import argparse
from contextlib import closing
import http.client
import ipaddress
import json
from pathlib import Path
import re
import signal
import socket
import ssl
import subprocess
import sys
import time

MAX_CONFIG_BYTES = 16_384
MAX_CHECKS = 8
PROBE_SECONDS = 5
DAY_SECONDS = 86_400
ALLOWED_STATUSES = {200, 204, 401, 403, 404}
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def load_checks(config_path, scope):
    with config_path.open("rb") as config_file:
        contents = config_file.read(MAX_CONFIG_BYTES + 1)
    if len(contents) > MAX_CONFIG_BYTES:
        raise ValueError

    config = json.loads(contents, object_pairs_hook=unique_keys)
    if not isinstance(config, list) or not 1 <= len(config) <= MAX_CHECKS:
        raise ValueError

    required = {"id", "surface", "host", "path", "expect"}
    ids = set()
    for check in config:
        if not isinstance(check, dict) or not required <= check.keys():
            raise ValueError
        if check.keys() - required - {"address", "port"}:
            raise ValueError
        if not all(isinstance(check[key], str) for key in ("id", "surface", "host", "path")):
            raise ValueError
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", check["id"]) or check["id"] in ids:
            raise ValueError
        ids.add(check["id"])
        allowed_surfaces = {"private"} if scope == "private" else {"origin", "public"}
        if check["surface"] not in allowed_surfaces:
            raise ValueError
        host, path = check["host"], check["path"]
        if len(host) > 253 or not re.fullmatch(rf"{LABEL}(?:\.{LABEL})*", host):
            raise ValueError
        if not re.fullmatch(r"/[a-zA-Z0-9._~/\-]{0,255}", path) or "//" in path:
            raise ValueError
        if {".", ".."}.intersection(path.split("/")):
            raise ValueError
        if type(check["expect"]) is not int or check["expect"] not in ALLOWED_STATUSES:
            raise ValueError
        port = check.setdefault("port", 443)
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError
        if check["surface"] == "origin":
            address = check.get("address")
            if not isinstance(address, str) or "%" in address:
                raise ValueError
            check["address"] = str(ipaddress.ip_address(address))
        elif "address" in check:
            raise ValueError
    return config


def probe(check, ca_file, warn_days):
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        if ca_file:
            context.load_verify_locations(cafile=ca_file)
        else:
            context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    except OSError:
        return {"https": "not_checked", "tls": "trust_store_error", "status": None}

    host, port = check["host"], check["port"]
    result = {"https": "unreachable", "tls": "not_checked", "status": None}
    try:
        with socket.create_connection((check.get("address", host), port), PROBE_SECONDS) as tcp:
            try:
                tls = context.wrap_socket(tcp, server_hostname=host)
            except ssl.SSLCertVerificationError:
                return {"https": "not_checked", "tls": "verification_failed", "status": None}
            except ssl.SSLError:
                return {"https": "not_checked", "tls": "handshake_failed", "status": None}

            with tls, closing(http.client.HTTPConnection(host, port)) as connection:
                expiry = ssl.cert_time_to_seconds(tls.getpeercert()["notAfter"])
                result["tls"] = "expiring" if expiry - time.time() <= warn_days * DAY_SECONDS else "ok"
                result["https"] = "response_error"
                # Use the same verified socket and forbid HTTPConnection from reconnecting.
                connection.sock = tls
                connection.auto_open = False
                authority = host if port == 443 else f"{host}:{port}"
                connection.request("GET", check["path"], headers={"Host": authority, "Connection": "close"})
                with connection.getresponse() as response:
                    result["status"] = response.status
                    result["https"] = "ok" if response.status == check["expect"] else "unexpected_status"
    except TimeoutError:
        result["https"] = "timeout"
    except (OSError, http.client.HTTPException):
        pass
    return result


def run_check(check, ca_file, warn_days):
    # A subprocess deadline also bounds DNS and a server that trickles header bytes.
    try:
        child = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).resolve()), "--worker"],
            input=json.dumps([check, ca_file, warn_days]),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=PROBE_SECONDS,
            check=True,
        )
        result = json.loads(child.stdout)
    except subprocess.TimeoutExpired:
        result = {"https": "timeout", "tls": "not_checked", "status": None}
    except (OSError, subprocess.CalledProcessError, ValueError):
        result = {"https": "probe_error", "tls": "not_checked", "status": None}
    return {"id": check["id"], "surface": check["surface"], "expected_status": check["expect"], **result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("independent", "private"), required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--warn-days", type=int, choices=range(1, 91), default=14, metavar="DAYS")
    args = parser.parse_args()
    try:
        checks = load_checks(args.config, args.scope)
    except (OSError, ValueError, RecursionError):
        print("Invalid HTTPS probe configuration.", file=sys.stderr)
        return 2

    ca_file = str(args.ca_file) if args.ca_file else None
    results = [run_check(check, ca_file, args.warn_days) for check in checks]
    print(json.dumps(results))
    return int(any(result["https"] != "ok" or result["tls"] != "ok" for result in results))


def terminate(_signal, _frame):
    raise SystemExit(143)


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        print(json.dumps(probe(*json.load(sys.stdin))))
    else:
        signal.signal(signal.SIGTERM, terminate)
        raise SystemExit(main())
