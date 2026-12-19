"""Bind two authenticated local Restic exports to a production pair readback."""

from dataclasses import asdict, dataclass
import hashlib
import os
from pathlib import Path
import tempfile
import time

import rehearsal_lease as lease
import rehearsal_pair_reader as reader
import rehearsal_production_pair as pair


STEPS = ("check-before-retire", "check-before-restore")
CLEANUP_SECONDS = 2


@dataclass(frozen=True)
class RoleExport:
    """Trusted ingestion evidence and paths for one snapshot and checkpoint."""

    run: str
    step: str
    reader_scope: str
    source_scope: str
    export_id: str
    observed_at: int
    snapshot: pair.Snapshot
    repository: Path
    escrow: Path
    manifest: Path
    manifest_sha256: str


def _record(step, status):
    return f"production-pair-reader-{step}-{status}.json"


def _snapshot_record(snapshots):
    return [asdict(snapshot) for snapshot in snapshots]


def _artifact(path):
    pair.require(isinstance(path, Path) and path.is_absolute() and path.resolve() == path,
                 "reader artifact path rejected")
    stat = path.lstat()
    return {"pathSha256": pair.digest(str(path)), "inodeSha256": pair.digest([stat.st_dev, stat.st_ino])}


def _distinct(entries):
    for key in ("pathSha256", "inodeSha256"):
        pair.require(len({entry[key] for entry in entries}) == len(entries), "reader exports share an artifact")


