"""Exercise the signed pair channel over real local pipes and OpenSSH."""

from pathlib import Path
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import rehearsal_pair_channel as channel
from rehearsal_lease_driver import Config


RUN = "a" * 32


class Pipes:
    def __init__(self):
        self.request_read, self.request_write = os.pipe()
        self.response_read, self.response_write = os.pipe()
        self.descriptors = [self.request_read, self.request_write, self.response_read, self.response_write]

    def close(self):
        for fd in self.descriptors:
            os.close(fd)

    def observer_roundtrip(self, count, respond):
        request_reader = channel.Reader(self.request_read)
        observed = []

        def work():
            try:
                for _ in range(count):
                    raw = request_reader.read(time.monotonic() + 10)
                    request = channel.lease.parse_json(raw)
                    observed.append(request)
                    deadline = time.monotonic() + 10
                    channel.send(self.response_write, channel.PING, deadline)
                    result = respond(request)
                    channel.send(self.response_write, channel.encode(result), deadline)
            except BaseException as error:
                observed.append(error)

        worker = threading.Thread(target=work)
        worker.start()
        return worker, observed


@unittest.skipUnless(shutil.which("ssh-keygen"), "requires local OpenSSH detached signatures")
class SignedChannelTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.directory = Path(scratch.name).resolve()
        self.key = self.directory / "reviewer"
        self.cfg = Config(self.directory / RUN, python=sys.executable, ssh_keygen=shutil.which("ssh-keygen"),
                          child_path=os.environ["PATH"])
        self.cfg.run_directory.mkdir(mode=0o700)
        self.approver = self.identity(self.key)
        self.pipes = Pipes()
        self.addCleanup(self.pipes.close)

    def identity(self, path):
        subprocess.run([self.cfg.ssh_keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
                       timeout=5, check=True, capture_output=True)
        return path.with_suffix(".pub").read_text().strip()

    def supervise(self):
        return channel.Supervision(self.cfg, self.approver, incoming=self.pipes.response_read,
                                   outgoing=self.pipes.request_write)

    def call(self, session, event, body):
        return session(event, body, time.monotonic() + 15, lambda: False)

    def worker_done(self, worker, observations, count):
        worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(observations), count, observations)
        self.assertTrue(all(isinstance(item, dict) for item in observations), observations)

    def test_full_order_and_large_pipe_frames_with_real_signatures(self):
        def dispatch(event, payload, deadline):
            self.assertGreater(deadline, time.monotonic())
            return {"event": event, "echo": payload["blob"]}

        observer = channel.Observer(RUN, self.key, dispatch)
        blob = "synthetic data " * 20000
        with self.supervise() as session:
            self.assertEqual(threading.active_count(), 1)
            self.assertNotEqual(session.process.pid, os.getpid())
            worker, requests = self.pipes.observer_roundtrip(len(channel.EVENTS), observer.respond)
            for event in channel.EVENTS:
                self.assertEqual(self.call(session, event, {"blob": blob}), {"event": event, "echo": blob})
            self.worker_done(worker, requests, len(channel.EVENTS))
            for request in requests:
                kept = self.cfg.run_directory / f"supervision-{request['event']}.json"
                expected = {"schema": 1, "request": channel.pair.digest(request),
                            "response": channel.pair.digest({"event": request["event"], "echo": blob})}
                self.assertEqual(channel.lease.parse_json(channel.lease.read_private(kept, 4096)), expected)
            self.assertEqual(len({request["nonce"] for request in requests}), len(channel.EVENTS))
        self.assertEqual(session.process.returncode, 0)

    def test_orderly_close_does_not_need_observer_to_close_writer(self):
        with self.supervise() as session:
            pid = session.process.pid
        self.assertEqual(session.process.returncode, 0)
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)

    def test_event_drift_seed_replay_and_reused_nonce_are_refused(self):
        calls = []
        observer = channel.Observer(RUN, self.key, lambda event, *args: calls.append(event) or {})
        nonce = secrets.token_hex(32)
        first = {"schema": 1, "event": channel.EVENTS[0], "scope": RUN, "nonce": nonce,
                 "expires": int(time.time()) + 10, "body": {}}
        result = observer.respond(first)
        self.assertIn("BEGIN SSH SIGNATURE", result["signature"])
        for invalid in (first, {**first, "event": channel.EVENTS[2], "nonce": secrets.token_hex(32)},
                        {**first, "event": channel.EVENTS[1], "scope": "b" * 32},
                        {**first, "event": channel.EVENTS[1]},
                        {**first, "event": channel.EVENTS[1], "nonce": secrets.token_hex(32), "expires": 0}):
            with self.subTest(event=invalid["event"]), self.assertRaises(channel.lease.Rejected):
                observer.respond(invalid)
        self.assertEqual(calls, [channel.EVENTS[0]])

    def test_tampered_response_cannot_publish_attestation(self):
        observer = channel.Observer(RUN, self.key, lambda *_args: {"allow": True})

        def tamper(request):
            response = observer.respond(request)
            return {**response, "response": {"allow": False}}

        with self.supervise() as session:
            worker, observations = self.pipes.observer_roundtrip(1, tamper)
            with self.assertRaises(channel.lease.Rejected):
                self.call(session, channel.EVENTS[0], {})
            self.worker_done(worker, observations, 1)
            self.assertEqual(session.index, 0)
            self.assertEqual(list(self.cfg.run_directory.glob("supervision-*.json")), [])

    def test_replayed_real_signature_fails_at_next_builder_event(self):
        observer = channel.Observer(RUN, self.key, lambda *_args: {"allow": True})
        signed = []

        def replay(request):
            if not signed:
                signed.append(observer.respond(request))
            return signed[0]

        with self.supervise() as session:
            worker, observations = self.pipes.observer_roundtrip(2, replay)
            self.assertEqual(self.call(session, channel.EVENTS[0], {}), {"allow": True})
            with self.assertRaises(channel.lease.Rejected):
                self.call(session, channel.EVENTS[1], {})
            self.worker_done(worker, observations, 2)
            self.assertEqual(session.index, 1)
            self.assertEqual(len(list(self.cfg.run_directory.glob("supervision-*.json"))), 1)

    def test_wrong_signer_cannot_approve_even_with_valid_signature(self):
        other = self.directory / "other"
        self.identity(other)
        observer = channel.Observer(RUN, other, lambda *_args: {"approved": True})
        with self.supervise() as session:
            worker, observations = self.pipes.observer_roundtrip(1, observer.respond)
            with self.assertRaises(channel.lease.Rejected):
                self.call(session, channel.EVENTS[0], {})
            self.worker_done(worker, observations, 1)


