"""Initialize and bind the paired role-specific Restic repositories over pinned SFTP."""

from dataclasses import dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time

import rehearsal_lease as lease
import rehearsal_production_pair as pair

ROLES = lease.ROLES
RECEIPT = "production-pair-repositories-initialized.json"
BINDING = "production-pair-repositories-bound.json"
CONFIG_LIMIT = 4096
MAX_SECONDS = 600


@dataclass(frozen=True)
class RoleCredential:
    """Private per-role SFTP writer inputs; the public endpoint supplies the only host authority."""

    role: str
    username: str
    storage_run: str
    storage_host: str
    identity: Path
    password_file: Path
    known_hosts: Path
    repository: str


def _private_file(path, *, maximum):
    path = Path(path)
    info = path.lstat()
    pair.require(path.is_absolute() and path == path.resolve() and stat.S_ISREG(info.st_mode)
                 and info.st_uid == os.geteuid() and info.st_nlink == 1 and info.st_mode & 0o077 == 0
                 and 0 < info.st_size <= maximum, "repository credential file rejected")
    return path


class PairRepository:
    """Bound repository setup plus snapshot-time config authentication.

    `runner` must implement `Call.run_child`'s bounded `run` protocol. Restic
    and OpenSSH receive argument vectors, strict host-key options and a private
    environment; no user-controlled string is evaluated by a shell.
    """

    def __init__(self, endpoint, credentials, runner, restic, *, sftp="sftp", now=time.time):
        self.endpoint = endpoint
        self.credentials = tuple(credentials)
        self.runner = runner
        self.restic = Path(restic)
        self.sftp = sftp
        self.now = now
        self.pair_run = None
        self.storage_directory = None
        pair.require(type(endpoint.run) is str and re.fullmatch(r"[a-f0-9]{32}", endpoint.run) is not None
                     and type(endpoint.host) is str and re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}", endpoint.host) is not None
                     and type(endpoint.expires_at) is int and endpoint.expires_at > int(now()),
                     "storage endpoint authority rejected")
        pair.require(len(self.credentials) == 2 and tuple(c.role for c in self.credentials) == ROLES,
                     "repository requires ordered app and relay credentials")
        self.pin = _private_file(endpoint.known_hosts, maximum=4096)
        pin = lease.read_private(self.pin, 4096)
        fields = pin.decode("ascii", errors="strict").split()
        pair.require(len(fields) == 3 and fields[0] == endpoint.host and fields[1] == "ssh-ed25519",
                     "storage host key pin rejected")
        self.pin_sha256 = hashlib.sha256(pin).hexdigest()
        self.fingerprints = set()
        self.password_fingerprints = set()
        for credential in self.credentials:
            self._check_credential(credential)
        pair.require(len(self.fingerprints) == 2, "role SFTP identities must be distinct")
        pair.require(len(self.password_fingerprints) == 2, "role Restic passwords must be distinct")

    def _check_credential(self, credential):
        pair.require(type(credential) is RoleCredential
                     and credential.storage_run == self.endpoint.run and credential.storage_host == self.endpoint.host
                     and credential.username == f"tr-{credential.role}-w-{self.endpoint.run[:8]}"
                     and credential.repository == f"repository/{credential.role}"
                     and credential.role in ROLES, "role repository scope rejected")
        identity = _private_file(credential.identity, maximum=16384)
        password = _private_file(credential.password_file, maximum=4096)
        known = _private_file(credential.known_hosts, maximum=4096)
        pin = lease.read_private(known, 4096)
        pair.require(pin == lease.read_private(self.pin, 4096), "role host pin differs from storage endpoint")
        key = lease.read_private(identity, 16384)
        pair.require(b"PRIVATE KEY" in key and b"\n" in key, "role SSH private identity rejected")
        self.fingerprints.add(hashlib.sha256(key).hexdigest())
        password_bytes = lease.read_private(password, 4096).strip()
        pair.require(password_bytes, "role Restic password file is empty")
        self.password_fingerprints.add(hashlib.sha256(password_bytes).hexdigest())

    def _scope(self, call, *, initialization=False):
        initialization = initialization or (getattr(call.plan, "run", None) == self.endpoint.run
                                            and hasattr(call.plan, "pair_run"))
        if initialization:
            pair.require(call.plan.run == self.endpoint.run and call.plan.pair_run
                         and call.step == "initialize-storage" and call.directory.name == self.endpoint.run,
                         "storage repository initialization scope rejected")
        else:
            pair.require(isinstance(call, pair.Call) and self.pair_run is not None
                         and call.plan.run == self.pair_run and call.plan.builder_scope and call.plan.storage_scope
                         and call.directory.name == self.pair_run,
                         "repository pair/storage scope rejected")
        pair.require(self.now() < self.endpoint.expires_at and not call.interrupted(),
                     "repository storage lease expired or interrupted")
        pair.require(call.deadline - call.monotonic() > 0, "repository deadline reached")
        return min(MAX_SECONDS, call.deadline - call.monotonic())

    def _uri(self, credential):
        return f"sftp://{credential.username}@{self.endpoint.host}:22/{credential.repository}"

    def _ssh_args(self, credential):
        identity = str(credential.identity)
        pin = str(self.pin)
        values = ["-F", "/dev/null", "-oIdentityAgent=none", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
                  "-oStrictHostKeyChecking=yes", "-oGlobalKnownHostsFile=/dev/null",
                  "-oConnectTimeout=10", "-oClearAllForwardings=yes", "-i", identity,
                  "-oUserKnownHostsFile=" + pin]
        pair.require(all(not any(char.isspace() for char in value) for value in values),
                     "SSH option path contains whitespace")
        return " ".join(values)

    def _env(self, credential, home):
        return {"PATH": os.environ["PATH"], "HOME": str(home),
                "RESTIC_PASSWORD_FILE": str(credential.password_file), "LC_ALL": "C"}

    def _restic(self, call, credential, arguments):
        remaining = self._scope(call)
        with tempfile.TemporaryDirectory(prefix="pair-restic-") as temp:
            os.chmod(temp, 0o700)
            argv = [str(self.restic), "--option", "sftp.args=" + self._ssh_args(credential),
                    "--repo", self._uri(credential), *arguments]
            return call.run_child(self.runner, argv, env=self._env(credential, temp), grace=3)

    def _sftp(self, call, credential, commands):
        self._scope(call)
        with tempfile.TemporaryDirectory(prefix="pair-sftp-") as temp:
            os.chmod(temp, 0o700)
            batch = Path(temp) / "batch"
            batch.write_text("\n".join(commands) + "\n", encoding="ascii")
            batch.chmod(0o600)
            argv = [self.sftp, "-q", "-F", "/dev/null", "-i", str(credential.identity),
                    "-oIdentityAgent=none", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
                    "-oStrictHostKeyChecking=yes", "-oGlobalKnownHostsFile=/dev/null",
                    "-oConnectTimeout=10", "-oClearAllForwardings=yes",
                    "-oUserKnownHostsFile=" + str(self.pin), "-b", str(batch),
                    f"{credential.username}@{self.endpoint.host}"]
            output = call.run_child(self.runner, argv, env={"PATH": os.environ["PATH"], "HOME": temp,
                                    "LC_ALL": "C"}, grace=3)
            return output

    def initialize(self, call):
        self._scope(call, initialization=True)
        lock_path = call.directory / "production-pair-repository-init.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            pair.require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                         and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600,
                         "repository init lock rejected")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self._initialize_locked(call)
        except BlockingIOError:
            raise pair.Refused("repository initialization already active") from None
        finally:
            os.close(fd)

    def _initialize_locked(self, call):
        self._scope(call, initialization=True)
        self.pair_run = call.plan.pair_run
        self.storage_directory = call.directory
        marker = call.directory / RECEIPT
        pair.require(not marker.exists() and not os.path.lexists(marker), "repository initialization was already attempted")
        configs = {}
        for credential in self.credentials:
            self._scope(call, initialization=True)
            # A fresh endpoint must expose an empty, existing role directory. Any entry blocks initialization.
            listing = self._sftp(call, credential, [f"@cd /{credential.repository}", "@ls -1a"])
            names = listing.decode("utf-8", errors="strict").splitlines()
            pair.require(all(name in {".", ".."} for name in names), "Restic role repository is not empty")
            self._restic(call, credential, ["init"])
            config = self._download_config(call, credential)
            # Init is complete only when Restic can open the repository and proves it has no snapshots.
            listed = json.loads(self._restic(call, credential, ["snapshots", "--json"]))
            pair.require(type(listed) is list and not listed, "new Restic role repository is not empty")
            configs[credential.role] = hashlib.sha256(config).hexdigest()
        receipt = {"schema": 1, "pairRun": self.pair_run, "storageRun": self.endpoint.run,
                   "host": self.endpoint.host, "hostPinSha256": self.pin_sha256,
                   "repositoryConfigSha256": configs, "initializedAt": int(self.now())}
        lease.write_private(marker, receipt)
        return dict(configs)

    def _download_config(self, call, credential):
        with tempfile.TemporaryDirectory(prefix="pair-config-") as temp:
            os.chmod(temp, 0o700)
            destination = Path(temp) / "config"
            batch = Path(temp) / "batch"
            batch.write_text(f"get /{credential.repository}/config {destination}\n", encoding="ascii")
            batch.chmod(0o600)
            argv = [self.sftp, "-q", "-F", "/dev/null", "-i", str(credential.identity),
                    "-oIdentityAgent=none", "-oBatchMode=yes", "-oIdentitiesOnly=yes",
                    "-oStrictHostKeyChecking=yes", "-oGlobalKnownHostsFile=/dev/null",
                    "-oConnectTimeout=10", "-oClearAllForwardings=yes", "-oUserKnownHostsFile=" + str(self.pin),
                    "-b", str(batch), f"{credential.username}@{self.endpoint.host}"]
            call.run_child(self.runner, argv, env={"PATH": os.environ["PATH"], "HOME": temp, "LC_ALL": "C"}, grace=3)
            destination.chmod(0o600)
            data = lease.read_private(destination, CONFIG_LIMIT)
            pair.require(data, "Restic encrypted config missing")
            return data

    def repository_config(self, call, host, snapshot_id):
        self._scope(call)
        pair.require(type(host) is pair.Host and host.phase == "original" and host.role in ROLES
                     and type(snapshot_id) is str and pair.is_digest(snapshot_id)
                     and call.step == f"backup-{host.role}", "backup repository config scope rejected")
        receipt = pair.private_json(call.directory, BINDING)
        pair.require(receipt.get("schema") == 1 and receipt.get("pairRun") == call.plan.run
                     and receipt.get("storageRun") == self.endpoint.run
                     and receipt.get("builderScope") == call.plan.builder_scope
                     and receipt.get("storageScope") == call.plan.storage_scope
                     and receipt.get("host") == self.endpoint.host
                     and receipt.get("hostPinSha256") == self.pin_sha256
                     and set(receipt.get("repositoryConfigSha256", {})) == set(ROLES),
                     "repository initialization receipt scope rejected")
        credential = next(item for item in self.credentials if item.role == host.role)
        snapshots = json.loads(self._restic(call, credential, ["snapshots", "--json"]))
        pair.require(type(snapshots) is list and any(item.get("id") == snapshot_id for item in snapshots),
                     "backup snapshot absent from role repository")
        digest = hashlib.sha256(self._download_config(call, credential)).hexdigest()
        pair.require(digest == receipt["repositoryConfigSha256"][host.role],
                     "Restic config changed since role repository initialization")
        return digest

    def verify_configs(self, call):
        """Bind init evidence to the main pair scopes and recheck both raw configs."""
        self._scope(call)
        init = pair.private_json(self.storage_directory, RECEIPT)
        pair.require(init.get("schema") == 1 and init.get("pairRun") == call.plan.run
                     and init.get("storageRun") == self.endpoint.run and init.get("host") == self.endpoint.host
                     and init.get("hostPinSha256") == self.pin_sha256
                     and set(init.get("repositoryConfigSha256", {})) == set(ROLES),
                     "storage repository initialization evidence rejected")
        observed = {}
        for credential in self.credentials:
            digest = hashlib.sha256(self._download_config(call, credential)).hexdigest()
            pair.require(digest == init["repositoryConfigSha256"][credential.role],
                         "role repository config differs from initialization")
            observed[credential.role] = digest
        bound = {"schema": 1, "pairRun": call.plan.run, "storageRun": self.endpoint.run,
                 "builderScope": call.plan.builder_scope, "storageScope": call.plan.storage_scope,
                 "host": self.endpoint.host, "hostPinSha256": self.pin_sha256,
                 "repositoryConfigSha256": observed, "initializedAt": init["initializedAt"]}
        lease.write_private(call.directory / BINDING, bound)
        return dict(observed)
