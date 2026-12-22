#!/usr/bin/env python3
"""One-shot authenticated delivery of queued monitoring transitions."""

import argparse
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import socket
import ssl
import stat
import subprocess
import sys

MAX_CONFIG = 16_384
MAX_SECRET = 4096
MAX_BODY = 4 * 1024 * 1024 + 65_536
MAX_RECEIPT = 16_384
REQUEST_SECONDS = 10
SOCKET_SECONDS = 3
MAX_BATCH_EVENTS = 128
LOCAL_CLI_SECONDS = 10
ENDPOINT_PATH = "/v1/terrace-monitor/events"
HEARTBEAT_PATH = "/v1/terrace-monitor/heartbeat"
DRAIN_CLI = Path(__file__).with_name("monitor_incidents.py")


class DeliveryError(ValueError):
    pass


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise DeliveryError("duplicate JSON key")
        result[key] = value
    return result


def _read_private(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                or not 1 <= info.st_size <= limit):
            raise DeliveryError("protected file rejected")
        data = stream.read(limit + 1)
        if len(data) != info.st_size:
            raise DeliveryError("protected file changed")
        return data


def _load_config(path):
    config = json.loads(_read_private(path, MAX_CONFIG), object_pairs_hook=_unique)
    if not isinstance(config, dict) or config.keys() != {"schema", "host", "address", "port", "caFile", "bearerFile"}:
        raise DeliveryError("transport config rejected")
    host, address, port = config["host"], config["address"], config["port"]
    if (type(config["schema"]) is not int or config["schema"] != 1
            or not isinstance(host, str) or len(host) > 253
            or any(not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                   for label in host.split("."))
            or not isinstance(address, str) or type(port) is not int or not 1 <= port <= 65535
            or not isinstance(config["caFile"], str) or not isinstance(config["bearerFile"], str)):
        raise DeliveryError("transport endpoint rejected")
    try:
        ipaddress.ip_address(address)
    except ValueError:
        raise DeliveryError("transport address must be a pinned IP") from None
    ca_path, bearer_path = Path(config["caFile"]), Path(config["bearerFile"])
    if (not ca_path.is_absolute() or ca_path != ca_path.resolve()
            or not bearer_path.is_absolute() or bearer_path != bearer_path.resolve()):
        raise DeliveryError("protected file path rejected")
    ca = _read_private(ca_path, 65_536)
    token = _read_private(bearer_path, MAX_SECRET).decode("ascii").strip()
    if not re.fullmatch(r"[A-Za-z0-9._~+/-]{16,4096}", token):
        raise DeliveryError("bearer credential rejected")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=ca.decode("ascii"))
    return host, address, port, context, token


