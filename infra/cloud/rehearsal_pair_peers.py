#!/usr/bin/env python3
"""Exercise synthetic Headscale peers in a short-lived private network namespace."""

import argparse
from contextlib import ExitStack
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import shlex
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import time

import rehearsal_lease as lease
import rehearsal_lease_driver as driver
from rehearsal_pair_install import lease_host_steps, rescue
import rehearsal_production_pair as pair


NAMES = {"application": "rehearsal-application", "private": "rehearsal-private", "denied": "rehearsal-denied"}
HOSTNAME = "relay.terrace.invalid"
NETWORK4 = ipaddress.IPv4Network("100.64.0.0/10")
NETWORK6 = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
PORT = 18444
BACKEND = 18445
SOCKS = dict(zip(NAMES, (18446, 18447, 18448), strict=True))
SENSOR = "/api/states/sensor.synthetic_kitchen_temperature"
SENSOR_BODY = b'{"entity_id":"sensor.synthetic_kitchen_temperature","state":"19.5"}\n'
KEY_PATTERN = re.compile(r"(?:nodekey|mkey):[0-9a-f]{64}")
SEED = "production-pair-peer-seed.json"
REPLACEMENT = "production-pair-peer-replacement.json"
MAX_UNIT_RUNTIME = 180
STOP_RESERVE = 25


def require(condition, message):
    pair.require(condition, message)


def validate_ip(value):
    ip = ipaddress.ip_address(value)
    require(ip in NETWORK4 or ip in NETWORK6, "peer IP is outside the synthetic tailnet")
    return str(ip)


def qualify_local(status):
    require(type(status) is dict and status.get("BackendState") == "Running"
            and type(status.get("Self")) is dict, "peer daemon is not running")
    self = status["Self"]
    ips = status.get("TailscaleIPs")
    require(type(self.get("ID")) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self["ID"])
            and type(self.get("PublicKey")) is str and re.fullmatch(r"nodekey:[0-9a-f]{64}", self["PublicKey"])
            and type(ips) is list and 1 <= len(ips) <= 2, "peer daemon identity rejected")
    addresses = sorted(validate_ip(value) for value in ips)
    require(len({ipaddress.ip_address(ip).version for ip in addresses}) == len(addresses)
            and any(ipaddress.ip_address(ip).version == 4 for ip in addresses), "peer IP families rejected")
    return {"id": self["ID"], "key": self["PublicKey"], "ips": addresses}


def headscale_id(value):
    # Protobuf JSON can represent a uint64 ID as a decimal string.
    if type(value) is str and re.fullmatch(r"[1-9][0-9]{0,19}", value):
        value = int(value)
    require(type(value) is int and 0 < value < 2**64, "Headscale ID rejected")
    return value


def qualify_nodes(rows, local):
    require(type(rows) is list and len(rows) == len(NAMES) and set(local) == set(NAMES), "peer node count rejected")
    result = {}
    for row in rows:
        name = row["given_name"]
        role = next((role for role, value in NAMES.items() if name == value), None)
        require(role in NAMES and role not in result and row.get("tags") == ["tag:" + name]
                and row.get("online") is True, "Headscale peer is missing, extra or offline")
        machine, node = row["machine_key"], row["node_key"]
        require(all(type(key) is str and KEY_PATTERN.fullmatch(key) for key in (machine, node))
                and machine.startswith("mkey:") and node == local[role]["key"]
                and sorted(validate_ip(value) for value in row["ip_addresses"]) == local[role]["ips"],
                "Headscale and local daemon identities differ")
        result[role] = {"id": headscale_id(row["id"]), "machine": machine, "node": node,
                        "local": local[role]}
    for key in ("id", "machine", "node"):
        require(len({entry[key] for entry in result.values()}) == len(NAMES), "peer identities are reused")
    return result