class WatchdogTest(unittest.TestCase):
    def descriptors(self):
        result = [fd for _ in range(3) for fd in os.pipe()]
        for fd in result:
            self.addCleanup(os.close, fd)
        return result

    def test_missed_heartbeat_notifies_once_without_sending_a_signal(self):
        incoming, _write, control, _lifetime, _read, output = self.descriptors()
        notifications = []
        status = channel.watch(incoming, control, output, lambda: notifications.append("lost"), heartbeat=0.01)
        self.assertEqual(status, 1)
        self.assertEqual(notifications, ["lost"])

    def test_bad_or_unsolicited_frame_fails_closed_without_signals(self):
        for data, credited in ((b"not json\n", True), (channel.encode({"response": {}, "signature": "fake"}), False)):
            with self.subTest(credited=credited):
                incoming, write, control, lifetime, _read, output = self.descriptors()
                if credited:
                    os.write(lifetime, channel.CREDIT)
                os.write(write, data)
                notifications = []
                self.assertEqual(channel.watch(incoming, control, output, lambda: notifications.append("lost")), 1)
                self.assertEqual(notifications, ["lost"])

    def test_ready_parent_exit_descriptor_beats_live_control_pipe(self):
        incoming, _write, control, _lifetime, _read, output = self.descriptors()
        parent, exited = os.pipe()
        self.addCleanup(os.close, parent)
        self.addCleanup(os.close, exited)
        os.write(exited, b"dead")
        notifications = []
        self.assertEqual(channel.watch(incoming, control, output, lambda: notifications.append("lost"), parent=parent), 0)
        self.assertEqual(notifications, [])

    def test_request_order_mismatch_never_writes_to_transport(self):
        incoming, outgoing, _control, _lifetime, _read, _output = self.descriptors()
        if not shutil.which("ssh-keygen"):
            self.skipTest("requires local OpenSSH")
        with tempfile.TemporaryDirectory() as scratch:
            key = Path(scratch) / "key"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)],
                           timeout=5, check=True, capture_output=True)
            supervisor = channel.Supervision(None, key.with_suffix(".pub").read_text().strip(), incoming, outgoing)
            with self.assertRaises(channel.lease.Rejected):
                supervisor(channel.EVENTS[1], {}, time.monotonic() + 5, lambda: False)
            with self.assertRaises(TimeoutError):
                channel.Reader(incoming).read(time.monotonic() + 0.01)


if __name__ == "__main__":
    unittest.main()
