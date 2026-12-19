"""Provider-side evidence gates for a future trusted production-pair adapter.

This module has no CLI and dispatches no provider or host operation. Callers
must supply the independently approved plan and trusted live observations,
and keep the lease lock from validation through the corresponding dispatch.
"""

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import os
from pathlib import Path
import re
import stat
import time
from typing import Callable

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_production_pair as pair


RETIREMENT = "production-pair-retirement-authorized.json"
REPLACEMENT = "production-pair-replacement-authorized.json"


@dataclass(frozen=True)
class Authority:
    """Inputs selected by the trusted adapter, outside the run receipt chain."""

    plan: pair.Plan
    approved_sha256: str
    adapter_sha256: str
    credential_sha256: str
    current_production_inputs_sha256: Callable[[], str]
    expiry_ready: Callable[[], bool]
    inventory: Callable[[], dict]


class Refused(lease.Rejected):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def protected(directory, filename, limit=65536):
    raw = lease.read_private(directory / filename, limit)
    return lease.parse_json(raw), hashlib.sha256(raw).hexdigest()


@contextmanager
def locked(directory, authority, *, now=time.time):
    """Use the same existing lock as rehearsal_apply and the expiry cleanup."""
    require(type(authority) is Authority, "trusted production pair authority required")
    directory = lease.private_directory(Path(directory))
    require(directory.resolve() == directory, "production pair directory must be canonical")
    fd = os.open(directory / "lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r+b") as handle:
        info = os.fstat(handle.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1, "lease lock rejected")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        transition = _Transition(directory, authority, now, handle)
        yield transition


