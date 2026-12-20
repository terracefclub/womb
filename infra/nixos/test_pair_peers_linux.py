#!/usr/bin/env python3
"""Exercise real paired peer enrollment and reconnect in a bounded Linux unit."""

import argparse
import contextlib
import errno
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import socket
import socketserver
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time


HOST = "relay.terrace.invalid"
SERVER_PORT = 18490
CONTROL_FILES = ("noise_private.key", "derp_server_private.key")
PHASE_SECONDS = 145
UNIT_SECONDS = 420
STAGE = "arguments"
FIXED_ENV = {"LANG": "C.UTF-8", "GOMAXPROCS": "2", "GOMEMLIMIT": "96MiB"}
ROOT = Path(__file__).resolve().parents[2]
HOSTS = f"127.0.0.1 localhost {HOST}\n::1 localhost\n"
RESOLV = "nameserver 127.0.0.1\noptions timeout:1 attempts:1\n"
NSS = "passwd: files\ngroup: files\nhosts: files\nnetworks: files\nservices: files\nprotocols: files\n"


def check(condition):
    if not condition:
        raise RuntimeError()


def private_text(path, value):
    with path.open("x", encoding="utf-8") as stream:
        stream.write(value)
    check(stat.S_IMODE(path.stat().st_mode) == 0o600)


def tool(value):
    path = Path(value)
    check(path.is_absolute() and path.is_file() and os.access(path, os.X_OK))
    return str(path)


def available(name):
    return tool(shutil.which(name) or "")


def client_tools(cli, daemon):
    tailscale, tailscaled = Path(tool(cli)), Path(tool(daemon))
    check(tailscale.name == "tailscale" and tailscaled.name == "tailscaled" and tailscale.samefile(tailscaled))
    # The Tailscale package dispatches on argv[0] through its CLI symlink.
    return str(tailscale), str(tailscaled)


def call(argv, env, *, seconds=10, capture=False):
    result = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            stdout=subprocess.PIPE if capture else subprocess.DEVNULL, timeout=seconds)
    check(result.returncode == 0)
    check(not capture or len(result.stdout) <= 65536)
    return result.stdout


def stop(process):
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(5)
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


