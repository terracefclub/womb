"""Bounded signed review and witness exchange over an operator-pinned SSH session."""

import json
import os
import secrets
import select
import signal
import subprocess
import sys
import threading
import time

if __name__ == "__main__":
    # The watchdog needs only the standard library and its inherited pipes.
    def require(condition, message):
        if not condition:
            raise ValueError(message)
else:
    import rehearsal_lease as lease
    import rehearsal_pair_review as review
    import rehearsal_pair_writer as writer
    import rehearsal_production_pair as pair
    from rehearsal_production_pair import require

NAMESPACE = "terrace-pair-witness-v1"
LIMIT = 10 * 1024 * 1024
EVENTS = (
    "storage-foundation",
    "storage-original",
    "prepare-pair",
    "inspect",
    "pair-foundation",
    "pair-original",
    "check-before-retire",
    "pair-replacement",
    "check-before-restore",
)
PING = b"tick\n"
READY = b"ready\n"
CREDIT = b"?"
HEARTBEAT_SECONDS = 60


def encode(value):
    line = json.dumps(value, separators=(",", ":"), sort_keys=True, allow_nan=False).encode() + b"\n"
    require(len(line) <= LIMIT, "oversized supervision frame")
    return line


class ParentClosed(Exception):
    """The controller closed its dedicated lifetime pipe."""


def send(fd, data, deadline, *, control=None, parent=None):
    remaining = memoryview(data)
    blocking = os.get_blocking(fd)
    if blocking:
        os.set_blocking(fd, False)
    try:
        while remaining:
            left = deadline - time.monotonic()
            require(left > 0, "supervision send deadline")
            watched = [item for item in (control, parent) if item is not None]
            closed, writable, _ = select.select(watched, [fd], [], left)
            if parent in closed:
                raise ParentClosed
            if control in closed:
                require(not os.read(control, 4096), "unexpected credit while forwarding a response")
                raise ParentClosed
            require(writable, "supervision send deadline")
            try:
                sent = os.write(fd, remaining[:4096])
            except BlockingIOError:
                continue
            require(sent > 0, "supervision channel closed")
            remaining = remaining[sent:]
    finally:
        if blocking:
            os.set_blocking(fd, True)


class Reader:
    def __init__(self, fd):
        self.fd = fd
        self.pending = bytearray()

    def read(self, deadline):
        while True:
            if b"\n" in self.pending:
                data, _, more = self.pending.partition(b"\n")
                self.pending = more
                require(0 < len(data) < LIMIT, "invalid supervision frame")
                return bytes(data) + b"\n"
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                raise TimeoutError
            data = os.read(self.fd, 65536)
            if not data:
                raise EOFError
            self.pending.extend(data)
            require(len(self.pending) <= LIMIT + 65536, "excess supervision data")


def attestation(request, response):
    return encode({"schema": 1, "request": pair.digest(request), "response": pair.digest(response)})


def watch(incoming, control, output, notify, *, heartbeat=HEARTBEAT_SECONDS, parent=None):
    """Relay one response per controller credit while independently monitoring liveness."""
    reader = Reader(incoming)
    due = time.monotonic() + heartbeat
    credited = False
    descriptors = [control] if parent is None else [control, parent]

    def take_credit():
        ready, _, _ = select.select(descriptors, [], [], 0)
        if parent in ready:
            raise ParentClosed
        if control in ready:
            command = os.read(control, 4096)
            if not command:
                raise ParentClosed
            require(command == CREDIT and not credited, "unexpected controller credit")
            return True
        return credited

    try:
        while True:
            credited = take_credit()
            require(time.monotonic() < due, "observer heartbeat lost")
            try:
                data = reader.read(min(due, time.monotonic() + 0.25))
            except TimeoutError:
                continue
            if data == PING:
                due = time.monotonic() + heartbeat
                continue
            # The credit may have arrived while waiting on the observer, before
            # a fast response came back through the other pipe.
            credited = take_credit()
            require(credited, "observer sent an unsolicited response")
            parsed = json.loads(data)
            require(type(parsed) is dict and set(parsed) == {"response", "signature"}, "observer frame rejected")
            send(output, data, min(due, time.monotonic() + 10), control=control, parent=parent)
            credited = False
    except ParentClosed:
        return 0
    except Exception:
        # Prefer orderly shutdown if lifetime EOF raced with observer EOF.
        ready, _, _ = select.select(descriptors, [], [], 0)
        if parent in ready or (control in ready and not os.read(control, 4096)):
            return 0
        notify()
        return 1


def watchdog_entry(incoming, control, output, controller, pidfd):
    def notify():
        try:
            if pidfd >= 0:
                signal.pidfd_send_signal(pidfd, signal.SIGTERM)
            elif os.getppid() == controller:
                # The portable path supports offline tests. Linux requires a pidfd.
                os.kill(controller, signal.SIGTERM)
        except ProcessLookupError:
            pass

    parent = pidfd if pidfd >= 0 else None
    try:
        send(output, READY, time.monotonic() + 3, control=control, parent=parent)
    except ParentClosed:
        return 0
    return watch(incoming, control, output, notify, parent=parent)