class _Transition:
    def __init__(self, directory, authority, now, lock):
        self.directory = directory
        self.authority = authority
        self.plan = authority.plan
        self.now = now
        self._lock = lock

    def _require_lock(self):
        require(not self._lock.closed, "production transition requires the lease lock")
        fd = self._lock.fileno()
        current = (self.directory / "lock").lstat()
        held = os.fstat(fd)
        require((held.st_dev, held.st_ino) == (current.st_dev, current.st_ino), "lease lock was replaced")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def manifest(self):
        """Return the scoped lease even if normal work has stopped or expired."""
        self._require_lock()
        auth, plan = self.authority, self.plan
        require(type(plan) is pair.Plan and plan.run == self.directory.name, "production plan scope rejected")
        lease.expected_names(plan.run)
        manifest, _ = protected(self.directory, "lease.json", 4 * 1024 * 1024)
        require(type(manifest["schema"]) is int and manifest["schema"] == 1 and manifest["run"] == plan.run
                and manifest["expires"] == plan.expires_at and pair.is_digest(auth.credential_sha256)
                and manifest["credentialSha256"] == auth.credential_sha256
                and set(manifest["baseline"]) == set(lease.INVENTORY)
                and pair.digest(manifest["baseline"]) == plan.baseline_sha256,
                "production lease, credential or baseline rejected")
        return manifest

    def _scope(self, step):
        manifest = self.manifest()
        auth, plan = self.authority, self.plan
        require(all(map(pair.is_digest, (plan.creator_sha256,
                                        plan.adapter_sha256, plan.production_inputs_sha256, plan.builder_scope,
                                        plan.storage_scope, plan.reader_scope)))
                and len({plan.builder_scope, plan.storage_scope, plan.reader_scope}) == 3
                and auth.approved_sha256 == plan.approval_sha256() and auth.adapter_sha256 == plan.adapter_sha256
                and auth.current_production_inputs_sha256() == plan.production_inputs_sha256,
                "trusted adapter, production inputs or approval differ from the reviewed plan")
        require(not any(os.path.lexists(self.directory / path) for path in ("closed.json", pair.RESULT)),
                "production pair lease is closed")
        now = self.now()
        require(type(plan.expires_at) is int and now + pair.RESERVE + pair.BOUNDS[step] <= plan.expires_at <= now + 21600,
                "production transition outside the approved lease budget")
        plan.check_window(now)
        started, _ = protected(self.directory, pair.STARTED)
        require(started == {"run": plan.run, "approvedSha256": auth.approved_sha256} and auth.expiry_ready() is True,
                "production start receipt or expiry guard rejected")
        return manifest["baseline"]

    def _original(self, baseline):
        data, proof_sha = protected(self.directory, pair.RECOVERY_PROOF)
        require(set(data) == {"schema", "run", "approvedSha256", "originalBindingSha256", "originalHosts", "capture",
                              "independentReadback"}
                and type(data["schema"]) is int and data["schema"] == 1 and data["run"] == self.plan.run
                and data["approvedSha256"] == self.authority.approved_sha256
                and data["originalBindingSha256"] == pair.original_binding(self.directory),
                "production recovery proof differs from the original approval or dispatch")
        config, review = lease.reviewed_phase_input(self.directory, "original")
        targets = sorted(apply.phase_targets("original", self.plan.run))
        require(config["run"] == self.plan.run and lease.cohort_roles(config, "original") == lease.ROLES
                and review.get("roles") == list(lease.ROLES) and review["sourceSha256"] == self.plan.creator_sha256
                and review["creates"] == targets, "original review does not authorize both roles")
        hosts = tuple(pair.Host(**record) for record in data["originalHosts"])
        require(tuple(host.role for host in hosts) == lease.ROLES and all(host.phase == "original" for host in hosts),
                "original proof roles rejected")
        created = pair.private_json(self.directory, "original-created.json")
        expected = {"servers": sorted(lease.positive_id(host.server_id) for host in hosts),
                    "primary_ips": sorted(lease.positive_id(host.ip_id) for host in hosts),
                    "firewalls": [], "ssh_keys": []}
        require(set(created) == set(lease.DELETION_ORDER)
                and all(type(rid) is int for ids in created.values() for rid in ids)
                and {kind: sorted(ids) for kind, ids in created.items()} == expected
                and all(len(set(ids)) == len(ids) and all(str(rid) not in baseline[kind] for rid in ids)
                        for kind, ids in expected.items()), "production proof contains wrong or baseline resource IDs")
        now = self.now()
        capture = pair.Capture(**data["capture"])
        pair.check_capture(capture, self.plan.expires_at - 21600, now)
        witness = data["independentReadback"]
        require(set(witness) == {"reader_scope", "snapshots", "full_read_and_reconciled"}
                and witness["reader_scope"] == self.plan.reader_scope and witness["full_read_and_reconciled"] is True
                and type(witness["snapshots"]) is list and len(witness["snapshots"]) == len(hosts),
                "independent two-role recovery read rejected")
        snapshot_ids = set()
        for record, host in zip(witness["snapshots"], hosts, strict=True):
            snapshot = pair.Snapshot(**{**record, "host": pair.Host(**record["host"])})
            require(type(snapshot.host.server_id) is int and type(snapshot.host.ip_id) is int and snapshot.host == host
                    and snapshot.storage_scope == self.plan.storage_scope
                    and all(map(pair.is_digest, (snapshot.snapshot_id, snapshot.repository_config_sha256,
                                                snapshot.escrow_sha256))) and snapshot.snapshot_id not in snapshot_ids
                    and snapshot.state_sha256 == pair.digest(capture.state[host.role])
                    and type(snapshot.last_write_at) is int and snapshot.last_write_at == capture.last_writes[host.role]
                    and type(snapshot.snapshot_at) is int and capture.held_since <= snapshot.snapshot_at <= now,
                    "production snapshot scope or last covered write rejected")
            snapshot_ids.add(snapshot.snapshot_id)
        return hosts, capture, expected, proof_sha

    def _retirement_record(self, proof_sha):
        return {"schema": 1, "run": self.plan.run, "approvedSha256": self.authority.approved_sha256,
                "proofSha256": proof_sha, "productionInputsSha256": self.plan.production_inputs_sha256}

    def authorize_retirement(self, confirm_held):
        """Reserve retirement once and return exact numeric IDs for lease.clean."""
        baseline = self._scope("retire-original")
        require(not os.path.lexists(self.directory / RETIREMENT), "production retirement has already been reserved")
        hosts, capture, ids, proof_sha = self._original(baseline)
        cohort = pair.Cohort(hosts, self.authority.inventory())
        pair.checked_hosts(self, "original", cohort, baseline)
        observed = confirm_held(hosts)
        pair.check_capture(observed, self.plan.expires_at - 21600, self.now())
        require(observed == capture, "current original writer hold or capture differs from recovery proof")
        self._scope("retire-original")
        require(self._original(baseline)[-1] == proof_sha, "production recovery proof changed before retirement")
        lease.write_private(self.directory / RETIREMENT,
                            dict(self._retirement_record(proof_sha), authorizedAtNs=int(self.now() * 10**9)))
        return ids

    def _absence(self, expected, proof_sha):
        record, _ = protected(self.directory, RETIREMENT)
        allowed = self._retirement_record(proof_sha)
        require(set(record) == {*allowed, "authorizedAtNs"} and type(record["schema"]) is int
                and all(record[key] == value for key, value in allowed.items())
                and type(record["authorizedAtNs"]) is int
                and self.plan.expires_at - 21600 <= record["authorizedAtNs"] // 10**9 <= self.now(),
                "original retirement was not authorized with this recovery proof")
        receipts = []
        for path in self.directory.glob("original-absence-*.json"):
            match = re.fullmatch(r"original-absence-([1-9][0-9]{18})\.json", path.name)
            require(match is not None, "original absence receipt name rejected")
            receipts.append((int(match[1]), path.name))
        require(bool(receipts), "verified original absence receipt required")
        timestamp, filename = max(receipts)
        require(timestamp >= record["authorizedAtNs"] and timestamp // 10**9 <= self.now(),
                "original absence receipt is stale")
        receipt, sha = protected(self.directory, filename)
        pair.check_absence(receipt, self.plan.run, "original")
        require(receipt["verifiedAbsent"] == expected, "absence receipt covers a different original cohort")
        return sha

    def _replacement_review(self, approved_review_sha256, provider_version):
        config, input_sha = protected(self.directory, "replacement-input.json")
        review, review_sha = protected(self.directory, "replacement/review.json")
        saved, plan_sha = protected(self.directory, "replacement/plan.json", apply.PULUMI_OUTPUT_LIMIT)
        targets = sorted(apply.phase_targets("replacement", self.plan.run))
        require(config["run"] == self.plan.run and config["phase"] == "replacement"
                and lease.cohort_roles(config, "replacement") == lease.ROLES
                and review.get("roles") == list(lease.ROLES) and review.get("probeOnly", False) is False
                and review["sourceSha256"] == self.plan.creator_sha256 and review["creates"] == targets
                and review["inputSha256"] == input_sha and review["planSha256"] == plan_sha
                and review.get("stackConfigSha256") == apply.optional_sha(
                    self.directory / "project/rehearsal-create/Pulumi.replacement.yaml")
                and review_sha == approved_review_sha256, "replacement does not match its exact approved preview")
        apply.validate_saved_plan(saved, "replacement", self.plan.run, provider_version)
        apply.bootstrap_material(self.directory, "replacement", config, probe_only=False)
        return config

    def _before_replacement(self, config):
        require(config["run"] == self.plan.run and config["phase"] == "replacement"
                and lease.cohort_roles(config, "replacement") == lease.ROLES,
                "replacement input is outside the reviewed pair scope")
        baseline = self._scope("create-replacement")
        _, _, ids, proof_sha = self._original(baseline)
        absence_sha = self._absence(ids, proof_sha)
        require(not any(os.path.lexists(self.directory / path) for path in (
            REPLACEMENT, "replacement-dispatched.json", "replacement-created.json",
        )), "replacement has already been reserved or dispatched")
        inventory = self.authority.inventory()
        owned, collision = lease.select_owned(self.plan.run, baseline, inventory, "final")
        foundation = pair.private_json(self.directory, "foundation-created.json")
        expected = {"servers": [], "primary_ips": [], "firewalls": [lease.positive_id(config["firewallId"])],
                    "ssh_keys": [lease.positive_id(config["sshKeyId"])]}
        require(not collision and apply.ids_by_kind(owned) == foundation == expected
                and apply.without_owned(inventory, owned) == baseline
                and all(not set(removed).intersection(row["id"] for row in inventory[kind]) for kind, removed in ids.items()),
                "original resources remain or the foundation/baseline drifted")
        apply.verify_foundation(owned, pair.private_json(self.directory, "foundation-input.json"))
        return baseline, ids, proof_sha, absence_sha, expected

    def check_replacement_preview(self, config):
        """Permit a create-only preview after the original provider resources are absent."""
        self._before_replacement(config)

    def authorize_replacement(self, approved_review_sha256, provider_version):
        """Reserve replacement once after exact retirement and independent re-listing."""
        config = self._replacement_review(approved_review_sha256, provider_version)
        baseline, ids, proof_sha, absence_sha, expected = self._before_replacement(config)
        self._scope("create-replacement")
        self._replacement_review(approved_review_sha256, provider_version)
        require(self._original(baseline)[-1] == proof_sha and self._absence(ids, proof_sha) == absence_sha,
                "production recovery proof or original absence changed before replacement")
        lease.write_private(self.directory / REPLACEMENT,
                            dict(self._retirement_record(proof_sha), originalAbsenceSha256=absence_sha,
                                 replacementReviewSha256=approved_review_sha256, providerVersion=provider_version))
        return expected

    def check_replacement_created(self, hosts, provider_version):
        """Rebind the recorded creation to the approved preview and disjoint live IDs."""
        baseline = self._scope("create-replacement")
        originals, _, ids, proof_sha = self._original(baseline)
        record, _ = protected(self.directory, REPLACEMENT)
        review_sha = record["replacementReviewSha256"]
        require(record == dict(self._retirement_record(proof_sha), originalAbsenceSha256=self._absence(ids, proof_sha),
                               replacementReviewSha256=review_sha, providerVersion=provider_version),
                "replacement authorization changed or is missing")
        self._replacement_review(review_sha, provider_version)
        dispatched = pair.private_json(self.directory, "replacement-dispatched.json")
        require(dispatched["reviewSha256"] == review_sha, "replacement dispatch differs from the approved preview")
        return pair.checked_hosts(self, "replacement", pair.Cohort(hosts, self.authority.inventory()), baseline, originals)
