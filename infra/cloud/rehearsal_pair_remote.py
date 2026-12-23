"""One pinned SSH session with independent signing, review and reader liveness."""

from dataclasses import asdict
import os
from pathlib import Path
import shlex
import subprocess
import threading
import time

import rehearsal_lease as lease
import rehearsal_pair_channel as channel
from rehearsal_pair_observer import storage_document
from rehearsal_pair_writer import approval_key
from rehearsal_production_pair import require


def connect(argv, operator, prepared, log, *, note=lambda event: None):
    """Run a pre-approved Linux command over a binary SSH pipe and join it even on observer failure."""
    plan = operator.storage
    observer = channel.Observer(plan.run, operator.key, operator.dispatch)
    request = {
        "placement": asdict(operator.placement),
        "storage": storage_document(operator.inputs, operator.warm, plan, operator.credential, operator.approver),
        "reader_keys": {
            k: approval_key(v.with_suffix(".pub").read_text().strip()) for k, v in operator.readers.items()
        },
        "prepared": prepared,
    }
    final = converse(argv, request, observer, plan.expires_at, log, note=note)
    require(
        final["storageRun"] == plan.run
        and final["run"] == plan.pair_run
        and (final["status"] != "passed" or observer.index == len(channel.EVENTS)),
        "incomplete or unbound live result",
    )
    return final


def converse(argv, request, observer, expires_at, log, *, note=lambda event: None):
    """Send one request, answer its signed reviews and return the final frame."""
    end = time.monotonic() + max(0, expires_at - time.time()) + 1000
    with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as errors:
        process = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, bufsize=0, start_new_session=True
        )
        lock = threading.Lock()
        stopped = threading.Event()
        fault = threading.Event()

        def write(data):
            with lock:
                channel.send(process.stdin.fileno(), data, min(end, time.monotonic() + 12))

        def keep_alive():
            while not stopped.wait(10):
                try:
                    write(channel.PING)
                except Exception:
                    fault.set()
                    return

        sender = threading.Thread(target=keep_alive, daemon=True)
        started = False
        final = None
        try:
            os.set_blocking(process.stdin.fileno(), False)
            write(channel.encode(request))
            sender.start()
            started = True
            reader = channel.Reader(process.stdout.fileno())
            while True:
                require(time.monotonic() < end, "independent controller heartbeat failed")
                try:
                    data = reader.read(min(end, time.monotonic() + 20))
                except TimeoutError:
                    require(not fault.is_set(), "independent controller heartbeat failed")
                    continue
                frame = lease.parse_json(data)
                if set(frame) == {"final"}:
                    final = frame["final"]
                    break
                response = observer.respond(frame)
                write(channel.encode(response))
                note(frame["event"])
        finally:
            stopped.set()
            if started:
                sender.join(14)
            # EOF cancels further work. The Linux controller retains its cleanup window.
            process.stdin.close()
            if final is None:
                # Let the Linux controller finish cleanup even if we refused a request.
                def discard():
                    try:
                        while process.stdout.read(65536):
                            pass
                    except OSError:
                        pass

                drain = threading.Thread(target=discard, daemon=True)
                drain.start()
            try:
                process.wait(timeout=max(10, min(1800, end - time.monotonic())))
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
            finally:
                process.stdout.close()
                if final is None:
                    drain.join(2)
        require(process.returncode == 0, "remote execution failed")
        return final


def ssh_command(host, identity, source, root, python, digest, lock, known_hosts):
    for path in (source, root, python, lock):
        require(Path(path).is_absolute() and ".." not in Path(path).parts, "absolute remote path required")
    require(
        host and not host.startswith("-") and all(c.isalnum() or c in "-.:@_" for c in host),
        "invalid operator SSH target",
    )
    # The command may acquire the shared build lock for the final materialization. Pass no credentials in argv.
    command = [
        str(python),
        "-B",
        "-u",
        str(Path(source) / "infra/cloud/rehearsal_pair_run.py"),
        "execute",
        str(root),
        digest,
        "--lock",
        str(lock),
    ]
    return [
        "ssh",
        "-T",
        "-F",
        "/dev/null",
        "-oGlobalKnownHostsFile=/dev/null",
        "-oUserKnownHostsFile=" + str(known_hosts),
        "-oUpdateHostKeys=no",
        "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes",
        "-oIdentitiesOnly=yes",
        "-oClearAllForwardings=yes",
        "-oServerAliveInterval=15",
        "-oServerAliveCountMax=3",
        "-oConnectTimeout=10",
        "-i",
        str(identity),
        "--",
        host,
        shlex.join(command),
    ]