def _cli(arguments):
    result = subprocess.run([sys.executable, str(DRAIN_CLI), *arguments],
                            env={"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/")},
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=LOCAL_CLI_SECONDS)
    if result.returncode != 0 or len(result.stdout) > MAX_BODY:
        raise DeliveryError("monitor queue operation failed")
    try:
        return json.loads(result.stdout, object_pairs_hook=_unique)
    except (ValueError, TypeError, RecursionError):
        raise DeliveryError("monitor queue output rejected") from None


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, address, port, context, timeout):
        super().__init__(host, port, timeout=timeout, context=context)
        self._address = address

    def connect(self):
        raw = socket.create_connection((self._address, self.port), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except BaseException:
            raw.close()
            raise


def _bounded_request(host, address, port, context, token, payload, path=ENDPOINT_PATH):
    """Run one HTTP exchange with an overall wall deadline and socket timeouts."""
    if len(payload) > MAX_BODY:
        raise DeliveryError("delivery batch exceeds limit")
    if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
        raise DeliveryError("HTTPS deadline unavailable")

    def expired(_signum, _frame):
        raise DeliveryError("receiver request timed out")

    connection = _PinnedHTTPSConnection(host, address, port, context, timeout=SOCKET_SECONDS)
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, REQUEST_SECONDS)
        connection.request("POST", path, body=payload,
                           headers={"Authorization": "Bearer " + token,
                                    "Content-Type": "application/json", "Accept": "application/json",
                                    "Content-Length": str(len(payload)), "Connection": "close"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise DeliveryError("receiver rejected delivery")
            length = response.getheader("Content-Length")
            if (length is None or len(length) > 5 or not length.isascii() or not length.isdecimal()
                    or int(length) > MAX_RECEIPT or response.getheader("Transfer-Encoding") is not None):
                raise DeliveryError("durable receipt framing rejected")
            body = response.read(int(length))
            if len(body) != int(length):
                raise DeliveryError("durable receipt truncated")
            try:
                return json.loads(body, object_pairs_hook=_unique)
            except (ValueError, TypeError, RecursionError):
                raise DeliveryError("durable receipt rejected") from None
    except (OSError, http.client.HTTPException) as error:
        raise DeliveryError("receiver request failed") from error
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        connection.close()


def heartbeat_once(monitor, config):
    """Tell an independent observer that this monitor completed a cycle."""
    host, address, port, context, token = _load_config(Path(config))
    payload = json.dumps({"schema": 1, "monitor": monitor}, separators=(",", ":")).encode()
    receipt = _bounded_request(host, address, port, context, token, payload, HEARTBEAT_PATH)
    if receipt != {"schema": 1, "accepted": True}:
        raise DeliveryError("observer did not accept the heartbeat")


def deliver_once(state, monitor, source, config):
    if (not isinstance(source, str) or source not in {"evaluate", "watch", "probe"}
            or not isinstance(monitor, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", monitor)):
        raise DeliveryError("monitor identity rejected")
    state = Path(state)
    config = _load_config(Path(config))
    drained = _cli(["drain", "--source", source, "--monitor", monitor, "--state", str(state)])
    if (not isinstance(drained, dict) or drained.get("mode") != "drain"
            or drained.get("monitor") != monitor or not isinstance(drained.get("events"), list)):
        raise DeliveryError("monitor queue response rejected")
    events = drained["events"]
    if not events:
        return {"status": "empty", "delivered": 0}
    events = events[:MAX_BATCH_EVENTS]
    ids = [event.get("event_id") for event in events if isinstance(event, dict)]
    if len(ids) != len(events) or any(not isinstance(item, str) for item in ids) or len(set(ids)) != len(ids):
        raise DeliveryError("monitor event batch rejected")
    payload = json.dumps({"schema": 1, "monitor": monitor, "source": source, "events": events},
                         separators=(",", ":")).encode()
    host, address, port, context, token = config
    receipt = _bounded_request(host, address, port, context, token, payload)
    if (not isinstance(receipt, dict) or receipt.keys() != {"schema", "durable", "acceptedEventIds"}
            or type(receipt["schema"]) is not int or receipt["schema"] != 1 or receipt["durable"] is not True
            or receipt["acceptedEventIds"] != ids):
        raise DeliveryError("receiver did not confirm exact durable acceptance")
    acknowledged = _cli(["drain", "--source", source, "--monitor", monitor, "--state", str(state),
                         *[item for event_id in ids for item in ("--ack-event", event_id)]])
    remaining = acknowledged.get("events") if isinstance(acknowledged, dict) else None
    if not isinstance(remaining, list) or any(event.get("event_id") in ids for event in remaining if isinstance(event, dict)):
        raise DeliveryError("local queue acknowledgement failed")
    return {"status": "delivered", "delivered": len(ids)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--monitor", required=True)
    parser.add_argument("--source", choices=("evaluate", "watch", "probe"), default="evaluate")
    parser.add_argument("--heartbeat", action="store_true", help="send a liveness heartbeat instead of queued events")
    parser.add_argument("--config", required=True, type=Path, help="private endpoint and bearer-file configuration")
    args = parser.parse_args(argv)
    try:
        if args.heartbeat:
            heartbeat_once(args.monitor, args.config)
            print('{"status": "heartbeat"}')
            return 0
        result = deliver_once(args.state, args.monitor, args.source, args.config)
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        raise SystemExit("Monitoring delivery failed. Check pending events before retrying.") from None
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
