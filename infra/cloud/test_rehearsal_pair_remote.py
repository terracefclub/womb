"""Exercise the independent controller against a local binary-pipe SSH stand-in."""

from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rehearsal_pair_channel as channel
import rehearsal_pair_remote as remote
import rehearsal_pair_run as linux
from rehearsal_pair_storage_lease import StoragePlan


PAIR_RUN, STORAGE_RUN = "a" * 32, "b" * 32
PIN = "c" * 64

# Separate real process, stdin/stdout for protocol only, stderr independently captured.
# The stand-in checks the actual signed request and response with OpenSSH.
CHILD = r"""
import hashlib, json, os, pathlib, select, subprocess, sys, tempfile, time

mode, pair, storage, ssh_keygen, namespace, witness, cleanup, *events = sys.argv[1:]
witness = pathlib.Path(witness)
cleanup = pathlib.Path(cleanup)
def emit(value):
    sys.stdout.buffer.write(json.dumps(value, separators=(",", ":")).encode() + b"\n")
    sys.stdout.buffer.flush()

def sha(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()

def final(status):
    return {"run": pair, "storageRun": storage, "pair": {"status": status, "teardownFailures": []},
            "failedStep": None, "teardownFailures": [], "filePurgeVerified": True, "storagePurgeFailed": False,
            "storageDeleted": True, "initialBaselineVerified": True, "status": status}

request = json.loads(sys.stdin.buffer.readline())
assert set(request) == {"placement", "storage", "reader_keys", "prepared"}
assert request["storage"]["plan"]["run"] == storage and request["storage"]["plan"]["pair_run"] == pair
assert request["prepared"] == "c" * 64
assert set(request["reader_keys"]) == {"app", "relay"}
sys.stderr.write("synthetic local SSH diagnostic\n")
sys.stderr.flush()
if mode == "incomplete":
    emit({"final": final("passed")})
elif mode == "wrong-run":
    emit({"final": {**final("failed"), "storageRun": "e" * 32}})
elif mode == "nonzero":
    emit({"final": final("failed")})
    raise SystemExit(7)
elif mode == "input-closed":
    os.close(0)
    time.sleep(0.2)
    emit({"final": final("failed")})
elif mode == "drift":
    emit({"schema": 1, "event": events[1], "scope": storage, "nonce": "d" * 64,
          "expires": int(time.time()) + 50, "body": {}})
    assert not sys.stdin.buffer.read(1)
    # A full stdout pipe would otherwise hold up the supervised runner's exit.
    os.set_blocking(1, False)
    pending = memoryview(b"synthetic cleanup output " * 10000)
    until = time.monotonic() + 4
    while pending and time.monotonic() < until:
        if select.select([], [1], [], max(0, until - time.monotonic()))[1]:
            pending = pending[os.write(1, pending[:4096]):]
    if not pending:
        cleanup.write_text("received relay EOF and drained cleanup")
else:
    with tempfile.TemporaryDirectory() as temp:
        allowed = pathlib.Path(temp) / "allowed"
        signature = pathlib.Path(temp) / "signature"
        allowed.write_text("controller " + request["storage"]["approval_public_key"] + "\n")
        for i, event in enumerate(events):
            body = {"i": i, "dummy": "synthetic " * 10000 if i == 0 else "small"}
            request_frame = {"schema": 1, "event": event, "scope": storage,
                             "nonce": f"{i + 1:064x}", "expires": int(time.time()) + 50, "body": body}
            emit(request_frame)
            while True:
                line = sys.stdin.buffer.readline()
                assert line
                if line != b"tick\n":
                    break
                witness.write_text("received live heartbeat")
            value = json.loads(line)
            assert value["response"] == {"event": event, "echo": body["dummy"]}
            signature.write_text(value["signature"])
            message = json.dumps({"schema": 1, "request": sha(request_frame), "response": sha(value["response"])},
                                 sort_keys=True, separators=(",", ":")).encode() + b"\n"
            subprocess.run([ssh_keygen, "-Y", "verify", "-n", namespace, "-f", str(allowed),
                            "-I", "controller", "-s", str(signature)], input=message,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5, check=True)
        emit({"final": final("passed")})
"""


@dataclass(frozen=True)
class FixturePlacement:
    source: str = "8.8.4.4/32"
    location: str = "nbg1"
    app_type: str = "cpx42"
    relay_type: str = "cpx22"


