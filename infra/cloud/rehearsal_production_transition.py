"""Provider-side evidence gates for a future trusted production-pair adapter.

This module has no CLI and dispatches no provider or host operation. Callers
must supply the independently approved plan and trusted live observations,
and keep the lease lock from validation through the corresponding dispatch.
"""

import base64
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import ipaddress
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
INITIAL_PHASES = ("foundation", "original")
INITIAL_AUTHORIZATION = {phase: f"production-pair-{phase}-authorized.json" for phase in INITIAL_PHASES}
FOUNDATION_FIELDS = {"run", "phase", "sshPublicKey", "sshCidrs"}
ORIGINAL_FIELDS = {"run", "phase", "sshKeyId", "firewallId", "image", "location", "appType", "relayType",
                   "bootstrapOperatorPublicKey", "bootstrapProofs"}
ED25519_WIRE_PREFIX = bytes.fromhex("0000000b7373682d6564323535313900000020")
# The staged creator accepts these same x86_64 types and EU locations in budget.ts.
INITIAL_SERVER_TYPES = ("cx23", "cx33", "cx43", "cx53", "cpx12", "cpx22", "cpx32", "cpx42", "cpx62", "ccx33")
INITIAL_LOCATIONS = ("fsn1", "nbg1", "hel1")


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


