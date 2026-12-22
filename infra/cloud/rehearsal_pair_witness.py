"""Mac-side pinned Restic read witness and Linux ledger reconciliation."""

from dataclasses import asdict
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import uuid

import rehearsal_lease as lease
import rehearsal_production_pair as pair

ROLES = lease.ROLES
STEPS = ("check-before-retire", "check-before-restore")
MAX_REQUEST = 1_048_576
MAX_EXPORT_SECONDS = 600
STARTED = pair.STARTED

import rehearsal_pair_export as export
import rehearsal_pair_readback as readback
import rehearsal_pair_reader as reader


def _path_file(path, max_bytes):
    path = Path(path)
    info = path.lstat()
    pair.require(path.is_absolute() and path == path.resolve() and stat.S_ISREG(info.st_mode)
                 and info.st_uid == os.geteuid() and info.st_nlink == 1
                 and info.st_mode & 0o077 == 0 and 0 < info.st_size <= max_bytes,
                 "Mac witness credential file rejected")
    return path


def _repository_password(path):
    """Convert an operator's line file to the bytes materialized on the guest."""
    raw = lease.read_private(_path_file(path, 65), 65)
    pair.require(re.fullmatch(rb"[0-9a-f]{64}\n?", raw) is not None,
                 "Mac witness repository password format rejected")
    return raw.removesuffix(b"\n")


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _snapshot_list(snapshots):
    return [asdict(item) for item in snapshots]


def _record(step, status):
    return f"production-pair-reader-{step}-{status}.json"


def make_request(call, snapshots, producer_manifests):
    """Build a JSON-safe authenticated transport object from detached Linux evidence."""
    plan = call.plan
    lease.expected_names(plan.run)
    pair.require(call.step in STEPS and call.directory.name == plan.run and int(time.time()) < plan.expires_at
                 and call.deadline > call.monotonic() and not call.interrupted()
                 and pair.private_json(call.directory, STARTED) == {
                     "run": plan.run, "approvedSha256": plan.approval_sha256()},
                 "Mac witness request call scope rejected")
    pair.require(type(snapshots) is tuple and len(snapshots) == len(ROLES)
                 and tuple(s.host.role for s in snapshots) == ROLES
                 and all(type(s) is pair.Snapshot and type(s.host) is pair.Host for s in snapshots),
                 "Mac witness snapshot pair rejected")
    pair.require(pair.distinct_backups(snapshots) and all(s.host.phase == "original"
                 and s.storage_scope == plan.storage_scope
                 and all(map(pair.is_digest, (s.snapshot_id, s.repository_config_sha256, s.escrow_sha256,
                                              s.state_sha256)))
                 and type(s.last_write_at) is int and type(s.snapshot_at) is int
                 and plan.expires_at - 21600 <= s.last_write_at <= s.snapshot_at <= int(time.time())
                 for s in snapshots), "Mac witness snapshots fall outside the approved pair")
    pair.require(type(producer_manifests) is dict and set(producer_manifests) == set(ROLES),
                 "detached producer manifests missing")
    evidence = []
    for role, snapshot in zip(ROLES, snapshots, strict=True):
        raw = producer_manifests[role]
        pair.require(type(raw) is bytes and 0 < len(raw) <= reader.MAX_EXPECTED,
                     "detached producer manifest size rejected")
        expected = reader._validate_expected(lease.parse_json(raw))
        pair.require((expected["host"], expected["snapshotId"], expected["configSha256"], expected["escrowSha256"])
                     == (role, snapshot.snapshot_id, snapshot.repository_config_sha256, snapshot.escrow_sha256),
                     "detached producer manifest does not bind snapshot")
        evidence.append({"role": role, "manifestB64": base64.b64encode(raw).decode("ascii"),
                         "manifestSha256": hashlib.sha256(raw).hexdigest()})
    request = {"schema": 1, "run": plan.run, "approvalSha256": plan.approval_sha256(),
               "step": call.step, "readerScope": plan.reader_scope, "storageScope": plan.storage_scope,
               "sourceScope": plan.builder_scope, "requestedAt": int(time.time()),
               "snapshots": _snapshot_list(snapshots),
               "producerManifests": evidence}
    pair.require(len(_canonical(request)) <= MAX_REQUEST, "Mac witness request too large")
    return request