def control_hash(output):
    lines = output.decode("ascii").splitlines()
    require(len(lines) == 2 and all(
        re.fullmatch(r"[0-9a-f]{64}  " + re.escape(name), line)
        for line, name in zip(lines, ("noise_private.key", "derp_server_private.key"), strict=True)
    ), "Headscale control identity output rejected")
    require(lines[0][:64] != lines[1][:64], "Headscale control identity keys coincide")
    return pair.digest(lines)


class TLSProxy(socketserver.ThreadingTCPServer):
    daemon_threads = True


class Sensor(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, _format, *_args):
        pass

    def do_GET(self):
        self.reply(200 if self.path == SENSOR else 403)

    def do_POST(self):
        self.reply(403)

    def reply(self, code):
        body = SENSOR_BODY if code == 200 else b""
        self.send_response(code)
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def wait_for_socket(path, poll, *, deadline, cancelled):
    while not cancelled() and time.monotonic() < deadline and poll() is None:
        try:
            if stat.S_ISSOCK(path.lstat().st_mode):
                return
        except FileNotFoundError:
            pass
        time.sleep(0.1)
    require(False, "peer transport socket was not ready")


def proxy_class(path):
    class Proxy(socketserver.BaseRequestHandler):
        def handle(self):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as remote:
                remote.settimeout(10)
                remote.connect(str(path))
                while True:
                    ready, _, _ = select.select([self.request, remote], [], [], MAX_UNIT_RUNTIME)
                    if not ready:
                        return
                    for source in ready:
                        data = source.recv(65536)
                        if not data:
                            return
                        destination = remote if source is self.request else self.request
                        destination.sendall(data)
    return Proxy


def serve(stack, server):
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    stack.callback(server.server_close)
    stack.callback(server.shutdown)


def read_exact(stream, size):
    data = bytearray()
    while len(data) < size:
        block = stream.recv(size - len(data))
        require(block, "peer proxy returned a short response")
        data.extend(block)
    return bytes(data)


def socks_connect(role, address, *, denied=False):
    stream = socket.create_connection(("127.0.0.1", SOCKS[role]), timeout=5)
    try:
        with ExitStack() as cleanup:
            cleanup.callback(stream.close)
            stream.sendall(b"\x05\x01\x00")
            require(read_exact(stream, 2) == b"\x05\x00", "peer SOCKS negotiation rejected")
            stream.sendall(b"\x05\x01\x00\x01" + ipaddress.IPv4Address(address).packed + PORT.to_bytes(2, "big"))
            try:
                reply = read_exact(stream, 4)
            except TimeoutError:
                if denied:
                    return None
                raise
            require(reply[0] == 5 and reply[2] == 0, "peer SOCKS reply rejected")
            if denied:
                require(reply[1] in (1, 2, 3, 4, 5, 6), "unauthorized peer reached the private service")
                return None
            require(reply[1] == 0, "authorized peer connection was denied")
            length = {1: 4, 4: 16}.get(reply[3])
            require(length is not None, "unexpected peer SOCKS address type")
            read_exact(stream, length + 2)
            cleanup.pop_all()
        return stream
    except BaseException:
        stream.close()
        raise


def request_peer(address, method, path):
    client = http.client.HTTPConnection(address, PORT, timeout=5)
    try:
        client.sock = socks_connect("application", address)
        client.request(method, path)
        response = client.getresponse()
        return response.status, response.getheader("Cache-Control"), response.read(len(SENSOR_BODY) + 1)
    finally:
        client.close()