def replacement_location(original):
    # Keep both cohorts in the same country and the backup in another.
    require(original in INITIAL_LOCATIONS, "unreviewed original site")
    return {"nbg1": "fsn1", "fsn1": "nbg1", "hel1": "hel1"}[original]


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

    def check_initial_input(self, phase, config):
        """Refuse alternative profiles and unsafe fields before any Pulumi child can run."""
        require(phase in INITIAL_PHASES and type(config) is dict and config.get("run") == self.plan.run
                and config.get("phase") == phase, "initial phase input scope rejected")
        if phase == "foundation":
            require(set(config) == FOUNDATION_FIELDS, "production foundation fields rejected")
            key, cidrs = config["sshPublicKey"], config["sshCidrs"]
            match = (re.fullmatch(r"ssh-ed25519 ([A-Za-z0-9+/]{68})(?: [ -~]{1,120})?", key.rstrip())
                     if isinstance(key, str) else None)
            require(match is not None and base64.b64decode(match[1]).startswith(ED25519_WIRE_PREFIX),
                    "production foundation requires an Ed25519 operator key")
            require(type(cidrs) is list and 1 <= len(cidrs) <= 8 and all(type(cidr) is str for cidr in cidrs)
                    and len(set(cidrs)) == len(cidrs), "production foundation SSH sources rejected")
            try:
                require(all(str(ipaddress.IPv4Network(cidr, strict=True)) == cidr and cidr.endswith("/32")
                            for cidr in cidrs), "production foundation SSH sources must be IPv4 /32s")
            except ValueError:
                raise Refused("production foundation SSH sources must be IPv4 /32s") from None
            return
        require(set(config) == ORIGINAL_FIELDS and lease.cohort_roles(config, phase) == lease.ROLES,
                "original input must authorize the stock app and relay")
        require(config["image"] == "debian-13" and config["location"] in INITIAL_LOCATIONS
                and all(config[key] in INITIAL_SERVER_TYPES for key in ("appType", "relayType"))
                and all(type(config[key]) is int and 0 < config[key] <= 2**53 - 1
                        for key in ("sshKeyId", "firewallId")),
                "production original image, placement or foundation IDs rejected")
        require(type(config["bootstrapProofs"]) is dict and set(config["bootstrapProofs"]) == set(lease.ROLES)
                and all(type(value) is dict and set(value) == {"nonceSha256"}
                        and pair.is_digest(value["nonceSha256"]) for value in config["bootstrapProofs"].values())
                and isinstance(config["bootstrapOperatorPublicKey"], str), "production original bootstrap proofs rejected")

    def _initial_authorization(self, phase, review_sha, provider_version, foundation_sha):
        return {"schema": 1, "run": self.plan.run, "phase": phase, "approvedSha256": self.authority.approved_sha256,
                "productionInputsSha256": self.plan.production_inputs_sha256, "reviewSha256": review_sha,
                "providerVersion": provider_version, "foundationBindingSha256": foundation_sha}

    def _initial_dispatch(self, phase, review_sha, provider_version, foundation_sha):
        record, auth_sha = protected(self.directory, INITIAL_AUTHORIZATION[phase])
        require(record == self._initial_authorization(phase, review_sha, provider_version, foundation_sha),
                "initial phase authorization differs from its approval")
        dispatch, dispatch_sha = protected(self.directory, f"{phase}-dispatched.json", 4096)
        require(set(dispatch) == {"run", "reviewSha256", "dispatchedAt"} and dispatch["run"] == self.plan.run
                and dispatch["reviewSha256"] == review_sha and type(dispatch["dispatchedAt"]) is int
                and self.plan.expires_at - 21600 <= dispatch["dispatchedAt"] <= self.now(),
                "initial phase dispatch differs from its approval")
        return auth_sha, dispatch_sha

    def _foundation(self, provider_version):
        _, review_sha = protected(self.directory, "foundation/review.json")
        self._review("foundation", review_sha, provider_version)
        _, input_sha = protected(self.directory, "foundation-input.json", 4096)
        authorized, dispatched = self._initial_dispatch("foundation", review_sha, provider_version, None)
        ids, created = protected(self.directory, "foundation-created.json", 4096)
        require(set(ids) == set(lease.DELETION_ORDER) and ids["servers"] == ids["primary_ips"] == []
                and all(type(ids[kind]) is list and len(ids[kind]) == 1 and lease.positive_id(ids[kind][0])
                        for kind in ("firewalls", "ssh_keys")), "production foundation creation receipt rejected")
        return ids, pair.digest([input_sha, review_sha, authorized, dispatched, created])

    def _before_initial(self, phase, config, provider_version):
        self.check_initial_input(phase, config)
        manifest = self.manifest()
        self._scope("create-original")
        require(not any(os.path.lexists(self.directory / name) for name in (
            INITIAL_AUTHORIZATION[phase], f"{phase}-dispatched.json", f"{phase}-created.json",
        )), "initial phase has already been reserved or dispatched")
        binding = self._foundation(provider_version)[1] if phase == "original" else None
        ids = apply.expected_before(self.authority, manifest, self.directory, phase, config)
        return ids, binding

    def check_initial_preview(self, phase, config, provider_version):
        self._before_initial(phase, config, provider_version)

    def authorize_initial(self, phase, approved_review_sha256, provider_version):
        """Reserve exactly one approved foundation or original create while holding the lease lock."""
        config = self._review(phase, approved_review_sha256, provider_version)
        before, binding = self._before_initial(phase, config, provider_version)
        self._scope("create-original")
        require(self._review(phase, approved_review_sha256, provider_version) == config
                and (phase == "foundation" or self._foundation(provider_version)[1] == binding),
                "initial phase inputs or foundation changed during authorization")
        lease.write_private(self.directory / INITIAL_AUTHORIZATION[phase],
                            self._initial_authorization(phase, approved_review_sha256, provider_version, binding))
        return before

    def check_foundation_created(self, provider_version):
        self._scope("create-original")
        ids, _ = self._foundation(provider_version)
        expected = {"sshKeyId": ids["ssh_keys"][0], "firewallId": ids["firewalls"][0]}
        apply.expected_before(self.authority, self.manifest(), self.directory, "original", expected)
        return ids

    def check_original_created(self, cohort, approved_review_sha256, provider_version):
        baseline = self._scope("create-original")
        self._review("original", approved_review_sha256, provider_version)
        self._initial_dispatch("original", approved_review_sha256, provider_version, self._foundation(provider_version)[1])
        return pair.checked_hosts(self, "original", cohort, baseline)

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
        snapshots = []
        for record, host in zip(witness["snapshots"], hosts, strict=True):
            snapshot = pair.Snapshot(**{**record, "host": pair.Host(**record["host"])})
            require(type(snapshot.host.server_id) is int and type(snapshot.host.ip_id) is int and snapshot.host == host
                    and snapshot.storage_scope == self.plan.storage_scope
                    and all(map(pair.is_digest, (snapshot.snapshot_id, snapshot.repository_config_sha256,
                                                snapshot.escrow_sha256)))
                    and snapshot.state_sha256 == pair.digest(capture.state[host.role])
                    and type(snapshot.last_write_at) is int and snapshot.last_write_at == capture.last_writes[host.role]
                    and type(snapshot.snapshot_at) is int and capture.held_since <= snapshot.snapshot_at <= now,
                    "production snapshot scope or last covered write rejected")
            snapshots.append(snapshot)
        require(pair.distinct_backups(snapshots), "recovery proof reuses a snapshot, repository or credential")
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

    def _review(self, phase, approved_review_sha256, provider_version):
        config, input_sha = protected(self.directory, f"{phase}-input.json", 4096)
        review, review_sha = protected(self.directory, f"{phase}/review.json")
        saved, plan_sha = protected(self.directory, f"{phase}/plan.json", apply.PULUMI_OUTPUT_LIMIT)
        if phase in INITIAL_PHASES:
            self.check_initial_input(phase, config)
            require(apply.source_sha(self.directory / "project/rehearsal-create") == self.plan.creator_sha256,
                    "initial phase staged source differs from the reviewed creator")
        roles = [] if phase == "foundation" else list(lease.ROLES)
        targets = sorted(apply.phase_targets(phase, self.plan.run))
        require(config["run"] == self.plan.run and config["phase"] == phase
                and (phase == "foundation" or lease.cohort_roles(config, phase) == lease.ROLES)
                and review.get("roles") == roles and review.get("probeOnly", False) is False
                and review["sourceSha256"] == self.plan.creator_sha256 and review["creates"] == targets
                and review["inputSha256"] == input_sha and review["planSha256"] == plan_sha
                and review.get("stackConfigSha256") == apply.optional_sha(
                    self.directory / f"project/rehearsal-create/Pulumi.{phase}.yaml")
                and review_sha == approved_review_sha256, f"{phase} does not match its exact approved preview")
        apply.validate_saved_plan(saved, phase, self.plan.run, provider_version)
        apply.bootstrap_material(self.directory, phase, config, probe_only=False)
        return config

    def _before_replacement(self, config):
        require(config["run"] == self.plan.run and config["phase"] == "replacement"
                and lease.cohort_roles(config, "replacement") == lease.ROLES,
                "replacement input is outside the reviewed pair scope")
        baseline = self._scope("create-replacement")
        _, _, ids, proof_sha = self._original(baseline)
        original, _ = lease.reviewed_phase_input(self.directory, "original")
        require(config["location"] == replacement_location(original["location"]),
                "replacement site differs from approved recovery route")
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
        config = self._review("replacement", approved_review_sha256, provider_version)
        baseline, ids, proof_sha, absence_sha, expected = self._before_replacement(config)
        self._scope("create-replacement")
        self._review("replacement", approved_review_sha256, provider_version)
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
        self._review("replacement", review_sha, provider_version)
        dispatched = pair.private_json(self.directory, "replacement-dispatched.json")
        require(dispatched["reviewSha256"] == review_sha, "replacement dispatch differs from the approved preview")
        return pair.checked_hosts(self, "replacement", pair.Cohort(hosts, self.authority.inventory()), baseline, originals)