def _parse_request(plan, request, *, deadline=None, monotonic=time.monotonic):
    pair.require(type(request) is dict and request.keys() == {
        "schema", "run", "approvalSha256", "step", "readerScope", "storageScope", "sourceScope",
        "requestedAt", "snapshots", "producerManifests"}, "Mac witness request shape rejected")
    pair.require(type(request["schema"]) is int and request["schema"] == 1
                 and request["run"] == plan.run and request["approvalSha256"] == plan.approval_sha256()
                 and request["step"] in STEPS and request["readerScope"] == plan.reader_scope
                 and request["storageScope"] == plan.storage_scope and request["sourceScope"] == plan.builder_scope
                 and type(request["requestedAt"]) is int and request["requestedAt"] >= 1,
                 "Mac witness request scope rejected")
    requested = request["requestedAt"]
    now = time.time()
    # Only the receiving clock may wait for the next whole-second timestamp.
    if requested > now and deadline is not None:
        pair.require(requested == int(now) + 1 and requested < plan.expires_at,
                     "Mac witness request clock too far ahead")
        delay = requested - now
        pair.require(monotonic() + delay < deadline, "Mac witness clock wait exceeds deadline")
        time.sleep(delay)
        pair.require(monotonic() < deadline, "Mac witness clock wait timed out")
    pair.require(requested <= int(time.time()) < plan.expires_at,
                 "Mac witness request outside local time window")
    pair.require(type(request["snapshots"]) is list and len(request["snapshots"]) == len(ROLES)
                 and type(request["producerManifests"]) is list and len(request["producerManifests"]) == len(ROLES),
                 "Mac witness request pair missing")
    snapshots = tuple(pair.Snapshot(**{**row, "host": pair.Host(**row["host"])}) for row in request["snapshots"])
    pair.require(tuple(item.host.role for item in snapshots) == ROLES and pair.distinct_backups(snapshots)
                 and all(item.host.phase == "original" and item.storage_scope == plan.storage_scope
                         and all(map(pair.is_digest, (item.snapshot_id, item.repository_config_sha256,
                                                      item.escrow_sha256, item.state_sha256)))
                         and type(item.last_write_at) is int and type(item.snapshot_at) is int
                         and plan.expires_at - 21600 <= item.last_write_at <= item.snapshot_at <= int(time.time())
                         for item in snapshots),
                 "Mac witness snapshot order or identity rejected")
    expected = {}
    manifests = {}
    for role, snapshot, evidence in zip(ROLES, snapshots, request["producerManifests"], strict=True):
        pair.require(type(evidence) is dict and evidence.keys() == {"role", "manifestB64", "manifestSha256"}
                     and evidence["role"] == role and pair.is_digest(evidence["manifestSha256"])
                     and isinstance(evidence["manifestB64"], str), "Mac witness detached manifest binding rejected")
        raw = base64.b64decode(evidence["manifestB64"], validate=True)
        pair.require(0 < len(raw) <= reader.MAX_EXPECTED
                     and hashlib.sha256(raw).hexdigest() == evidence["manifestSha256"],
                     "Mac witness detached manifest digest rejected")
        manifest = reader._validate_expected(lease.parse_json(raw))
        pair.require((manifest["host"], manifest["snapshotId"], manifest["configSha256"], manifest["escrowSha256"])
                     == (role, snapshot.snapshot_id, snapshot.repository_config_sha256, snapshot.escrow_sha256),
                     "Mac witness manifest does not bind approved snapshot")
        expected[role] = manifest
        manifests[role] = (raw, evidence["manifestSha256"])
    return snapshots, expected, manifests