class PairReadback:
    """Workflow readback using authenticated evidence supplied by a trusted ingestion caller."""

    def __init__(self, *, reader_scope, storage_scope, source_scope, scratch, receive, now=time.time):
        self.reader_scope = reader_scope
        self.storage_scope = storage_scope
        self.source_scope = source_scope
        self.scratch = Path(scratch)
        self.receive = receive
        self.now = now

    def _remaining(self, call):
        if call.interrupted():
            raise InterruptedError
        left = call.deadline - call.monotonic()
        pair.require(left > 0, "pair reader deadline reached")
        return left

    def _scope(self, call, snapshots):
        self._remaining(call)
        plan = call.plan
        lease.expected_names(plan.run)
        pair.require(call.step in STEPS and call.directory.name == plan.run
                     and lease.private_directory(call.directory) == call.directory.resolve()
                     and (self.reader_scope, self.storage_scope, self.source_scope) ==
                     (plan.reader_scope, plan.storage_scope, plan.builder_scope)
                     and len({self.reader_scope, self.storage_scope, self.source_scope}) == 3
                     and all(map(pair.is_digest, (self.reader_scope, self.storage_scope, self.source_scope)))
                     and self.now() < plan.expires_at and not os.path.lexists(call.directory / "closed.json")
                     and pair.private_json(call.directory, pair.STARTED) == {
                         "run": plan.run, "approvedSha256": plan.approval_sha256(),
                     }, "pair reader approval or scope rejected")
        pair.require(type(snapshots) is tuple and len(snapshots) == len(lease.ROLES)
                     and all(type(snapshot) is pair.Snapshot and type(snapshot.host) is pair.Host for snapshot in snapshots)
                     and tuple(snapshot.host.role for snapshot in snapshots) == lease.ROLES,
                     "pair reader requires the original app and relay snapshots in order")
        for snapshot in snapshots:
            pair.require(snapshot.host.phase == "original" and snapshot.storage_scope == self.storage_scope
                         and all(map(pair.is_digest, (snapshot.snapshot_id, snapshot.repository_config_sha256,
                                                     snapshot.escrow_sha256, snapshot.state_sha256)))
                         and type(snapshot.last_write_at) is int and type(snapshot.snapshot_at) is int
                         and plan.expires_at - 21600 <= snapshot.last_write_at <= snapshot.snapshot_at <= self.now(),
                         "reader snapshot binding rejected")
        pair.require(pair.distinct_backups(snapshots), "reader backups must be distinct")
        pair.require(all(len({value for value in values}) == len(lease.ROLES) for values in (
                     [lease.positive_id(snapshot.host.server_id) for snapshot in snapshots],
                     [lease.positive_id(snapshot.host.ip_id) for snapshot in snapshots])),
                     "reader snapshots or original identities are duplicated")

    def _exports(self, call, snapshots, not_before):
        exports = self.receive(call, snapshots)
        self._remaining(call)
        pair.require(type(exports) is tuple and len(exports) == len(snapshots), "reader export pair missing")
        checked = []
        for entry, snapshot in zip(exports, snapshots, strict=True):
            pair.require(type(entry) is RoleExport and entry.snapshot == snapshot
                         and entry.run == call.plan.run and entry.step == call.step
                         and entry.reader_scope == self.reader_scope and entry.source_scope == self.source_scope
                         and pair.is_digest(entry.export_id) and pair.is_digest(entry.manifest_sha256)
                         and type(entry.observed_at) is int
                         and max(not_before, snapshot.snapshot_at) <= entry.observed_at <= self.now(),
                         "reader export evidence is stale or outside the approved scope")
            os_paths = (entry.repository, entry.escrow, entry.manifest)
            artifacts = [_artifact(path) for path in os_paths]
            pair.require(lease.private_directory(entry.repository) == entry.repository
                         and all(lease.private_directory(path.parent) == path.parent
                                 and not path.is_relative_to(entry.repository) for path in os_paths[1:])
                         and not self.scratch.is_relative_to(entry.repository)
                         and not entry.repository.is_relative_to(self.scratch),
                         "reader input and scratch paths overlap or are not private")
            raw = lease.read_private(entry.manifest, reader.MAX_EXPECTED)
            pair.require(hashlib.sha256(raw).hexdigest() == entry.manifest_sha256,
                         "reader manifest differs from the authenticated digest")
            expected = reader._validate_expected(lease.parse_json(raw))
            pair.require((expected["host"], expected["snapshotId"], expected["configSha256"], expected["escrowSha256"])
                         == (snapshot.host.role, snapshot.snapshot_id, snapshot.repository_config_sha256,
                             snapshot.escrow_sha256), "reader manifest does not match the approved snapshot")
            pair.require(hashlib.sha256(lease.read_private(entry.escrow, 4096)).hexdigest() == snapshot.escrow_sha256,
                         "reader escrow differs from the approved snapshot")
            checked.append((entry, expected, artifacts))
        pair.require(len({entry.export_id for entry, _, _ in checked}) == len(checked), "reader export IDs are reused")
        _distinct([artifact for _, _, artifacts in checked for artifact in artifacts])
        app, relay = (entry for entry, _, _ in checked)
        pair.require(all(not path.is_relative_to(source.repository) for source, other in ((app, relay), (relay, app))
                         for path in (other.repository, other.escrow, other.manifest)),
                     "reader role export directories overlap")
        return checked

    def _verify(self, call, snapshots):
        self._scope(call, snapshots)
        pair.require(lease.private_directory(self.scratch) == self.scratch.resolve(), "reader scratch scope rejected")
        started = call.directory / _record(call.step, "started")
        verified = call.directory / _record(call.step, "verified")
        pair.require(not any(os.path.lexists(path) for path in (started, verified)), "reader checkpoint was already attempted")
        binding = {"schema": 1, "run": call.plan.run, "approvalSha256": call.plan.approval_sha256(),
                   "readerScope": self.reader_scope, "snapshots": _snapshot_record(snapshots)}
        previous = None
        if call.step == STEPS[1]:
            previous = pair.private_json(call.directory, _record(STEPS[0], "verified"))
            prior_start = pair.private_json(call.directory, _record(STEPS[0], "started"))
            pair.require(previous == {**prior_start, "verified": True}
                         and all(previous[key] == value for key, value in binding.items())
                         and previous["step"] == STEPS[0] and previous["verified"] is True,
                         "prior paired read does not cover these exact snapshots")
        began = int(self.now() - max(0, call.timeout_seconds - self._remaining(call)))
        checked = self._exports(call, snapshots, began)
        witnesses = [{"role": entry.snapshot.host.role, "exportId": entry.export_id,
                      "observedAt": entry.observed_at, "artifacts": artifacts,
                      "manifestSha256": entry.manifest_sha256, "filesSha256": pair.digest(expected["files"])}
                     for entry, expected, artifacts in checked]
        if previous is not None:
            old = previous["exports"]
            pair.require(len(old) == len(witnesses) and
                         {item["exportId"] for item in old}.isdisjoint(item["exportId"] for item in witnesses)
                         and all(new["observedAt"] >= prior["observedAt"]
                                 for new, prior in zip(witnesses, old, strict=True)),
                         "later paired read reused or predated an earlier export")
            pair.require(all(new["role"] == prior["role"] and new["filesSha256"] == prior["filesSha256"]
                             for new, prior in zip(witnesses, old, strict=True)),
                         "source file manifest changed between checkpoints")
            _distinct([artifact for item in [*old, *witnesses] for artifact in item["artifacts"]])
        evidence = {**binding, "step": call.step, "exports": witnesses}
        self._remaining(call)
        lease.write_private(started, evidence)
        with tempfile.TemporaryDirectory(prefix="pair-read-", dir=self.scratch) as scratch:
            for entry, expected, artifacts in checked:
                timeout = min(reader.MAX_OPERATION_SECONDS, self._remaining(call) - CLEANUP_SECONDS)
                pair.require(timeout >= 1, "pair reader has insufficient time to restore and clean up")
                output = Path(scratch) / entry.snapshot.host.role
                result = reader.readback(entry.repository, entry.escrow, expected, output,
                                         timeout=timeout, interrupted=call.interrupted)
                pair.require(result == {"host": expected["host"], "tag": expected["tag"],
                                        "snapshotId": expected["snapshotId"], "files": len(expected["files"]),
                                        "status": "verified", "output": str(output)}
                             and artifacts == [_artifact(path) for path in (entry.repository, entry.escrow, entry.manifest)]
                             and hashlib.sha256(lease.read_private(entry.manifest, reader.MAX_EXPECTED)).hexdigest()
                             == entry.manifest_sha256
                             and hashlib.sha256(lease.read_private(entry.escrow, 4096)).hexdigest() == entry.snapshot.escrow_sha256,
                             "reader artifact or result changed during reconciliation")
        self._scope(call, snapshots)
        lease.write_private(verified, {**evidence, "verified": True})
        return pair.Readback(self.reader_scope, snapshots, True)

    def readback(self, call, snapshots):
        try:
            return self._verify(call, snapshots)
        except (pair.Refused, InterruptedError):
            raise
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            raise pair.Refused("paired snapshot reconciliation failed") from None
