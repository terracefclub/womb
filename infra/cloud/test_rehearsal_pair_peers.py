"""Loopback socket and offline control fixtures for isolated Headscale peer acceptance."""

from contextlib import ExitStack
from dataclasses import replace
import json
from pathlib import Path
import socket
import socketserver
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_pair_peers as peers
import rehearsal_production_pair as pair
from test_rehearsal_production_pair import RUN


def peer_observation():
    local = {}
    rows = []
    for index, (role, name) in enumerate(peers.NAMES.items(), 1):
        key = "nodekey:" + str(index) * 64
        ip = f"100.64.0.{index}"
        local[role] = peers.qualify_local({"BackendState": "Running", "TailscaleIPs": [ip],
                                         "Self": {"ID": f"peer-{index}", "PublicKey": key}})
        rows.append({"id": index, "given_name": name, "machine_key": "mkey:" + str(index) * 64,
                     "node_key": key, "ip_addresses": [ip], "online": True, "tags": ["tag:" + name]})
    return local, rows


class LocalSocks(socketserver.BaseRequestHandler):
    """Fixture of a successful SOCKS dial or protocol-level ACL rejection."""

    def handle(self):
        self.request.settimeout(5)
        assert peers.read_exact(self.request, 3) == b"\x05\x01\x00"
        self.request.sendall(b"\x05\x00")
        request = peers.read_exact(self.request, 10)
        assert request[:4] == b"\x05\x01\x00\x01" and request[4:8] == bytes((100, 64, 0, 2))
        if self.server.deny:
            self.request.sendall(b"\x05\x02\x00\x01" + b"\0" * 6)
            return
        self.request.sendall(b"\x05\x00\x00\x01" + b"\0" * 6)
        with socket.create_connection(self.server.destination, timeout=5) as target:
            end = b""
            while b"\r\n\r\n" not in end:
                try:
                    block = self.request.recv(4096)
                except ConnectionResetError:
                    return
                if not block:
                    return
                end += block
            target.sendall(end)
            while data := target.recv(4096):
                self.request.sendall(data)


