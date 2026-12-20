"""Plan and supervise a run-scoped, restricted SFTP endpoint on stock Debian."""

from dataclasses import dataclass
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import subprocess
import tempfile
import time

import rehearsal_production_pair as pair
import rehearsal_lease as lease
from rehearsal_pair_install import public_key

ROLES = ("app", "relay")
MAX_SECONDS = 180

REMOTE_HELPER = Path(__file__).with_name("rehearsal_pair_sftp_guest.py").read_text()


@dataclass(frozen=True)
class ReadOnlyIdentity:
    role: str
    public_key: bytes


@dataclass(frozen=True)
class WriterIdentity:
    role: str
    public_key: bytes


@dataclass(frozen=True)
class HostWitness:
    run: str
    host: str
    host_key_sha256: str
    roles: tuple[str, str]
    paths: tuple[str, str]
    verified_at: int
    purged: bool


def plan(endpoint, writer_identities, reader_identities):
    """Return the exact root-owned chroot layout, after checking endpoint scope."""
    pair.require(type(endpoint.run) is str and re.fullmatch(r"[a-f0-9]{32}", endpoint.run) is not None
                 and type(endpoint.host) is str and re.fullmatch(r"[A-Za-z0-9.-]{1,253}", endpoint.host) is not None
                 and type(endpoint.expires_at) is int and endpoint.expires_at > int(time.time())
                 and os.path.isabs(str(endpoint.admin_identity))
                 and isinstance(endpoint.known_hosts, (bytes, str, Path)), "SFTP endpoint authority rejected")
    known_hosts = pin_bytes(endpoint)
    fields = known_hosts.split()
    pair.require(len(fields) == 3 and len(known_hosts.splitlines()) == 1 and fields[0] == endpoint.host.encode("ascii"),
                 "SFTP stock host pin does not name endpoint")
    public_key(b" ".join(fields[1:]))
    key = Path(endpoint.admin_identity)
    info = key.lstat()
    pair.require(key.is_absolute() and stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                 and info.st_mode & 0o077 == 0, "stock SSH identity file rejected")
    writers, readers = tuple(writer_identities), tuple(reader_identities)
    pair.require(len(writers) == len(readers) == 2 and tuple(x.role for x in writers) == ROLES
                 and tuple(x.role for x in readers) == ROLES
                 and all(type(x.public_key) is bytes and len(x.public_key) <= 8192
                         and re.fullmatch(rb"ssh-ed25519 [A-Za-z0-9+/=]+(?: [^\r\n]*)?", x.public_key.strip())
                         for x in (*writers, *readers)), "SFTP role identities rejected")
    fingerprints = {public_key(identity.public_key) for identity in (*writers, *readers)}
    pair.require(len(fingerprints) == 4, "all role credentials must be distinct")

    def encode(key):
        return base64.b64encode(b" ".join(key.public_key.split()[:2])).decode("ascii")

    users = tuple(f"tr-{role}-w-{endpoint.run[:8]}" for role in ROLES)
    paths = tuple(f"/srv/terrace-pair/{endpoint.run}/repository/{role}" for role in ROLES)
    return {"schema": 1, "run": endpoint.run, "users": users, "paths": paths,
            "writerKeys": [encode(x) for x in writers],
            "readerKeys": [encode(x) for x in readers],
            "chroot": "/srv/terrace-pair/" + endpoint.run,
            "expiry": endpoint.expires_at}


class SftpHost:
    """Use a caller-provided bounded pinned-SSH executor; never opens a socket itself.

    `execute(endpoint, operation, payload, timeout, interrupted)` must authenticate
    with endpoint.admin_identity and endpoint.known_hosts, return parsed JSON from
    the host helper, and terminate its process group on timeout/cancellation.
    """

    def __init__(self, endpoint, writer_identities, reader_identities, execute, *, now=time.time):
        self.endpoint, self.writers, self.readers, self.execute, self.now = endpoint, tuple(writer_identities), tuple(reader_identities), execute, now

    def _call(self, call):
        pair.require(call.plan.run == self.endpoint.run and call.plan.expires_at <= self.endpoint.expires_at
                     and call.plan.expires_at > int(self.now()) and not call.interrupted(),
                     "SFTP endpoint lease or workflow scope rejected")
        return min(MAX_SECONDS, call.deadline - call.monotonic())

    def prepare(self, call):
        timeout = self._call(call)
        pair.require(timeout >= 1, "SFTP host preparation deadline reached")
        spec = plan(self.endpoint, self.writers, self.readers)
        pin = pin_bytes(self.endpoint)
        result = self.execute(self.endpoint, "prepare", spec, timeout, call.interrupted)
        pair.require(pin == pin_bytes(self.endpoint), "storage host pin changed during setup")
        pair.require(type(result) is dict and result == {"run": spec["run"], "host": self.endpoint.host,
                     "roles": list(ROLES), "paths": list(spec["paths"]), "writerKeys": True, "readerKeys": True,
                     "chrooted": True, "verified": True}, "SFTP host safety witness rejected")
        return HostWitness(spec["run"], self.endpoint.host, hashlib.sha256(pin).hexdigest(), ROLES, spec["paths"], int(self.now()), False)

    def purge(self, call, witness, *, synthetic_only):
        timeout = self._call(call)
        pair.require(synthetic_only is True and type(witness) is HostWitness and not witness.purged
                     and witness.run == call.plan.run and witness.host == self.endpoint.host
                     and witness.roles == ROLES and witness.paths == plan(self.endpoint, self.writers, self.readers)["paths"]
                     and timeout >= 1, "SFTP purge needs matching synthetic-only witness")
        spec = plan(self.endpoint, self.writers, self.readers)
        pair.require(witness.host_key_sha256 == hashlib.sha256(pin_bytes(self.endpoint)).hexdigest(),
                     "storage host pin changed")
        result = self.execute(self.endpoint, "purge", {"spec": spec, "syntheticOnly": True},
                              timeout, call.interrupted)
        pair.require(type(result) is dict and result == {"run": witness.run, "removed": True,
                     "absent": True, "usersRemoved": True, "sshdConfigRemoved": True},
                     "SFTP purge absence witness rejected")
        return HostWitness(witness.run, witness.host, witness.host_key_sha256, witness.roles,
                           witness.paths, int(self.now()), True)