class Supervision:
    """A disconnected or stalled observer interrupts the owned foreground session once."""

    def __init__(self, cfg, approver, incoming=0, outgoing=1):
        self.cfg = cfg
        self.approver = writer.approval_key(approver)
        self.incoming = incoming
        self.outgoing = outgoing
        self.index = 0
        self.process = None
        self.control = None
        self.reader = None

    def __enter__(self):
        require(self.process is None and threading.current_thread() is threading.main_thread()
                and threading.active_count() == 1, "observer process requires a single-threaded controller")
        child_descriptors = []
        pidfd = -1
        try:
            child_input = os.dup(self.incoming)
            child_descriptors.append(child_input)
            control_read, self.control = os.pipe()
            child_descriptors.append(control_read)
            result_read, result_write = os.pipe()
            self.reader = Reader(result_read)
            child_descriptors.append(result_write)
            if sys.platform == "linux":
                require(hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"),
                        "Linux observer supervision requires pidfd support")
                pidfd = os.pidfd_open(os.getpid())
                child_descriptors.append(pidfd)
            command = [
                self.cfg.python, "-E", "-s", "-B", os.path.realpath(__file__), "--watchdog",
                str(child_input), str(control_read), str(result_write), str(os.getpid()), str(pidfd),
            ]
            self.process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, close_fds=True, pass_fds=tuple(child_descriptors),
                                            env=self.cfg.child_env(), cwd=self.cfg.run_directory)
        except BaseException:
            self.__exit__()
            raise
        finally:
            for fd in child_descriptors:
                os.close(fd)
        try:
            require(self.reader.read(time.monotonic() + 5) == READY, "observer process startup rejected")
        except (EOFError, TimeoutError):
            self.__exit__()
            raise pair.Refused("observer process did not become ready") from None
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *_):
        if self.control is not None:
            os.close(self.control)
            self.control = None
        try:
            if self.process is not None:
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=2)
        finally:
            if self.reader is not None:
                os.close(self.reader.fd)
                self.reader = None

    def __call__(self, event, body, deadline, interrupted):
        require(self.index < len(EVENTS) and event == EVENTS[self.index], "out of order supervision request")
        require(self.control is not None and self.reader is not None, "observer process is not running")
        if interrupted() or self.process.poll() is not None:
            raise InterruptedError
        deadline -= 3
        request = {
            "schema": 1,
            "event": event,
            "scope": self.cfg.run,
            "nonce": secrets.token_hex(32),
            "expires": int(time.time() + deadline - time.monotonic()),
            "body": body,
        }
        raw = encode(request)
        send(self.control, CREDIT, min(deadline, time.monotonic() + 1))
        send(self.outgoing, raw, min(deadline, time.monotonic() + 10))
        while True:
            if interrupted() or self.process.poll() is not None:
                raise InterruptedError
            require(time.monotonic() < deadline, "independent review timed out")
            try:
                result = lease.parse_json(self.reader.read(min(deadline, time.monotonic() + 0.25)))
                break
            except TimeoutError:
                continue
            except EOFError:
                raise InterruptedError from None
        require(
            type(result) is dict and set(result) == {"response", "signature"} and type(result["response"]) is dict
            and type(result["signature"]) is str and 1 <= len(result["signature"]) <= 4096,
            "observer response rejected",
        )
        message = attestation(request, result["response"])
        signature = self.cfg.run_directory / f"supervision-{event}.sig"
        with os.fdopen(os.open(signature, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(result["signature"].encode("ascii"))
        writer.verify_signature(self.cfg, self.approver, signature, NAMESPACE, message, deadline)
        if interrupted() or self.process.poll() is not None:
            raise InterruptedError
        lease.write_private(signature.with_suffix(".json"), lease.parse_json(message))
        self.index += 1
        return result["response"]


class Observer:
    """Run on the independent reader. A rejected event closes the channel."""

    def __init__(self, scope, key, dispatch):
        self.scope = scope
        self.key = key
        self.dispatch = dispatch
        self.index = 0
        self.nonces = set()

    def respond(self, request):
        require(
            type(request) is dict
            and set(request) == {"schema", "event", "scope", "nonce", "expires", "body"}
            and type(request["schema"]) is int
            and request["schema"] == 1
            and request["scope"] == self.scope
            and pair.is_digest(request["nonce"])
            and request["nonce"] not in self.nonces
            and type(request["body"]) is dict
            and self.index < len(EVENTS)
            and request["event"] == EVENTS[self.index]
            and type(request["expires"]) is int,
            "unrecognized or replayed observer request",
        )
        seconds = request["expires"] - time.time()
        require(0 < seconds <= 1600, "review lifetime rejected")
        deadline = time.monotonic() + seconds - 1
        result = self.dispatch(request["event"], request["body"], deadline - 2)
        require(type(result) is dict, "invalid supervision response")
        signature = review.sign(self.key, NAMESPACE, attestation(request, result), deadline)
        self.nonces.add(request["nonce"])
        self.index += 1
        return {"response": result, "signature": signature}


if __name__ == "__main__":
    if len(sys.argv) == 7 and sys.argv[1] == "--watchdog":
        try:
            raise SystemExit(watchdog_entry(*map(int, sys.argv[2:])))
        except (OSError, ValueError):
            raise SystemExit(1) from None
    raise SystemExit(2)