def access_checks(address, deadline=None):
    wanted = (200, "private, no-store", SENSOR_BODY)
    while True:
        try:
            require(request_peer(address, "GET", SENSOR) == wanted, "allowed private sensor read failed")
            break
        except (OSError, pair.Refused):
            if deadline is None or time.monotonic() + 6 >= deadline:
                raise
            time.sleep(0.2)
    require(request_peer(address, "GET", "/api/config") == (403, "private, no-store", b""), "peer path was not denied")
    require(request_peer(address, "POST", SENSOR) == (403, "private, no-store", b""), "peer mutation was not denied")
    require(socks_connect("denied", address, denied=True) is None, "unauthorized peer reached the service")
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=3):
            require(False, "direct underlay exposed the tailnet service")
    except (ConnectionRefusedError, TimeoutError):
        pass
    require(request_peer(address, "GET", SENSOR) == wanted, "allowed private sensor stopped responding")
    return {"peerReadAllowed": True, "peerOtherPathDenied": True, "peerMutationDenied": True,
            "unknownPeerDenied": True, "directPrivateAccessDenied": True}


class PeerDaemon:
    def __init__(self, role, args, environment, stack):
        self.role = role
        self.socket = args.suite / (role + ".sock")
        self.args = args
        self.env = environment
        state = args.state / (role + ".state")
        if args.phase == "replacement":
            lease.read_private(state, 1024 * 1024)
        else:
            require(not os.path.lexists(state), "synthetic peer state already exists")
        argv = [args.tailscaled, "--tun=userspace-networking", "--port=0", "--no-logs-no-support",
                "--state=" + str(state), "--socket=" + str(self.socket),
                "--socks5-server=127.0.0.1:" + str(SOCKS[role])]
        self.process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                        stderr=subprocess.DEVNULL, env=environment)
        stack.callback(self.stop)
        wait_for_socket(self.socket, self.process.poll, deadline=min(args.deadline, time.monotonic() + 15),
                        cancelled=lambda: False)

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=3)

    def cli(self, *argv, seconds=15):
        remaining = min(seconds, self.args.deadline - time.monotonic())
        require(remaining > 0 and self.process.poll() is None, "peer daemon deadline reached")
        result = subprocess.run([self.args.tailscale, "--socket=" + str(self.socket), *argv], env=self.env,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=remaining, check=False)
        require(len(result.stdout) <= 65536, "peer daemon response exceeded its limit")
        return result

    def enroll(self):
        auth = self.args.suite / (self.role + ".auth")
        lease.read_private(auth, 256)
        result = self.cli("up", "--login-server=https://" + HOSTNAME, "--auth-key=file:" + str(auth),
                          "--accept-dns=false", "--accept-routes=false", "--ssh=false",
                          "--hostname=" + NAMES[self.role], seconds=40)
        require(result.returncode == 0, "synthetic peer enrollment failed")

    def identity(self):
        until = min(self.args.deadline, time.monotonic() + 25)
        while time.monotonic() < until:
            result = self.cli("status", "--json", "--peers=false", seconds=4)
            if result.stdout:
                status = lease.parse_json(result.stdout)
                if status.get("BackendState") == "Running":
                    require(result.returncode == 0, "peer status failed")
                    return qualify_local(status)
            time.sleep(0.25)
        require(False, "peer never reached its running state")


def current_netns():
    return Path("/proc/self/ns/net").stat().st_ino