class PeerTests(unittest.TestCase):
    def test_live_loopback_http_path_method_and_network_denials(self):
        with ExitStack() as stack:
            sensor = peers.ThreadingHTTPServer(("127.0.0.1", 0), peers.Sensor)
            peers.serve(stack, sensor)
            controlled = {}
            denied = None
            for role in ("application", "denied"):
                transport = peers.TLSProxy(("127.0.0.1", 0), LocalSocks)
                transport.destination = sensor.server_address
                transport.deny = role == "denied"
                controlled[role] = transport.server_address[1]
                peers.serve(stack, transport)
                if transport.deny:
                    denied = transport
            with socket.socket() as closed:
                closed.bind(("127.0.0.1", 0))
                with patch.multiple(peers, SOCKS=controlled, PORT=closed.getsockname()[1]):
                    self.assertEqual(peers.access_checks("100.64.0.2"), dict.fromkeys(pair.ACCESS_CHECKS[4:], True))
                    denied.deny = False
                    with self.assertRaisesRegex(pair.Refused, "unauthorized peer"):
                        peers.access_checks("100.64.0.2")

    def test_headscale_only_accepts_unambiguous_positive_integer_ids(self):
        self.assertEqual(peers.headscale_id("42"), 42)
        self.assertEqual(peers.headscale_id(42), 42)
        for invalid in (None, True, 1.0, -1, 0, "0", "01", "+1", "1.0", " 1", 2**64, str(2**64)):
            with self.assertRaises(pair.Refused):
                peers.headscale_id(invalid)

    def test_offline_nodes_unexpected_tags_key_and_address_fail_closed(self):
        local, rows = peer_observation()
        self.assertEqual(set(peers.qualify_nodes(rows, local)), set(peers.NAMES))
        for change in (
            {"tags": ["tag:unexpected"]}, {"online": False}, {"node_key": "nodekey:" + "f" * 64},
            {"ip_addresses": ["8.8.8.8"]}, {"machine_key": rows[1]["machine_key"]}, {"id": rows[1]["id"]},
        ):
            with self.subTest(change=change), self.assertRaises(pair.Refused):
                peers.qualify_nodes([{**rows[0], **change}, *rows[1:]], local)

    def test_headscale_control_checks_both_expected_key_files(self):
        noise = "1" * 64 + "  noise_private.key\n"
        derp = "2" * 64 + "  derp_server_private.key\n"
        self.assertTrue(pair.is_digest(peers.control_hash((noise + derp).encode())))
        for bad in (noise, derp + noise, noise + derp.replace("2", "1"), noise + derp + "extra\n"):
            with self.subTest(bad=bad), self.assertRaises(pair.Refused):
                peers.control_hash(bad.encode())

    def test_client_unit_has_private_network_bounds_and_exact_group_cleanup(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root).resolve() / RUN
            directory.mkdir(mode=0o700)
            adapter = peers.PairPeers(driver.Config(directory), None, relay_ca=directory / "ca.pem",
                                      relay_ca_sha256="1" * 64, tailscale=sys.executable, tailscaled=sys.executable)
            plan = pair.Plan(RUN, *("1" * 64 for _ in range(7)), int(time.time()) + 2000)
            call = pair.Call(plan, directory, "seed-and-check", 420, lambda: False, time.monotonic() + 420,
                             time.monotonic)
            with (patch.object(adapter, "_not_found", return_value=True),
                  patch.object(adapter, "_run", return_value=b"") as run):
                adapter._unit(call, "original-clients", [sys.executable, "fixture", str(directory / "hosts")],
                              private=True)
                invocation = run.call_args.args[1]
                for option in ("--property=InaccessiblePaths=-/run/nscd", "--property=PrivateNetwork=yes", "--property=RuntimeMaxSec=180",
                               "--property=KillMode=control-group", "--property=LimitCORE=0",
                               "--property=CapabilityBoundingSet=CAP_NET_BIND_SERVICE"):
                    self.assertIn(option, invocation)
                self.assertEqual(invocation[-3:], ["--", sys.executable, "fixture"])
            unit, = adapter.active
            with (patch.object(adapter, "_not_found", side_effect=[False, True]) as check,
                  patch.object(adapter, "_run", return_value=b"") as run):
                self.assertTrue(adapter.stop_local(call))
                self.assertEqual(run.call_args.args[1][-2:], ["stop", unit])
                self.assertEqual(check.call_count, 2)
                self.assertEqual(adapter.active, set())

    def test_replacement_reuses_peer_keys_and_refuses_a_changed_control_key(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root).resolve() / RUN
            directory.mkdir(mode=0o700)
            cfg = driver.Config(directory, ssh=sys.executable)
            adapter = peers.PairPeers(cfg, None, relay_ca=directory / "ca",
                                      relay_ca_sha256="1" * 64, tailscale=sys.executable, tailscaled=sys.executable)
            plan = pair.Plan(RUN, *("1" * 64 for _ in range(7)), int(time.time()) + 2000)
            call = pair.Call(plan, directory, "seed-and-check", 420, lambda: False, time.monotonic() + 420,
                             time.monotonic)
            local, rows = peer_observation()
            node_read_count = 0
            controls = [b"1" * 64 + b"  noise_private.key\n" + b"2" * 64 + b"  derp_server_private.key\n"]
            keys = []

            def remote(_call, _addr, _pin, _identity, _boot, command, *args):
                nonlocal node_read_count
                if "sha256sum" in command:
                    return controls[0]
                if "nodes list" in command:
                    node_read_count += 1
                    if node_read_count == 2:
                        return json.dumps([{**row, "online": False} for row in rows]).encode()
                    return b"[]" if node_read_count == 1 else json.dumps(rows).encode()
                if "preauthkeys create" in command:
                    row = {"id": str(len(keys) + 1), "key": "k" * 36}
                    keys.append(row)
                    return json.dumps(row).encode()
                if "preauthkeys list" in command:
                    return json.dumps([{**row, "used": True} for row in keys]).encode()
                return b""

            def unit(_call, suffix, arguments, **_kwargs):
                if suffix.endswith("-clients"):
                    suite = Path(arguments[-7])
                    lease.write_private(suite / "observation.json", {
                        "local": local, "checks": dict.fromkeys(pair.ACCESS_CHECKS[4:], True),
                    })

            with (patch.object(adapter, "_scope", return_value=(directory / "pin", directory / "id", b"CA", "boot")),
                  patch.object(adapter, "_ssh", side_effect=remote),
                  patch.object(adapter, "_unit", side_effect=unit),
                  patch.object(adapter, "stop_local", return_value=True) as stopped,
                  patch.object(peers, "current_netns", return_value=1),
                  patch.object(peers, "wait_for_socket")):
                original = pair.Host("original", "relay", 4, 5)
                replacement = pair.Host("replacement", "relay", 6, 7)
                seed = adapter.observe_seed(call, original, "8.8.8.8")
                call = replace(call, step="verify-replacement")
                self.assertEqual(adapter.observe_replacement(call, replacement, "9.9.9.9"), seed)
                (directory / peers.REPLACEMENT).unlink()
                with self.assertRaisesRegex(pair.Refused, "identity changed"):
                    adapter.observe_replacement(call, replacement, "8.8.8.8")
                self.assertFalse((directory / peers.REPLACEMENT).exists())
                controls[0] = controls[0].replace(b"2" * 64, b"3" * 64)
                with self.assertRaisesRegex(pair.Refused, "identity changed"):
                    adapter.observe_replacement(call, replacement, "9.9.9.9")
                self.assertEqual(len(keys), 3)
                self.assertEqual(stopped.call_count, 4)


if __name__ == "__main__":
    unittest.main()