class MacWitness:
    """Pinned Mac-side reader that exports and fully reconciles each Restic snapshot."""

    def __init__(self, directory, storage_run, host, pin_bytes, reader_keys, passwords,
                 repository_digests, plan, *, sftp="sftp", now=time.time, monotonic=time.monotonic):
        self.directory = Path(directory)
        self.storage_run = storage_run
        self.host = host
        self.pin_bytes = pin_bytes
        self.reader_keys = dict(reader_keys)
        self.passwords = dict(passwords)
        self.digests = dict(repository_digests)
        self.plan = plan
        self.sftp = sftp
        self.now = now
        self.monotonic = monotonic
        lease.expected_names(storage_run)
        lease.expected_names(plan.run)
        pair.require(type(plan) is pair.Plan and self.directory.is_absolute() and self.directory.name == plan.run
                     and lease.private_directory(self.directory) == self.directory.resolve()
                     and re.fullmatch(r"(?:[0-9]{1,3}\.){3}[0-9]{1,3}", host) is not None
                     and type(pin_bytes) is bytes and pin_bytes.endswith(b"\n") and b"\n" not in pin_bytes[:-1]
                     and set(self.reader_keys) == set(ROLES) and set(self.passwords) == set(ROLES)
                     and set(self.digests) == set(ROLES), "Mac witness constructor scope rejected")
        fields = pin_bytes[:-1].decode("ascii", errors="strict").split()
        pair.require(len(fields) == 3 and fields[0] == host and fields[1] == "ssh-ed25519",
                     "Mac witness storage host pin rejected")
        self.pin_sha256 = hashlib.sha256(pin_bytes).hexdigest()
        self.readers = {}
        self.password_data = {}
        for role in ROLES:
            identity = _path_file(self.reader_keys[role], 16384)
            pair.require(pair.is_digest(self.digests[role]), "Mac witness repository digest rejected")
            self.readers[role] = identity
            self.password_data[role] = _repository_password(self.passwords[role])
        pair.require(len({hashlib.sha256(path.read_bytes()).digest() for path in self.readers.values()}) == 2
                     and len({hashlib.sha256(value).digest() for value in self.password_data.values()}) == 2,
                     "Mac witness role credentials must be distinct")
        pair.require(pair.private_json(self.directory, STARTED) == {
            "run": plan.run, "approvedSha256": plan.approval_sha256()}, "Mac witness start receipt rejected")

    def _scope(self, deadline):
        pair.require(self.now() < self.plan.expires_at and self.monotonic() < deadline,
                     "Mac witness deadline or plan expiry reached")

    def _config(self, role, deadline):
        self._scope(deadline)
        account = f"tr-{role}-w-{self.storage_run[:8]}"
        with tempfile.TemporaryDirectory(prefix="pair-config-") as temp:
            os.chmod(temp, 0o700)
            kh = Path(temp) / "known_hosts"; kh.write_bytes(self.pin_bytes); kh.chmod(0o600)
            dest = Path(temp) / "config"
            batch = Path(temp) / "batch"
            batch.write_text(f"get /repository/{role}/config {dest}\n", encoding="ascii")
            batch.chmod(0o600)
            argv = [self.sftp, "-q", "-F", "/dev/null", "-oIdentityAgent=none", "-i", str(self.readers[role]),
                    "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes",
                    "-oGlobalKnownHostsFile=/dev/null", "-oConnectTimeout=10", "-oClearAllForwardings=yes",
                    "-oUserKnownHostsFile=" + str(kh), "-b", str(batch), f"{account}@{self.host}"]
            self._run(argv, deadline)
            dest.chmod(0o600)
            return lease.read_private(dest, 4096)

    def _run(self, argv, deadline, *, stdin=None):
        self._scope(deadline)
        remaining = deadline - self.monotonic()
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env={"PATH": os.environ["PATH"], "HOME": str(self.directory), "LC_ALL": "C"},
                                start_new_session=True)
        try:
            if stdin is not None:
                proc.stdin.write(stdin); proc.stdin.close()
            while proc.poll() is None:
                self._scope(deadline)
                time.sleep(min(.05, max(.001, deadline - self.monotonic())))
            pair.require(proc.returncode == 0, "pinned reader command failed")
            return b""
        except BaseException:
            try: os.killpg(proc.pid, signal.SIGTERM); proc.wait(timeout=1)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try: os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                proc.wait()
            raise
        finally:
            if proc.stdin and not proc.stdin.closed: proc.stdin.close()

    def inspect(self, deadline):
        """Read each remote config twice over the pinned SSH endpoint and compare detached digests."""
        values = {}
        for role in ROLES:
            first = self._config(role, deadline)
            second = self._config(role, deadline)
            digest = hashlib.sha256(first).hexdigest()
            pair.require(first == second and digest == self.digests[role],
                         "role repository config changed or differs from producer evidence")
            values[role] = digest
        return values

    def readback(self, step, request, deadline):
        """Export and fully restore the request's two exact snapshots, then return Mac receipts."""
        pair.require(type(request) is dict and step in STEPS and request.get("step") == step
                     and request.get("run") == self.plan.run, "Mac witness readback step rejected")
        snapshots, _expected, manifests = _parse_request(
            self.plan, request, deadline=deadline, monotonic=self.monotonic)
        pair.require(all(s.storage_scope == self.plan.storage_scope for s in snapshots),
                     "Mac witness snapshots use another storage scope")
        passwords = {role: _repository_password(self.passwords[role]) for role in ROLES}
        pair.require(passwords == self.password_data, "Mac witness repository password changed")
        self.inspect(deadline)
        stage = self.directory / f"repository-exports-{step}"
        pair.require(not os.path.lexists(stage), "Mac witness export stage already exists")
        stage.mkdir(mode=0o700)
        sources = []
        for role in ROLES:
            raw, _sha = manifests[role]
            sources.append(export.SftpSource(role, self.host, 22,
                f"tr-{role}-w-{self.storage_run[:8]}", f"/repository/{role}", self.pin_bytes,
                self.reader_keys[role], raw, passwords[role]))
        call = pair.Call(self.plan, self.directory, step, max(1, int(deadline - self.monotonic())),
                         lambda: False, deadline, self.monotonic)
        scratch = self.directory / "restore-scratch"
        if not scratch.exists(): scratch.mkdir(mode=0o700)
        pair.require(lease.private_directory(scratch) == scratch, "Mac witness restore scratch rejected")
        transport = export.SftpPairExport(tuple(sources), stage, storage_run=self.storage_run, now=self.now)
        adapter = readback.PairReadback(reader_scope=self.plan.reader_scope, storage_scope=self.plan.storage_scope,
            source_scope=self.plan.builder_scope, scratch=scratch, receive=transport.receive, now=self.now)
        result = adapter.readback(call, snapshots)
        pair.require(type(result) is pair.Readback and result.full_read_and_reconciled is True,
                     "Mac witness Restic reconciliation failed")
        started = pair.private_json(self.directory, _record(step, "started"))
        verified = pair.private_json(self.directory, _record(step, "verified"))
        pair.require(verified == {**started, "verified": True}, "Mac witness readback ledger mismatch")
        response = {"schema": 1, "run": self.plan.run, "approvalSha256": self.plan.approval_sha256(),
                    "step": step, "readerScope": self.plan.reader_scope,
                    "snapshots": _snapshot_list(snapshots), "started": started, "verified": verified}
        pair.require(len(_canonical(response)) <= MAX_REQUEST, "Mac witness response too large")
        return response