def child_suite(args):
    require(sys.platform == "linux" and os.getuid() != 0 and args.phase in lease.PHASES
            and args.deadline > time.monotonic(), "isolated peer client invocation rejected")
    require(lease.private_directory(args.suite) == args.suite.resolve()
            and lease.private_directory(args.state) == args.state.resolve(), "peer working directories rejected")
    require(current_netns() != args.host_netns and {name for _, name in socket.if_nameindex()} == {"lo"},
            "peer suite requires a private network namespace")
    env = {"PATH": str(Path(args.tailscale).parent), "HOME": str(args.suite), "LANG": "C.UTF-8",
           "SSL_CERT_FILE": str(args.suite / "relay-ca.pem"), "SSL_CERT_DIR": str(args.suite / "empty-certs"),
           # The only route is through the local TLS bridge. Tailscale would otherwise pause login.
           "TS_ASSUME_NETWORK_UP_FOR_TEST": "true", "TS_NO_LOGS_NO_SUPPORT": "true", "GOMAXPROCS": "2", "GOMEMLIMIT": "96MiB"}
    with ExitStack() as stack:
        serve(stack, TLSProxy(("127.0.0.1", 443), proxy_class(args.suite / "relay.sock")))
        serve(stack, ThreadingHTTPServer(("127.0.0.1", BACKEND), Sensor))
        devices = {role: PeerDaemon(role, args, env, stack) for role in NAMES}
        if args.phase == "original":
            for device in devices.values():
                device.enroll()
        local = {role: device.identity() for role, device in devices.items()}
        expose = devices["private"].cli("serve", "--bg", "--tcp=" + str(PORT), "tcp://127.0.0.1:" + str(BACKEND))
        require(expose.returncode == 0, "private synthetic TCP service could not be exposed")
        address = next(ip for ip in local["private"]["ips"] if ipaddress.ip_address(ip).version == 4)
        checks = access_checks(address, min(args.deadline - 20, time.monotonic() + 30))
        lease.write_private(args.suite / "observation.json", {"local": local, "checks": checks})
        # Keep peers online for the parent's independent Headscale read.
        while time.monotonic() < args.deadline:
            require(all(device.process.poll() is None for device in devices.values()), "isolated peer stopped early")
            time.sleep(0.2)


