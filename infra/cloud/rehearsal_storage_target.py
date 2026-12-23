"""Give one rehearsal a restricted SFTP repository on a disposable stock host, then purge it.

The endpoint comes from the storage lease or from a builder-local stock guest.
Private keys stay in the run directory. The rehearsal gets one private file that
names the app account, which is what `nix-migration-rehearsal --offsiteStore` reads.
"""

import os
from pathlib import Path
import re
import signal
import subprocess
import time

import rehearsal_lease as lease
import rehearsal_production_pair as pair
from rehearsal_pair_sftp_host import ReadOnlyIdentity, ROLES, SftpHost, WriterIdentity, pin_bytes, pinned_ssh_execute

LOOPBACK = "127.0.0.1"
# QEMU user networking gives every guest the builder's loopback at this address.
GUEST_GATEWAY = "10.0.2.2"
TARGET = "offsite-store.json"
LOG = "rehearsal.log"
SNAPSHOT = re.compile(r"[0-9a-f]{64}")
# The rehearsal stops its guests and purges their disks after a signal.
STOP_SECONDS = 180


class RehearsalTarget:
    """Same prepare and purge contract as SftpHost, with run-scoped keys and a target file."""

    def __init__(self, endpoint, directory, *, port=22, execute=pinned_ssh_execute, now=time.time):
        self.endpoint = endpoint
        self.directory = lease.private_directory(Path(directory))
        pair.require(type(port) is int and (port == 22 or endpoint.host == LOOPBACK),
                     "only a builder-local endpoint may use another port")
        self.port = port
        self.keys = {(role, use): self.directory / f"{role}-{use}" for role in ROLES for use in ("writer", "reader")}
        self.path = self.directory / TARGET
        self.known_hosts = self.directory / "reader-known-hosts"
        pair.require(not any(os.path.lexists(path) for path in (*self.keys.values(), self.path, self.known_hosts)),
                     "rehearsal target needs a fresh run directory")
        for path in self.keys.values():
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", path.name, "-f", str(path)],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=10, check=True)
        writers, readers = (tuple(kind(role, self.keys[role, use].with_suffix(".pub").read_bytes()) for role in ROLES)
                            for kind, use in ((WriterIdentity, "writer"), (ReadOnlyIdentity, "reader")))
        self.sftp = SftpHost(endpoint, writers, readers, execute, now=now)
        self.user = f"tr-app-w-{endpoint.run[:8]}"

    def prepare(self, call):
        try:
            return self._prepare(call)
        except BaseException:
            # Without a witness there is no purge, so the keys go now. The host is destroyed with its lease.
            self.discard_keys()
            raise

    def _prepare(self, call):
        witness = self.sftp.prepare(call)
        host, kind, key = pin_bytes(self.endpoint).decode("ascii").split()
        pair.require(host == self.endpoint.host, "storage pin names another host")
        name = host if self.port == 22 else f"[{host}]:{self.port}"
        with os.fdopen(os.open(self.known_hosts, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            stream.write(f"{name} {kind} {key}\n")
        lease.write_private(self.path, {
            "host": GUEST_GATEWAY if host == LOOPBACK else host, "port": self.port, "user": self.user,
            "repository": "repository/app", "hostKey": f"{kind} {key}", "identityFile": str(self.keys["app", "writer"]),
        })
        return witness

    def snapshots(self):
        """Count snapshots through the read-only account, independently of the rehearsal."""
        result = subprocess.run(
            ["sftp", "-F", "/dev/null", "-q", "-b", "-", "-P", str(self.port), "-i", str(self.keys["app", "reader"]),
             "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oIdentityAgent=none", "-oStrictHostKeyChecking=yes",
             f"-oUserKnownHostsFile={self.known_hosts}", "-oGlobalKnownHostsFile=/dev/null", "-oConnectTimeout=10",
             f"{self.user}@{self.endpoint.host}"],
            input=b"@ls -1 /repository/app/config\n@ls -1 /repository/app/snapshots\n",
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60, check=True)
        names = [line.strip().rsplit("/", 1)[-1] for line in result.stdout.decode("ascii").splitlines()]
        return sum(SNAPSHOT.fullmatch(name) is not None for name in names)

    def purge(self, call, witness, *, synthetic_only):
        try:
            return self.sftp.purge(call, witness, synthetic_only=synthetic_only)
        finally:
            self.discard_keys()

    def discard_keys(self):
        for path in (self.path, *self.keys.values()):
            path.unlink(missing_ok=True)


def run_rehearsal(argv, directory, deadline, interrupted, *, environment=None, stop_seconds=STOP_SECONDS):
    """Run the rehearsal with a private log. On interruption, give it time to purge its own guests."""
    log = Path(directory) / LOG
    with os.fdopen(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                                   env=environment, start_new_session=True)
        try:
            while process.poll() is None:
                if interrupted():
                    raise InterruptedError
                pair.require(time.monotonic() < deadline, "rehearsal deadline reached")
                time.sleep(0.5)
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
                try:
                    process.wait(timeout=stop_seconds)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=10)
    pair.require(process.returncode == 0, "rehearsal failed; see its private log")
    return log


def exercise(target, argv, directory, deadline, interrupted, facts, *, environment=None):
    """Run the rehearsal against a prepared target and read the result back independently."""
    log = run_rehearsal([*argv, "--offsiteStore", str(target.path)], directory, deadline, interrupted,
                        environment=environment)
    match = re.search(r"^Nix migration rehearsal complete: ([0-9]+) steps passed,", log.read_text(), re.MULTILINE)
    pair.require(match is not None, "rehearsal reported no completed steps")
    facts["steps"] = int(match[1])
    facts["snapshotsReadBack"] = target.snapshots()
    # Held official, candidate, safety and final snapshots; retention removes the unheld ones.
    pair.require(facts["snapshotsReadBack"] >= 2, "off-site repository has no rehearsal snapshots")