def verify_response(call, snapshots, request, response):
    """Validate Mac receipts and write the identical scoped ledgers on the Linux workflow."""
    request_snapshots, expected, manifests = _parse_request(call.plan, request)
    pair.require(tuple(request_snapshots) == snapshots and call.step == request["step"]
                 and call.directory.name == call.plan.run
                 and pair.private_json(call.directory, STARTED) == {
                     "run": call.plan.run, "approvedSha256": call.plan.approval_sha256()},
                 "Linux witness response request mismatch")
    pair.require(type(response) is dict and response.keys() == {
        "schema", "run", "approvalSha256", "step", "readerScope", "snapshots", "started", "verified"}
        and type(response["schema"]) is int and response["schema"] == 1
        and response["run"] == call.plan.run and response["approvalSha256"] == call.plan.approval_sha256()
        and response["step"] == call.step and response["readerScope"] == call.plan.reader_scope
            and response["snapshots"] == _snapshot_list(snapshots), "Mac witness response scope rejected")
    started, verified = response["started"], response["verified"]
    binding = {"schema": 1, "run": call.plan.run, "approvalSha256": call.plan.approval_sha256(),
               "readerScope": call.plan.reader_scope, "snapshots": _snapshot_list(snapshots)}
    pair.require(type(started) is dict and started.keys() == {*binding.keys(), "step", "exports"}
                 and all(started[key] == value for key, value in binding.items()) and started["step"] == call.step
                 and type(started["exports"]) is list and len(started["exports"]) == len(ROLES)
                 and verified == {**started, "verified": True}, "Mac witness ledger content rejected")
    exports = started["exports"]
    ids, inodes, paths = set(), set(), set()
    begin = max(request["requestedAt"], *(s.snapshot_at for s in snapshots))
    for role, snapshot, item in zip(ROLES, snapshots, exports, strict=True):
        pair.require(type(item) is dict and item.keys() == {
            "role", "exportId", "observedAt", "artifacts", "manifestSha256", "filesSha256"}
            and item["role"] == role and pair.is_digest(item["exportId"])
            and type(item["observedAt"]) is int and begin <= item["observedAt"] <= int(time.time())
            and item["manifestSha256"] == manifests[role][1]
            and item["filesSha256"] == pair.digest(expected[role]["files"])
            and type(item["artifacts"]) is list and len(item["artifacts"]) == 3,
            "Mac witness export evidence rejected")
        ids.add(item["exportId"])
        for artifact in item["artifacts"]:
            pair.require(type(artifact) is dict and artifact.keys() == {"pathSha256", "inodeSha256"}
                         and pair.is_digest(artifact["pathSha256"]) and pair.is_digest(artifact["inodeSha256"]),
                         "Mac witness artifact evidence rejected")
            paths.add(artifact["pathSha256"]); inodes.add(artifact["inodeSha256"])
    pair.require(len(ids) == 2 and len(inodes) == len(paths) == 6, "Mac witness exports reused artifacts")
    prior = None
    if call.step == STEPS[1]:
        pstart = pair.private_json(call.directory, _record(STEPS[0], "started"))
        pverified = pair.private_json(call.directory, _record(STEPS[0], "verified"))
        pair.require(pverified == {**pstart, "verified": True}
                     and pstart["snapshots"] == _snapshot_list(snapshots),
                     "first Linux witness ledger missing or changed")
        prior = pstart["exports"]
        oldids = {x["exportId"] for x in prior}
        oldpaths = {a["pathSha256"] for x in prior for a in x["artifacts"]}
        oldinodes = {a["inodeSha256"] for x in prior for a in x["artifacts"]}
        pair.require(oldids.isdisjoint(ids) and oldpaths.isdisjoint(paths) and oldinodes.isdisjoint(inodes)
                     and all(new["observedAt"] >= old["observedAt"]
                             and new["role"] == old["role"]
                             and new["filesSha256"] == old["filesSha256"]
                             for new, old in zip(exports, prior, strict=True)),
                     "second Linux witness reused or changed source files")
    pair.require(not os.path.lexists(call.directory / _record(call.step, "started"))
                 and not os.path.lexists(call.directory / _record(call.step, "verified")),
                 "Linux witness ledger already exists")
    lease.write_private(call.directory / _record(call.step, "started"), started)
    lease.write_private(call.directory / _record(call.step, "verified"), verified)
    return pair.Readback(call.plan.reader_scope, snapshots, True)