def pin_bytes(endpoint):
    pin = endpoint.known_hosts
    if isinstance(pin, Path):
        return lease.read_private(pin, 4096)
    return pin.encode("ascii") if isinstance(pin, str) else pin


def pinned_ssh_execute(endpoint, operation, payload, timeout, interrupted):
    return _ssh_execute(endpoint, operation, payload, timeout, interrupted)


def _ssh_execute(endpoint, operation, payload, timeout, interrupted, *, port=22):
    """Execute fixed helper over strict pinned stock SSH; payload has public keys only."""
    if operation not in ("prepare", "purge") or not 1 <= timeout <= MAX_SECONDS:
        raise pair.Refused("SFTP host operation rejected")
    known_hosts = pin_bytes(endpoint)
    if port != 22:
        pair.require(endpoint.host == "127.0.0.1" and 1024 <= port <= 65535, "only test loopback may change port")
        known_hosts = known_hosts.replace(b"127.0.0.1 ", f"[127.0.0.1]:{port} ".encode(), 1)
    if not known_hosts or b"\n" not in known_hosts:
        raise pair.Refused("stock SSH pin missing")
    request = {"operation": operation, "run": endpoint.run, "host": endpoint.host}
    if operation == "prepare": request["spec"] = payload
    else: request.update(payload)
    raw = json.dumps(request, sort_keys=True, separators=(",", ":")).encode()
    command = f"timeout --kill-after=3 {max(1, int(timeout) - 5)} python3 -I -c " + shlex.quote(REMOTE_HELPER)
    with tempfile.TemporaryDirectory(prefix="pair-host-") as temp:
        os.chmod(temp, 0o700)
        kh = Path(temp) / "known_hosts"; kh.write_bytes(known_hosts); kh.chmod(0o600)
        argv = ["ssh", "-F", "/dev/null", "-oIdentityAgent=none", "-i", str(endpoint.admin_identity), "-p", str(port), "-oBatchMode=yes",
                "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes", f"-oUserKnownHostsFile={kh}",
                "-oGlobalKnownHostsFile=/dev/null", "-oConnectTimeout=10", "-oClearAllForwardings=yes",
                "--", "root@" + endpoint.host, command]
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL,
                                env={"PATH": os.environ["PATH"], "HOME": temp, "LC_ALL": "C"},
                                start_new_session=True)
        try:
            proc.stdin.write(raw); proc.stdin.close()
            deadline = time.monotonic() + timeout
            while proc.poll() is None:
                if interrupted(): raise InterruptedError
                if time.monotonic() >= deadline: raise TimeoutError("SFTP host command deadline")
                time.sleep(.05)
            output = proc.stdout.read(65537)
            if proc.returncode or len(output) > 65536:
                fault = pair.Refused("stock SSH host helper failed")
                fault.status = proc.returncode
                if proc.returncode == 1 and len(output) < 512:
                    try:
                        details = json.loads(output)
                        lines = details.get("failedLines")
                        status = details.get("commandStatus")
                        if type(lines) is list and len(lines)<=8 and all(type(n) is int and 0<n<512 for n in lines):
                            fault.guest_lines = lines
                            if type(status) is int and 0 < status < 256:
                                fault.command_status = status
                    except (ValueError, AttributeError):
                        pass
                raise fault
            value = json.loads(output)
            if type(value) is not dict: raise pair.Refused("stock SSH witness malformed")
            return value
        except BaseException:
            try: os.killpg(proc.pid, signal.SIGTERM); proc.wait(timeout=1)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try: os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                proc.wait()
            raise
        finally:
            if proc.stdin and not proc.stdin.closed: proc.stdin.close()
            proc.stdout.close()