@contextlib.contextmanager
def process(argv, env):
    child = subprocess.Popen(argv, env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield child
    finally:
        stop(child)


def wait_for(predicate, child, deadline):
    while time.monotonic() < deadline:
        check(child.poll() is None)
        result = predicate()
        if result:
            return result
        time.sleep(0.2)
    raise TimeoutError()


def await_rebind(ports):
    # The real Python listeners do not set SO_REUSEADDR. Allow the original
    # phase's loopback connections to leave TIME_WAIT before reuse.
    until = time.monotonic() + 65
    while time.monotonic() < until:
        try:
            with contextlib.ExitStack() as stack:
                for port in ports:
                    sock = stack.enter_context(socket.socket())
                    sock.bind(("127.0.0.1", port))
        except OSError as exc:
            if exc.errno != errno.EADDRINUSE:
                raise
            time.sleep(0.25)
        else:
            return
    raise TimeoutError()


class UnixRelay(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def handle_error(self, _request, _address):
        pass


class RelayForward(socketserver.BaseRequestHandler):
    def handle(self):
        with socket.create_connection(("127.0.0.1", SERVER_PORT), timeout=3) as upstream:
            upstream.settimeout(None)

            def pump(source, dest):
                with contextlib.suppress(OSError):
                    while block := source.recv(65536):
                        dest.sendall(block)
                with contextlib.suppress(OSError):
                    dest.shutdown(socket.SHUT_WR)

            sender = threading.Thread(target=pump, args=(self.request, upstream), daemon=True)
            sender.start()
            pump(upstream, self.request)


@contextlib.contextmanager
def relay_forward(path):
    with UnixRelay(str(path), RelayForward) as relay:
        thread = threading.Thread(target=relay.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        try:
            yield
        finally:
            relay.shutdown()
            thread.join(2)


def base_config(directory, cert, key, policy):
    return {
        "server_url": f"https://{HOST}",
        "listen_addr": f"127.0.0.1:{SERVER_PORT}",
        "metrics_listen_addr": "127.0.0.1:18491",
        "grpc_listen_addr": "127.0.0.1:18492",
        "grpc_allow_insecure": False,
        "unix_socket": str(directory / "hs.sock"),
        "unix_socket_permission": "0600",
        "noise": {"private_key_path": str(directory / CONTROL_FILES[0])},
        "prefixes": {"v4": "100.64.0.0/10", "v6": "fd7a:115c:a1e0::/48", "allocation": "sequential"},
        "derp": {
            "server": {"enabled": True, "region_id": 901, "region_code": "terrace", "region_name": "Terrace relay",
                       "stun_listen_addr": "127.0.0.1:3478", "private_key_path": str(directory / CONTROL_FILES[1]),
                       "automatically_add_embedded_derp_region": True, "ipv4": "127.0.0.1"},
            "urls": [], "paths": [], "auto_update_enabled": False,
        },
        "tls_cert_path": str(cert), "tls_key_path": str(key),
        "database": {"type": "sqlite", "sqlite": {"path": str(directory / "db.sqlite"), "write_ahead_log": True}},
        "policy": {"mode": "file", "path": str(policy)},
        "dns": {"magic_dns": False, "override_local_dns": False},
        "disable_check_updates": True,
        "log": {"level": "error", "format": "json"},
    }


def headscale_json(prefix, env, *argv):
    raw = call([*prefix, *argv, "-o", "json"], env, capture=True, seconds=6)
    return json.loads(raw)


def nodes_online(prefix, env, module, local):
    rows = headscale_json(prefix, env, "nodes", "list")
    if not isinstance(rows, list) or len(rows) != len(module.NAMES) or any(row.get("online") is not True for row in rows):
        return None
    return module.qualify_nodes(rows, local)


def phase(args, module, root, directory, state, policy, cert, key, name):
    global STAGE
    suite = root / ("o" if name == "original" else "r")
    suite.mkdir(mode=0o700)
    (suite / "empty-certs").mkdir(mode=0o700)
    shutil.copyfile(cert, suite / "relay-ca.pem")
    env = FIXED_ENV | {"PATH": str(Path(args.tailscale).parent), "HOME": str(suite)}
    config = directory / "headscale.yaml"
    private_text(config, json.dumps(base_config(directory, cert, key, policy)))
    prefix = [args.headscale, "--config", str(config)]
    STAGE = name + "-headscale-config"
    call([*prefix, "configtest"], env)
    STAGE = name + "-headscale-start"
    with process([*prefix, "serve"], env) as server:
        wait_for(lambda: (directory / "hs.sock").is_socket()
                 and all((directory / filename).is_file() for filename in CONTROL_FILES), server,
                 time.monotonic() + 18)
        previous = key_witness(directory)
        ids = set()
        if name == "original":
            STAGE = "original-credentials"
            call([*prefix, "users", "create", "rehearsal-synthetic"], env)
            for role, tag in module.NAMES.items():
                entry = headscale_json(prefix, env, "preauthkeys", "create", "--tags", f"tag:{tag}", "--expiration", "5m")
                identity = module.headscale_id(entry["id"])
                check(identity not in ids and re.fullmatch(r"[A-Za-z0-9_-]{20,256}", entry["key"]))
                ids.add(identity)
                private_text(suite / (role + ".auth"), entry["key"] + "\n")
        else:
            STAGE = "replacement-credentials"
            keys = headscale_json(prefix, env, "preauthkeys", "list")
            check(all_used(keys, module))
            check(not any(suite.glob("*.auth")))
        STAGE = name + "-child"
        deadline = time.monotonic() + PHASE_SECONDS
        argv = [sys.executable, "-B", str(Path(module.__file__).resolve()), name, str(suite), str(state),
                args.tailscale, args.tailscaled, str(deadline), str(args.host_netns)]
        with relay_forward(suite / "relay.sock"), process(argv, env) as child:
            artifact = suite / "observation.json"
            while not artifact.is_file():
                if (suite / "failed.json").is_file():
                    frames = json.loads((suite / "failed.json").read_text())
                    lines = [frame[1] for frame in frames if isinstance(frame, list) and len(frame) == 2
                             and frame[0] == "rehearsal_pair_peers.py" and type(frame[1]) is int
                             and 1 <= frame[1] < 1000][:8]
                    print(json.dumps({"childLines": lines, "phase": name}), flush=True)
                    raise RuntimeError()
                check(time.monotonic() < deadline - 30 and child.poll() is None)
                time.sleep(0.2)
            STAGE = name + "-observation"
            observation = json.loads(artifact.read_text())
            check(observation["checks"] == dict.fromkeys(module.pair.ACCESS_CHECKS[4:], True))
            nodes = wait_for(lambda: nodes_online(prefix, env, module, observation["local"]), child,
                             min(deadline - 4, time.monotonic() + 25))
            if name == "original":
                STAGE = "original-credentials-expire"
                for identity in ids:
                    call([*prefix, "preauthkeys", "expire", "--id", str(identity)], env, seconds=6)
                keys = headscale_json(prefix, env, "preauthkeys", "list")
                check(all_used(keys, module) and {module.headscale_id(entry["id"]) for entry in keys} == ids)
                for auth in suite.glob("*.auth"):
                    auth.unlink()
            STAGE = name + "-child-stop"
            check(child.wait(max(1, deadline + 6 - time.monotonic())) == 0)
        check(key_witness(directory) == previous)
        return nodes, previous


def all_used(rows, module):
    return isinstance(rows, list) and len(rows) == len(module.NAMES) and all(
        item.get("used") is True and not item.get("reusable") and not item.get("ephemeral") for item in rows)


def key_witness(directory):
    hashes = tuple(hashlib.sha256((directory / filename).read_bytes()).digest() for filename in CONTROL_FILES)
    check(hashes[0] != hashes[1])
    return hashes


def restore(original, replacement):
    with contextlib.closing(sqlite3.connect((original / "db.sqlite").as_uri() + "?mode=ro", uri=True)) as source:
        with contextlib.closing(sqlite3.connect(replacement / "db.sqlite")) as target:
            source.backup(target, pages=32)
            check(target.execute("PRAGMA integrity_check").fetchone() == ("ok",))
    for filename in CONTROL_FILES:
        shutil.copyfile(original / filename, replacement / filename)


def relay_certificate(args, root):
    cert, key = root / "tls.pem", root / "tls.key"
    env = FIXED_ENV | {"PATH": str(Path(args.openssl).parent), "HOME": str(root)}
    call([args.openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
          "-days", "1", "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=DNS:{HOST}",
          "-addext", "basicConstraints=critical,CA:TRUE", "-keyout", str(key), "-out", str(cert)], env)
    check(stat.S_IMODE(key.stat().st_mode) == 0o600)
    return cert, key


def unit_missing(systemctl, unit):
    expected = {"LoadState=not-found", "ActiveState=inactive", "MainPID=0", "ControlGroup="}
    result = subprocess.run([systemctl, "show", unit, "--all", "-p", "LoadState,ActiveState,MainPID,ControlGroup"],
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=5)
    return (result.returncode in (0, 1) and set(result.stdout.decode("ascii").splitlines()) == expected
            and not (Path("/sys/fs/cgroup/system.slice") / unit).exists())


def stop_unit(sudo, systemctl, unit):
    if unit_missing(systemctl, unit):
        return
    subprocess.run([sudo, "-n", systemctl, "stop", unit], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12)
    until = time.monotonic() + 6
    while not unit_missing(systemctl, unit):
        check(time.monotonic() < until)
        time.sleep(0.2)


def launch(args):
    global STAGE
    STAGE = "launcher"
    check(sys.platform == "linux" and os.getuid() != 0)
    sudo, systemd_run, systemctl = (available(name) for name in ("sudo", "systemd-run", "systemctl"))
    host_netns = Path("/proc/self/ns/net").stat().st_ino
    unit = "terrace-pair-peer-smoke-" + secrets.token_hex(8) + ".service"
    check(unit_missing(systemctl, unit))
    with tempfile.TemporaryDirectory(prefix="womb-peer-mounts-", dir="/tmp") as temporary:
        directory = Path(temporary)
        mounts = []
        for name, contents in (("hosts", HOSTS), ("resolv.conf", RESOLV), ("nsswitch.conf", NSS)):
            path = directory / name
            private_text(path, contents)
            mounts.append(f"{path}:/etc/{name}")
        properties = [
            "PrivateNetwork=yes", "PrivateTmp=yes", "InaccessiblePaths=-/run/nscd",
            "AmbientCapabilities=CAP_NET_BIND_SERVICE", "CapabilityBoundingSet=CAP_NET_BIND_SERVICE",
            "NoNewPrivileges=yes", "UMask=0077", "LimitCORE=0", f"RuntimeMaxSec={UNIT_SECONDS}",
            "TimeoutStopSec=8", "KillMode=control-group", "MemoryMax=768M", "TasksMax=128",
            "BindReadOnlyPaths=" + " ".join(mounts),
        ]
        command = [sudo, "-n", systemd_run, "--wait", "--pipe", "--collect", "--quiet", "--service-type=exec",
                   f"--unit={unit}", f"--uid={os.getuid()}", *(f"--property={entry}" for entry in properties),
                   "--", sys.executable, "-B", str(Path(__file__).resolve()), "--source", str(args.source.resolve()),
                   "--headscale", args.headscale, "--tailscale", args.tailscale, "--tailscaled", args.tailscaled,
                   "--openssl", args.openssl, "--host-netns", str(host_netns)]
        print(json.dumps({"unit": unit}), flush=True)
        try:
            return subprocess.run(command, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  timeout=UNIT_SECONDS + 25).returncode
        finally:
            try:
                stop_unit(sudo, systemctl, unit)
            except Exception:
                STAGE = "launcher-cleanup"
                raise


def run(args):
    global STAGE
    STAGE = "namespace"
    check(sys.platform == "linux" and os.getuid() != 0 and args.host_netns > 0
          and Path("/proc/self/ns/net").stat().st_ino != args.host_netns
          and {name for _, name in socket.if_nameindex()} == {"lo"})
    check({ipaddress.ip_address(entry[4][0]) for entry in socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM)}
          == {ipaddress.ip_address("127.0.0.1")})
    STAGE = "pinned-tools"
    for name in ("headscale", "openssl"):
        setattr(args, name, tool(getattr(args, name)))
    args.tailscale, args.tailscaled = client_tools(args.tailscale, args.tailscaled)
    env = FIXED_ENV | {"PATH": str(Path(args.headscale).parent)}
    version = call([args.headscale, "version"], env, capture=True)
    check(re.search(rb"\b0\.29\.8\b", version))
    STAGE = "source"
    sys.path.insert(0, str(args.source.resolve(strict=True) / "infra/cloud"))
    import rehearsal_pair_peers as module
    check(module.HOSTNAME == HOST and module.PORT == 18444)
    with tempfile.TemporaryDirectory(prefix="womb-peer-", dir="/tmp") as temporary:
        root = Path(temporary)
        state, original, replacement = (root / name for name in ("state", "old", "new"))
        for path in (state, original, replacement):
            path.mkdir(mode=0o700)
        STAGE = "tls"
        cert, key = relay_certificate(args, root)
        policy = root / "acl.json"
        private_text(policy, json.dumps({
            "tagOwners": {"tag:" + name: ["rehearsal-synthetic@"] for name in module.NAMES.values()},
            "acls": [{"action": "accept", "src": ["tag:rehearsal-application"],
                      "dst": ["tag:rehearsal-private:18444"]}],
        }))
        first = phase(args, module, root, original, state, policy, cert, key, "original")
        STAGE = "relay-restore"
        restore(original, replacement)
        STAGE = "replacement-loopback-ready"
        await_rebind((443, module.BACKEND))
        second = phase(args, module, root, replacement, state, policy, cert, key, "replacement")
        STAGE = "identity-reconciliation"
        check(first == second)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--host-netns", type=int, help=argparse.SUPPRESS)
    for name in ("headscale", "tailscale", "tailscaled", "openssl"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.host_netns is None:
            return launch(args)
        run(args)
    except (Exception, KeyboardInterrupt):
        print(json.dumps({"passed": False, "phase": STAGE}), flush=True)
        return 1
    print(json.dumps({"passed": True, "enrolled": 3, "reconnected": 3, "accessChecksPerPhase": 5}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