class PairPeers:
    def __init__(self, config, runner, *, relay_ca, relay_ca_sha256, tailscale, tailscaled):
        self.cfg = config
        self.runner = runner
        self.ca = Path(relay_ca)
        self.ca_sha = relay_ca_sha256
        self.tailscale = self._tool(tailscale)
        self.tailscaled = self._tool(tailscaled)
        self.active = set()
        self.claimed = set()

    @staticmethod
    def _tool(value):
        path = Path(value)
        require(path.is_absolute() and path.is_file() and os.access(path, os.X_OK), "reviewed peer tool unavailable")
        return str(path)

    def _scope(self, call, host, phase, address):
        require(type(host) is pair.Host and host.phase == phase and host.role == "relay"
                and call.step == ("seed-and-check" if phase == "original" else "verify-replacement")
                and call.directory == self.cfg.run_directory and call.directory.name == call.plan.run
                and lease.private_directory(call.directory) == call.directory.resolve()
                and not os.path.lexists(call.directory / "closed.json")
                and time.time() < call.plan.expires_at and call.monotonic() < call.deadline,
                "peer observation outside its reviewed relay scope")
        lease.expected_names(call.plan.run)
        ip = ipaddress.IPv4Address(address)
        require(str(ip) == address and ip.is_global, "relay observation requires its verified public IPv4")
        manifest = pair.private_json(call.directory, "lease.json", 4 * 1024 * 1024)
        require(manifest["run"] == call.plan.run and manifest["expires"] == call.plan.expires_at
                and pair.digest(manifest["baseline"]) == call.plan.baseline_sha256
                and pair.private_json(call.directory, pair.STARTED) == {
                    "run": call.plan.run, "approvedSha256": call.plan.approval_sha256(),
                }, "peer observation lease or approval differs")
        created = pair.private_json(call.directory, f"{phase}-created.json")
        require(lease.positive_id(host.server_id) in created["servers"]
                and lease.positive_id(host.ip_id) in created["primary_ips"], "relay was not created by this lease")
        prefix = f"{phase}-relay"
        installed = pair.private_json(call.directory, f"{prefix}-installed.json")
        proof = pair.private_json(call.directory, f"{prefix}-production-install-proof.json")
        binding = {"run": call.plan.run, "phase": phase, "role": "relay", "serverId": host.server_id,
                   "ipv4": address, "expires": call.plan.expires_at}
        require(installed["binding"] == binding and rescue.BOOT_ID.fullmatch(proof["installedBootId"])
                and proof["ipId"] == host.ip_id
                and proof["serverId"] == host.server_id and proof["productionInputsSha256"]
                == call.plan.production_inputs_sha256, "relay install and approved provider identities differ")
        pin = call.directory / f"{prefix}-installed-known-hosts"
        key = installed["installedHostKey"]
        require(rescue.known_key(lease.read_private(pin, 4096), address, rescue.ed25519_key(key)) == key
                and hashlib.sha256(key.encode("ascii")).hexdigest() == proof["pinSha256"],
                "peer observation relay SSH pin differs from the install receipt")
        identity = call.directory / lease_host_steps.OPERATOR_KEY
        lease.read_private(identity, 4096)
        ca = lease.read_private(self.ca, 65536)
        require(pair.is_digest(self.ca_sha) and hashlib.sha256(ca).hexdigest() == self.ca_sha,
                "reviewed relay CA differs")
        return pin, identity, ca, proof["installedBootId"]

    def _run(self, call, command, *, seconds, cleaning=False):
        cancel = (lambda: False) if cleaning else call.interrupted
        cursor = call.deadline - call.monotonic()
        budget = min(seconds, cursor - (0 if cleaning else STOP_RESERVE))
        if cancel():
            raise InterruptedError
        require(budget > 0, "peer command deadline reached")
        result = self.runner.run(command, budget, label="peer observation", cwd=call.directory,
                                 env=self.cfg.child_env(), grace=5, interrupted=cancel, stdout_only=True)
        if result.reason == "interrupted" or cancel():
            raise InterruptedError
        require(result.reason is None and result.gone and result.code in ((0, 5) if cleaning else (0,)),
                "bounded peer operation failed")
        return result.output

    def _ssh(self, call, address, pin, identity, boot_id, operation, *params):
        options = lease_host_steps.pinned_ssh_options(call.directory, 22, identity=identity, known_hosts=pin)
        excerpt = '[[ $(cat /proc/sys/kernel/random/boot_id) == "$1" && $(hostname) == relay ]]\nshift\n'
        excerpt += operation
        command = shlex.join(["sudo", "-n", "timeout", "--kill-after=3", "15", "bash", "-euc",
                              excerpt, "terrace-peer", boot_id, *params])
        return self._run(call, [self._tool(self.cfg.ssh), *options, "-T", "-o", "IdentityAgent=none",
                                "-o", "ClearAllForwardings=yes", "operator@" + address, command], seconds=22)

    def _unit(self, call, suffix, child, *, private=False, seconds=MAX_UNIT_RUNTIME):
        unit = f"terrace-cloud-{call.plan.run}-peers-{suffix}.service"
        require(unit not in self.claimed and self._not_found(call, unit), "peer unit is already in use")
        command = [self.cfg.sudo, "-n", str(driver.SYSTEMD / "systemd-run"), "--quiet", "--collect",
                   "--unit=" + unit, "--uid=" + self.cfg.user, "--service-type=exec",
                   "--property=RuntimeMaxSec=" + str(seconds), "--property=TimeoutStopSec=8",
                   "--property=KillMode=control-group", "--property=NoNewPrivileges=yes",
                   "--property=UMask=0077", "--property=LimitCORE=0",
                   "--property=StandardOutput=null", "--property=StandardError=null",
                   "--property=MemoryMax=512M", "--property=TasksMax=128"]
        if private:
            command += ["--property=PrivateNetwork=yes", "--property=AmbientCapabilities=CAP_NET_BIND_SERVICE",
                        "--property=CapabilityBoundingSet=CAP_NET_BIND_SERVICE",
                        "--property=InaccessiblePaths=-/run/nscd",
                        "--property=BindReadOnlyPaths=" + str(child[-1]) + ":/etc/hosts"]
            child = child[:-1]
        self.claimed.add(unit)
        self.active.add(unit)
        self._run(call, [*command, "--", *child], seconds=20)

    def _not_found(self, call, unit, *, cleaning=False):
        expected = {"LoadState": "not-found", "ActiveState": "inactive", "SubState": "dead", "MainPID": "0",
                    "ControlPID": "0", "ControlGroup": "", "Job": ""}
        rows = self._run(call, [driver.SYSTEMCTL, "show", unit, "--all", "--property=" + ",".join(expected)],
                         seconds=10, cleaning=cleaning).decode("ascii").splitlines()
        return sorted(rows) == sorted(f"{key}={value}" for key, value in expected.items()) and not os.path.lexists(
            Path("/sys/fs/cgroup/system.slice") / unit
        )

    def stop_local(self, call):
        for unit in sorted(self.active):
            if not self._not_found(call, unit, cleaning=True):
                self._run(call, [self.cfg.sudo, "-n", driver.SYSTEMCTL, "stop", unit], seconds=15, cleaning=True)
            for attempt in range(5):
                if self._not_found(call, unit, cleaning=True):
                    self.active.remove(unit)
                    break
                require(attempt < 4, "isolated peer unit or cgroup remains")
                time.sleep(0.15)
        return True

    def verify_local(self, call):
        require(not self.active and all(self._not_found(call, unit, cleaning=True) for unit in self.claimed),
                "isolated peer process or cgroup remains")
        return True

    def _observe(self, call, host, address, phase):
        pin, identity, ca, boot = self._scope(call, host, phase, address)
        receipt = call.directory / (SEED if phase == "original" else REPLACEMENT)
        require(not os.path.lexists(receipt), "peer phase already has an observation")
        state_dir = call.directory / "peer-client-state"
        if phase == "original":
            state_dir.mkdir(mode=0o700)
        lease.private_directory(state_dir)

        def remote(script, *arguments):
            return self._ssh(call, address, pin, identity, boot, script, *arguments)

        before = control_hash(remote("cd /var/lib/headscale && sha256sum noise_private.key derp_server_private.key"))
        with tempfile.TemporaryDirectory(prefix="terrace-peer-", dir="/tmp") as scratch:
            suite = Path(scratch)
            rescue.write_new_text(suite / "relay-ca.pem", ca.decode("ascii"))
            rescue.write_new_text(suite / "hosts", f"127.0.0.1 localhost {HOSTNAME}\n::1 localhost\n")
            (suite / "empty-certs").mkdir(mode=0o700)
            key_ids = []
            try:
                if phase == "original":
                    require(lease.parse_json(remote("headscale nodes list -o json 2>/dev/null")) in (None, []),
                            "synthetic relay has prior peers")
                    remote('headscale users create rehearsal-synthetic >/dev/null 2>&1')
                    for role, name in NAMES.items():
                        row = lease.parse_json(remote(
                            'headscale preauthkeys create --tags "$1" --expiration 5m -o json 2>/dev/null',
                            "tag:" + name,
                        ))
                        key_ids.append(str(headscale_id(row["id"])))
                        key = row.get("key")
                        require(type(key) is str and re.fullmatch(r"[A-Za-z0-9_-]{20,256}", key),
                                "synthetic enrollment key rejected")
                        rescue.write_new_text(suite / (role + ".auth"), key + "\n")
                    require(len(set(key_ids)) == len(NAMES), "synthetic enrollment keys reused")
                options = lease_host_steps.pinned_ssh_options(call.directory, 22, identity=identity, known_hosts=pin)
                relay_socket = suite / "relay.sock"
                self._unit(call, phase + "-forward",
                           [self._tool(self.cfg.ssh), *options, "-NT", "-o", "IdentityAgent=none",
                            "-o", "ExitOnForwardFailure=yes", "-o", "StreamLocalBindUnlink=no",
                            "-L", str(relay_socket) + ":127.0.0.1:443", "operator@" + address], seconds=210)
                wait_for_socket(relay_socket, lambda: None,
                                deadline=min(call.deadline - STOP_RESERVE, call.monotonic() + 15),
                                cancelled=call.interrupted)
                active_until = min(call.deadline - STOP_RESERVE, call.monotonic() + MAX_UNIT_RUNTIME - 5)
                self._unit(call, phase + "-clients",
                           self.cfg.py("infra", "cloud", "rehearsal_pair_peers.py") + [
                               phase, str(suite), str(state_dir), self.tailscale, self.tailscaled,
                               repr(active_until), str(current_netns()),
                               str(suite / "hosts"),
                           ], private=True)
                output_path = suite / "observation.json"
                while not output_path.exists():
                    if call.interrupted():
                        raise InterruptedError
                    if (suite / "failed.json").exists():
                        failure = pair.private_json(suite, "failed.json")
                        require(type(failure) is list and len(failure) <= 8
                                and all(name == "rehearsal_pair_peers.py" and type(line) is int and 1 <= line <= 9999
                                        for name, line in failure), "invalid peer failure receipt")
                        lease.write_private(call.directory / f"production-pair-{phase}-peer-failure.json", failure)
                        raise pair.Refused("private peer check failed")
                    require(call.monotonic() < active_until - 25, "peer observation did not arrive before its deadline")
                    time.sleep(0.2)
                observation = pair.private_json(suite, output_path.name)
                require(set(observation) == {"local", "checks"}
                        and observation["checks"] == dict.fromkeys(pair.ACCESS_CHECKS[4:], True),
                        "synthetic private peer checks rejected")
                # Headscale can report the last connected node offline until the next map update.
                online_deadline = min(active_until - 25, call.monotonic() + 60)
                while True:
                    rows = lease.parse_json(remote("headscale nodes list -o json 2>/dev/null"))
                    if (type(rows) is not list or len(rows) != len(NAMES)
                            or all(row.get("online") is True for row in rows)
                            or call.monotonic() >= online_deadline):
                        break
                    time.sleep(1)
                nodes = qualify_nodes(rows, observation["local"])
                if phase == "original":
                    for key_id in key_ids:
                        remote('headscale preauthkeys expire --id "$1" >/dev/null 2>&1', key_id)
                    keys = lease.parse_json(remote("headscale preauthkeys list -o json 2>/dev/null"))
                    require(type(keys) is list and len(keys) == len(key_ids)
                            and {str(headscale_id(row["id"])) for row in keys} == set(key_ids)
                            and all(row.get("used") is True and not row.get("reusable")
                                    and not row.get("ephemeral") for row in keys),
                            "synthetic enrollment is not a consumed single-use set")
                after = control_hash(remote("cd /var/lib/headscale && sha256sum noise_private.key derp_server_private.key"))
                require(after == before, "Headscale control identity changed during the peer test")
            finally:
                self.stop_local(call)

        state = {"controlIdentity": after, "peerIdentity": pair.digest(nodes)}
        if phase == "replacement":
            seed = pair.private_json(call.directory, SEED)
            require(seed["state"] == state and seed["serverId"] != host.server_id and seed["address"] != address,
                    "replacement peer or control identity changed")
        lease.write_private(receipt, {"run": call.plan.run, "serverId": host.server_id, "address": address,
                                      "state": state, "checks": observation["checks"]})
        return state, observation["checks"]

    def observe_seed(self, call, relay, address):
        return self._observe(call, relay, address, "original")

    def observe_replacement(self, call, relay, address):
        return self._observe(call, relay, address, "replacement")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error=False)
    parser.add_argument("phase", choices=lease.PHASES)
    parser.add_argument("suite", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("tailscale")
    parser.add_argument("tailscaled")
    parser.add_argument("deadline", type=float)
    parser.add_argument("host_netns", type=int)
    os.umask(0o077)
    try:
        args, extra = parser.parse_known_args(argv)
        require(not extra, "isolated peer command fields rejected")
        child_suite(args)
    except (Exception, KeyboardInterrupt) as exc:
        if "args" in locals() and current_netns() != args.host_netns:
            lease.write_private(lease.private_directory(args.suite) / "failed.json", pair.failure_site(exc))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
