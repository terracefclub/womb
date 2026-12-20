"""Acquire fresh, pinned SFTP repository copies for the paired Restic reader."""

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import shlex
import signal
import stat
import subprocess
import time
import uuid

import rehearsal_lease as lease
import rehearsal_pair_readback as readback
import rehearsal_pair_reader as reader
from rehearsal_pair_install import public_key
import rehearsal_production_pair as pair

MAX_BYTES = 8 * 1024**3
MAX_ENTRIES = 500_000
MAX_DURATION = 600


@dataclass(frozen=True)
class SftpSource:
    role: str
    host: str
    port: int
    user: str
    repository: str
    known_hosts: bytes
    identity: Path
    manifest: bytes
    escrow: bytes


class SftpPairExport:
    """Trusted adapter; source records and detached evidence are operator supplied."""

    def __init__(self, sources, destination_root, *, storage_run, now=time.time, command="sftp",
                 max_bytes=MAX_BYTES, max_entries=MAX_ENTRIES):
        self.sources = tuple(sources)
        self.root = Path(destination_root)
        self.now = now
        self.command = command
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        lease.expected_names(storage_run)
        self.storage_run = storage_run

    def _remaining(self, call, deadline):
        if call.interrupted():
            raise InterruptedError
        left = min(deadline, call.deadline) - call.monotonic()
        pair.require(left > 0, "SFTP export deadline reached")
        return left

    def _source(self, role):
        matches = [s for s in self.sources if type(s) is SftpSource and s.role == role]
        pair.require(len(matches) == 1, "SFTP source role is missing or duplicated")
        source = matches[0]
        pair.require(re.fullmatch(r"[A-Za-z0-9.-]{1,253}", source.host) is not None
                     and type(source.port) is int and 1 <= source.port <= 65535
                     and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", source.user) is not None
                     and PurePosixPath(source.repository).is_absolute()
                     and all(part not in (".", "..") and not any(c in part for c in "*?[]")
                             for part in PurePosixPath(source.repository).parts[1:])
                     and "\n" not in source.repository and "\r" not in source.repository
                     and self._pinned_host_present(source)
                     and type(source.manifest) is bytes and type(source.escrow) is bytes
                     and 0 < len(source.manifest) <= 1_048_576 and 1 <= len(source.escrow) <= 4096,
                     "SFTP source configuration rejected")
        ident = Path(source.identity)
        st = ident.lstat()
        pair.require(ident.is_absolute() and stat.S_ISREG(st.st_mode) and st.st_nlink == 1
                     and st.st_uid == os.geteuid() and st.st_mode & 0o077 == 0,
                     "SFTP identity file is unsafe")
        return source

    @staticmethod
    def _pinned_host_present(source):
        if type(source.known_hosts) is not bytes or b"PRIVATE KEY" in source.known_hosts:
            return False
        expected = source.host if source.port == 22 else f"[{source.host}]:{source.port}"
        fields = source.known_hosts.split()
        if len(fields) != 3 or len(source.known_hosts.splitlines()) != 1 or fields[0] != expected.encode("ascii"):
            return False
        public_key(b" ".join(fields[1:]))
        return True

    def _run(self, call, argv, batch, deadline):
        p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True,
                             env={"PATH": os.environ["PATH"], "HOME": str(self.root)},
                             umask=0o077)
        try:
            p.stdin.write(batch.encode())
            p.stdin.close()
            while p.poll() is None:
                self._remaining(call, deadline)
                time.sleep(min(.05, self._remaining(call, deadline)))
            pair.require(p.returncode == 0, "pinned SFTP export failed")
        except BaseException:
            try:
                os.killpg(p.pid, signal.SIGTERM); p.wait(timeout=1)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try: os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                p.wait()
            raise
        finally:
            if p.stdin and not p.stdin.closed: p.stdin.close()

    def _tree(self, root, call, deadline):
        total = entries = 0
        for base, dirs, files in os.walk(root, followlinks=False):
            self._remaining(call, deadline)
            entries += len(dirs) + len(files)
            pair.require(entries <= self.max_entries, "SFTP export entry limit exceeded")
            for name in dirs + files:
                path = Path(base) / name
                st = path.lstat()
                pair.require(st.st_uid == os.geteuid() and not st.st_mode & 0o077 and
                             ((stat.S_ISDIR(st.st_mode) and st.st_nlink >= 2) or
                              (stat.S_ISREG(st.st_mode) and st.st_nlink == 1)),
                             "SFTP export contains unsafe file")
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
                    pair.require(total <= self.max_bytes, "SFTP export byte limit exceeded")
        pair.require((root / "config").is_file() and not (root / "config").is_symlink(),
                     "SFTP repository config missing")

    def receive(self, call, snapshots):
        lease.expected_names(call.plan.run)
        pair.require(call.plan.run != self.storage_run and call.step in readback.STEPS, "unexpected SFTP run or step")
        pair.require(tuple(s.host.role for s in snapshots) == lease.ROLES and
                     len(self.sources) == len(lease.ROLES), "SFTP pair scope rejected")
        pair.require(self.root.is_absolute() and lease.private_directory(self.root) == self.root,
                     "SFTP staging root is unsafe")
        deadline = min(call.deadline, call.monotonic() + min(call.timeout_seconds, MAX_DURATION))
        validated = {}
        for snapshot in snapshots:
            source = self._source(snapshot.host.role)
            pair.require(source.user == f"tr-{snapshot.host.role}-w-{self.storage_run[:8]}"
                         and source.repository == f"/repository/{snapshot.host.role}",
                         "SFTP role account or repository path rejected")
            pair.require(hashlib.sha256(source.escrow).hexdigest() == snapshot.escrow_sha256,
                         "detached escrow does not match approved snapshot")
            expected = reader._validate_expected(lease.parse_json(source.manifest))
            pair.require((expected["host"], expected["snapshotId"], expected["configSha256"],
                          expected["escrowSha256"]) ==
                         (snapshot.host.role, snapshot.snapshot_id,
                          snapshot.repository_config_sha256, snapshot.escrow_sha256),
                         "detached source evidence does not bind snapshot")
            validated[snapshot.host.role] = source
        exports = []
        for snapshot in snapshots:
            self._remaining(call, deadline)
            source = validated[snapshot.host.role]
            export_id = uuid.uuid4().hex + uuid.uuid4().hex
            folder = self.root / f"{call.plan.run}-{call.step}-{snapshot.host.role}-{export_id}"
            folder.mkdir(mode=0o700)
            try:
                repo = folder / "repository"
                repo.mkdir(mode=0o700)
                kh, escrow, manifest = (folder / name for name in ("known_hosts", "escrow", "manifest.json"))
                for path, data in ((kh, source.known_hosts), (escrow, source.escrow), (manifest, source.manifest)):
                    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                        stream.write(data)
                target = f"{source.user}@{source.host}"
                opts = ["-F", "/dev/null", "-oIdentityAgent=none", "-oClearAllForwardings=yes", "-i", str(source.identity), "-P", str(source.port), "-oBatchMode=yes",
                        "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes", f"-oUserKnownHostsFile={kh}",
                        "-oGlobalKnownHostsFile=/dev/null", "-oConnectTimeout=10"]
                batch = f"get -R {shlex.quote(source.repository)}/* {shlex.quote(str(repo))}/\n"
                self._run(call, [self.command, *opts, "-b", "-", target], batch, deadline)
                self._tree(repo, call, deadline)
                observed = int(self.now())
                exports.append(readback.RoleExport(call.plan.run, call.step, call.plan.reader_scope,
                    call.plan.builder_scope, export_id, observed, snapshot, repo, escrow, manifest,
                    hashlib.sha256(source.manifest).hexdigest()))
            except BaseException:
                shutil.rmtree(folder)
                for prior in exports:
                    shutil.rmtree(prior.repository.parent)
                raise
        return tuple(exports)
