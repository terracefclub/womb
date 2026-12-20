"""Reserve and prepare one durable heartbeat after a delivered probe cycle."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import ssl
import stat
import sys
import tempfile
from urllib.parse import urlsplit

from https_probe import unique_keys
from monitor_heartbeat import LABEL, RUN, _private_parent, _save, validate_heartbeat_payload
from monitor_incidents import MAX_STATE_BYTES, validate_state

TOOLS = Path(__file__).resolve().parent
POLICY = TOOLS / "monitor-heartbeat-openssl.cnf"
SENDER = TOOLS / "monitor_heartbeat_transport.py"
MAX_CONFIG = 4096
MAX_INT = 2**53 - 1
KEYS = {"schema", "url", "caFile", "certFile", "keyFile", "sequenceFile",
        "pairRun", "notBefore", "expiresAt"}


def require(condition):
    if not condition:
        raise ValueError("heartbeat publisher input rejected")


@contextmanager
def private_file(path, flags=os.O_RDONLY):
    path = _private_parent(path)
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600)
        yield fd
    finally:
        os.close(fd)


def private_json(path, limit):
    with private_file(path) as fd:
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
    require(0 < len(data) <= limit)
    return json.loads(data, object_pairs_hook=unique_keys)


def window(config, now):
    start, end = config["notBefore"], config["expiresAt"]
    require(type(start) is int and type(end) is int and 1 <= start <= now < end <= MAX_INT
            and end - start <= 7 * 86400)


def load_config(path, monitor, state_path, schedule_expiry, now):
    require(re.fullmatch(LABEL, monitor) and monitor.startswith("edge-"))
    config = private_json(path, MAX_CONFIG)
    require(type(config) is dict and config.keys() == KEYS
            and type(config["schema"]) is int and config["schema"] == 1
            and type(config["pairRun"]) is str and re.fullmatch(RUN, config["pairRun"]))
    window(config, now)
    require(schedule_expiry <= config["expiresAt"])
    url = config["url"]
    require(type(url) is str and len(url) <= 512 and url.isascii()
            and all(32 < ord(character) < 127 for character in url))
    endpoint = urlsplit(url)
    require(endpoint.scheme == "https" and endpoint.hostname and endpoint.username is None
            and endpoint.path == "/v1/heartbeat" and not endpoint.query and not endpoint.fragment
            and (endpoint.port is None or 1 <= endpoint.port <= 65535))
    files = ("caFile", "certFile", "keyFile", "sequenceFile")
    for name in files:
        require(type(config[name]) is str)
        config[name] = _private_parent(config[name])
    require(len({Path(path), state_path, *(config[name] for name in files)}) == len(files) + 2)
    verify_transport(config)
    return config


def verify_transport(config):
    require(ssl.OPENSSL_VERSION.startswith("OpenSSL ") and ssl.OPENSSL_VERSION_INFO[:2] >= (3, 5))
    require(POLICY.is_file() and not POLICY.is_symlink())
    for name in ("caFile", "certFile", "keyFile"):
        with private_file(config[name]) as fd:
            require(0 < os.fstat(fd).st_size <= 65536)


@contextmanager
def prepared_send(config, monitor, state_path, started_at, wall):
    verify_transport(config)
    path = config["sequenceFile"]
    lock = path.with_name(path.name + ".lock")
    with private_file(lock, os.O_RDWR | os.O_CREAT) as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        now = int(wall())
        window(config, now)
        state = private_json(state_path, MAX_STATE_BYTES)
        validate_state(state, "probe", monitor)
        require(started_at <= state["observed_at"] <= now and "probe-input" not in state["active"]
                and not state.get("pending_events"))

        # Reserve before transmission. A lost receipt or crash can skip a sequence,
        # but never causes the next process to retransmit an already accepted one.
        try:
            previous = private_json(path, MAX_CONFIG)
        except FileNotFoundError:
            previous = None
        sequence = 1
        if previous is not None:
            validate_heartbeat_payload(previous)
            require(previous["monitor"] == monitor and previous["pair_run"] == config["pairRun"]
                    and config["notBefore"] <= previous["observed_at"] <= now
                    and previous["sequence"] < MAX_INT)
            sequence = previous["sequence"] + 1
        payload = validate_heartbeat_payload({
            "schema": 1, "monitor": monitor, "pair_run": config["pairRun"],
            "sequence": sequence, "observed_at": now,
        })
        _save(path, payload)
        window(config, int(wall()))
        with tempfile.TemporaryDirectory(prefix=".heartbeat-send-", dir=path.parent) as directory:
            payload_path = Path(directory) / "payload.json"
            _save(payload_path, payload)
            yield [
                sys.executable, "-B", str(SENDER), "send", "--url", config["url"],
                "--ca", str(config["caFile"]), "--cert", str(config["certFile"]),
                "--key", str(config["keyFile"]), "--payload", str(payload_path),
            ], {"PATH": os.defpath, "OPENSSL_CONF": str(POLICY)}