class InputTests(unittest.TestCase):
    def fixture(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        return Path(temporary.name).resolve()

    def test_receive_preserves_first_heartbeat_on_same_os_pipe(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        self.addCleanup(os.close, writer)
        expected = {"prepared": PIN, "body": {"synthetic": True}}
        os.write(writer, channel.encode(expected) + channel.PING)
        fixture_os = SimpleNamespace(read=lambda fd, count: os.read(reader, count) if fd == 0 else b"")
        with patch.object(linux, "os", fixture_os):
            self.assertEqual(linux.receive(), expected)
        self.assertEqual(os.read(reader, len(channel.PING)), channel.PING)

    def test_receive_refuses_initial_header_truncated_by_eof(self):
        reader, writer = os.pipe()
        self.addCleanup(os.close, reader)
        os.write(writer, b'{"prepared":')
        os.close(writer)
        with patch.object(linux, "os", SimpleNamespace(read=lambda _fd, count: os.read(reader, count))):
            with self.assertRaises(channel.lease.Rejected):
                linux.receive()

    def test_execute_validates_initial_request_before_creating_live_settings(self):
        root = self.fixture()
        storage = {"plan": {"run": STORAGE_RUN}, "config": {"credential_file": str(root / "provider-token")}}
        discovered = {"warm": {"storageRun": STORAGE_RUN}, "inputs": storage["config"]}
        request = {"prepared": PIN, "reader_keys": {}, "placement": {}, "storage": storage}
        with (patch.object(linux, "ready", return_value=discovered), patch.object(linux, "Live") as live):
            for invalid in ({**request, "prepared": "d" * 64},
                            {**request, "storage": {**storage, "plan": {"run": "e" * 32}}},
                            {**request, "storage": {**storage, "config": {"credential_file": str(root / "other")}}}):
                with self.assertRaises(channel.lease.Rejected):
                    linux.execute(root, PIN, invalid)
            live.assert_not_called()
        self.assertFalse((root / "storage-settings").exists())

    def test_execute_enters_supervision_before_running_live_session(self):
        root = self.fixture()
        events = []
        lock = root / "shared-build-lock"
        lock.touch(mode=0o600)
        storage = {"plan": {"run": STORAGE_RUN}, "config": {"credential_file": str(root / "provider-token")}}
        discovered = {"warm": {"storageRun": STORAGE_RUN}, "inputs": storage["config"]}
        request = {"prepared": PIN, "reader_keys": {"app": "app fixture", "relay": "relay fixture"},
                   "placement": FixturePlacement().__dict__, "storage": storage}

        class Supervisor:
            def __init__(self, cfg, approver):
                self.cfg, self.approver = cfg, approver
                events.append("supervisor-instantiated")

            def __enter__(self):
                events.append("supervisor-entered")
                return self

            def __call__(self, event, payload, _deadline, interrupted):
                self_outer.assertFalse(interrupted())
                events.append(event)
                return payload

            def __exit__(self, *_):
                events.append("supervisor-closed")

        class Live:
            def __init__(self, path, digest, settings, settings_sha, placement, readers, exchange):
                self_outer.assertEqual((path, digest), (root, PIN))
                self_outer.assertEqual(channel.lease.parse_json(channel.lease.read_private(settings, 65536)), request["storage"])
                self_outer.assertTrue(channel.pair.is_digest(settings_sha))
                self_outer.assertEqual(placement.location, FixturePlacement().location)
                self_outer.assertEqual(readers, {"app": b"app fixture", "relay": b"relay fixture"})
                self.exchange = exchange
                self.storage = SimpleNamespace(cfg="config", approver="reviewer")
                events.append("live-instantiated")

            def run(self):
                self_outer.assertEqual(events[-1], "supervisor-entered")
                with lock.open("rb+") as concur:
                    with self_outer.assertRaises(BlockingIOError):
                        fcntl.flock(concur.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    received = self.exchange("prepare-pair", {"result": True}, time.monotonic() + 5, lambda: False)
                    fcntl.flock(concur.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    return received

        self_outer = self
        with (patch.object(linux, "ready", return_value=discovered),
              patch.object(linux, "Live", Live), patch.object(linux, "Supervision", Supervisor)):
            self.assertEqual(linux.execute(root, PIN, request, lock=lock), {"result": True})
        self.assertEqual(events, ["live-instantiated", "supervisor-instantiated", "supervisor-entered",
                                  "prepare-pair", "supervisor-closed"])


@unittest.skipUnless(shutil.which("ssh-keygen"), "requires local OpenSSH signing and verification")
class LocalRemoteTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.ssh_keygen = shutil.which("ssh-keygen")
        self.key = self.root / "approver"
        approver = self.keypair(self.key)
        readers = {role: self.root / (role + "-reader") for role in ("app", "relay")}
        for path in readers.values():
            self.keypair(path)
        expires = int(time.time()) + 100
        digest = "f" * 64
        plan = StoragePlan(STORAGE_RUN, PAIR_RUN, "nbg1", "hel1", "cpx22", "8.8.4.4/32", "9.9.9.9/32",
                           digest, digest, digest, approver, digest, expires - 30, expires)
        inputs = {"source": str(self.root), "credential_file": str(self.root / "provider-token"),
                  "source_sha256": digest, "sudo": "/run/wrappers/bin/sudo"}
        warm = {"toolRoot": str(self.root), "tools": {"python": sys.executable, "ssh_keygen": self.ssh_keygen}}
        self.heartbeat = self.root / "heartbeat"
        self.cleanup = self.root / "cleanup"
        self.events = []
        self.operator = SimpleNamespace(storage=plan, key=self.key, approver=approver, readers=readers,
                                        inputs=inputs, warm=warm, credential=digest, placement=FixturePlacement(),
                                        dispatch=self.dispatch)
        self.log = self.root / "ssh.stderr"

    def keypair(self, path):
        subprocess.run([self.ssh_keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
                       timeout=5, check=True, capture_output=True)
        return " ".join(path.with_suffix(".pub").read_text().split()[:2])

    def dispatch(self, event, body, deadline):
        if body["i"] == 0:
            # Hold the first review until the independent child has really received a ping.
            cutoff = min(deadline, time.monotonic() + 14)
            while not self.heartbeat.exists() and time.monotonic() < cutoff:
                time.sleep(0.025)
            self.assertTrue(self.heartbeat.exists(), "observer did not keep the independent pipe alive")
        return {"event": event, "echo": body["dummy"]}

    def connect(self, mode):
        args = [sys.executable, "-I", "-B", "-u", "-c", CHILD, mode, PAIR_RUN, STORAGE_RUN, self.ssh_keygen,
                channel.NAMESPACE, str(self.heartbeat), str(self.cleanup), *channel.EVENTS]
        return remote.connect(args, self.operator, PIN, self.log, note=self.events.append)

    def test_real_pipe_heartbeats_and_signatures_precede_bound_final_result(self):
        result = self.connect("success")
        self.assertEqual(result["status"], "passed")
        self.assertEqual(self.events, list(channel.EVENTS))
        self.assertEqual(self.heartbeat.read_text(), "received live heartbeat")
        self.assertIn("synthetic local SSH diagnostic", self.log.read_text())
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)

    def test_passing_final_cannot_skip_reviews(self):
        with self.assertRaises(channel.lease.Rejected):
            self.connect("incomplete")
        self.assertFalse(self.events)

    def test_failed_result_still_requires_matching_run(self):
        with self.assertRaises(channel.lease.Rejected):
            self.connect("wrong-run")

    def test_nonzero_exit_rejects_even_well_scoped_final_frame(self):
        with self.assertRaises(channel.lease.Rejected):
            self.connect("nonzero")

    def test_pending_final_frame_survives_heartbeat_broken_pipe(self):
        class FastEvent(threading.Event):
            def wait(self, timeout=None):
                return super().wait(min(timeout, 0.015) if timeout is not None else None)

        observed = []
        send = channel.send

        def track(fd, data, deadline, **kwargs):
            try:
                return send(fd, data, deadline, **kwargs)
            except BrokenPipeError:
                if data == channel.PING:
                    observed.append("heartbeat pipe closed")
                raise

        threads = SimpleNamespace(Thread=threading.Thread, Lock=threading.Lock, Event=FastEvent)
        with patch.object(remote, "threading", threads), patch.object(channel, "send", side_effect=track):
            result = self.connect("input-closed")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(observed, ["heartbeat pipe closed"])

    def test_observer_rejection_closes_binary_input_and_reaps_child(self):
        with self.assertRaises(channel.lease.Rejected):
            self.connect("drift")
        self.assertEqual(self.cleanup.read_text(), "received relay EOF and drained cleanup")
        self.assertFalse(self.events)

    def test_command_requires_exclusive_known_hosts_and_no_pty(self):
        pin = self.root / "linux-known-hosts"
        pin.write_text(f"operator.invalid {self.operator.approver}\n")
        pin.chmod(0o600)
        args = remote.ssh_command("operator@operator.invalid", self.key, "/staged tree", "/controller",
                                  "/bin/python", PIN, "/lock", pin)
        self.assertIn("-T", args)
        self.assertIn("-oStrictHostKeyChecking=yes", args)
        self.assertIn("-oGlobalKnownHostsFile=/dev/null", args)
        self.assertEqual(args[args.index("-F") + 1], "/dev/null")
        self.assertIn(f"-oUserKnownHostsFile={pin}", args)
        self.assertEqual(args[-2], "operator@operator.invalid")
        self.assertIn("/staged tree/infra/cloud/rehearsal_pair_run.py", shlex.split(args[-1]))


if __name__ == "__main__":
    unittest.main()
