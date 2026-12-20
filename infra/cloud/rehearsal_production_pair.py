"""Offline-testable ordering and evidence gates for a disposable production pair."""

from copy import deepcopy
from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import time
from typing import Callable, Protocol

import rehearsal_apply as apply
import rehearsal_lease as lease
from rehearsal_lease_driver import MARGIN, TEARDOWN_RESERVE, TIMER_CLEANUP_SECONDS, utc, window_conflicts


ROLE_DATA = {
    "app": ("cmsEdit", "media", "oidcSigningIdentity", "memberIdentity"),
    "relay": ("controlIdentity", "peerIdentity"),
}
ACCESS_CHECKS = (
    "memberReadAllowed", "guestMemberReadDenied", "memberAdminDenied", "appMutationDenied",
    "peerReadAllowed", "peerOtherPathDenied", "peerMutationDenied", "unknownPeerDenied",
    "directPrivateAccessDenied",
)
BOUNDS = {
    "preflight": 120, "arm-expiry": 180,
    "create-original": 960, "install-original-app": 3300, "install-original-relay": 1500,
    "seed-and-check": 420, "hold-original": 240, "backup-app": 420, "backup-relay": 420,
    "check-before-retire": 600, "confirm-original-hold": 120, "retire-original": 420,
    "create-replacement": 480, "install-replacement-app": 3300, "install-replacement-relay": 1500,
    "check-before-restore": 600, "restore-app": 900, "restore-relay": 900, "verify-replacement": 420,
    "stop-local-writers": 240, "cleanup": 420, "audit": 120, "verify-local": 60,
    "disarm-expiry": 60, "verify-expiry-inactive": 60,
}
RESERVE = TEARDOWN_RESERVE + MARGIN
TEARDOWN = ("stop-local-writers", "cleanup", "audit", "verify-local", "disarm-expiry", "verify-expiry-inactive")
MIN_LEASE_SECONDS = RESERVE + sum(bound for step, bound in BOUNDS.items() if step not in TEARDOWN)
STARTED = lease.PRODUCTION_PAIR_STARTED
RESULT = "production-pair-result.json"
RECOVERY_PROOF = lease.PRODUCTION_PAIR_PROOF
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Refused(lease.Rejected):
    pass


def require(condition, reason):
    if not condition:
        raise Refused(reason)


def failure_site(error):
    """Return only implementation file names and line numbers, never values or exception text."""
    site = []
    # Protected adapters deliberately suppress causes. Keep their locations, even
    # for "raise ... from None", without serializing arguments or local variables.
    seen = set()
    while error is not None and id(error) not in seen and len(seen) < 8:
        seen.add(id(error))
        frame = error.__traceback__
        while frame is not None:
            name = Path(frame.tb_frame.f_code.co_filename).name
            if re.fullmatch(r"rehearsal_[a-z_]+[.]py", name):
                site.append([name, frame.tb_lineno])
            frame = frame.tb_next
        error = error.__cause__ if error.__cause__ is not None else error.__context__
    return site[-8:]


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def is_digest(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


@dataclass(frozen=True)
class Plan:
    run: str
    creator_sha256: str
    production_inputs_sha256: str
    baseline_sha256: str
    adapter_sha256: str
    builder_scope: str
    storage_scope: str
    reader_scope: str
    expires_at: int

    def approval_sha256(self):
        return digest({"shape": "production-pair-v1", "plan": asdict(self), "roles": lease.ROLES,
                       "steps": list(BOUNDS.items()), "reserve": RESERVE})

    def check(self, directory, approval, now):
        lease.expected_names(self.run)
        require(directory.name == self.run, "plan run directory mismatch")
        require(all(is_digest(value) for key, value in asdict(self).items()
                    if key.endswith(("sha256", "scope"))), "plan digest or scope malformed")
        require(len({self.builder_scope, self.storage_scope, self.reader_scope}) == 3,
                "storage and recovery reader must have separate scopes")
        require(type(self.expires_at) is int and now + MIN_LEASE_SECONDS <= self.expires_at <= now + 21600,
                "lease expiry outside the approved bounds")
        self.check_window(now)
        require(approval == self.approval_sha256(), "production pair approval mismatch")

    def check_window(self, now):
        require(not window_conflicts(utc(now), utc(self.expires_at + TIMER_CLEANUP_SECONDS)),
                "lease and expiry cleanup overlap a protected window")


@dataclass(frozen=True)
class Preflight:
    inventory: dict
    adapter_sha256: str
    production_inputs_sha256: str
    builder_scope: str
    storage_scope: str
    reader_scope: str
    isolated_and_synthetic: bool
    storage_preflight_passed: bool


@dataclass(frozen=True)
class Host:
    phase: str
    role: str
    server_id: int
    ip_id: int


@dataclass(frozen=True)
class Cohort:
    hosts: tuple[Host, ...]
    inventory: dict


@dataclass(frozen=True)
class Install:
    host: Host
    production_inputs_sha256: str
    disk_sha256: str
    pin_sha256: str
    blank_disk_verified: bool
    writers_held: bool


@dataclass(frozen=True)
class Capture:
    # A canonical digest of each scoped synthetic observation, grouped by host role.
    state: dict
    last_writes: dict
    held_since: int
    writers_stopped: bool


@dataclass(frozen=True)
class Snapshot:
    host: Host
    storage_scope: str
    snapshot_id: str
    repository_config_sha256: str
    escrow_sha256: str
    state_sha256: str
    last_write_at: int
    snapshot_at: int


@dataclass(frozen=True)
class Readback:
    reader_scope: str
    snapshots: tuple[Snapshot, ...]
    full_read_and_reconciled: bool


@dataclass(frozen=True)
class Restored:
    host: Host
    snapshot: Snapshot
    state: dict
    writers_held: bool


@dataclass(frozen=True)
class Acceptance:
    hosts: tuple[Host, ...]
    state: dict
    checks: dict
    peer_reconnected: bool
    write_holds_intact: bool


@dataclass(frozen=True)
class Call:
    plan: Plan
    directory: Path
    step: str
    timeout_seconds: int
    interrupted: Callable[[], bool]
    deadline: float
    monotonic: Callable[[], float]

    def run_child(self, runner, argv, *, env, grace):
        """Run one child within this call's remaining budget using the lease supervisor."""
        if self.interrupted():
            raise InterruptedError
        remaining = self.deadline - self.monotonic()
        require(remaining > 0, "operation has no remaining time")
        # Call output is protocol data. SSH and Restic diagnostics must never enter the parser.
        result = runner.run(argv, remaining, label=self.step, cwd=self.directory, env=env,
                            grace=grace, interrupted=self.interrupted, stdout_only=True)
        if result.reason == "interrupted":
            raise InterruptedError
        require(result.code == 0 and result.reason is None and result.gone, "bounded child failed")
        return result.output


class Operations(Protocol):
    """Trusted, bounded operations; return only after observing each postcondition.

    Mutations use exact run-owned identities. Adapters own process supervision,
    credential handling, and persistent dispatch journals. Each method must honor
    Call.timeout_seconds and stop its work when Call.interrupted becomes true.
    """

    def preflight(self, call: Call) -> Preflight: ...
    def arm_expiry(self, call: Call) -> bool: ...
    def create(self, call: Call, phase: str) -> Cohort: ...
    def install(self, call: Call, host: Host) -> Install: ...
    def seed_and_check(self, call: Call, original: tuple[Host, ...]) -> dict: ...
    def hold_original(self, call: Call, original: tuple[Host, ...]) -> Capture: ...
    def backup(self, call: Call, host: Host, capture: Capture) -> Snapshot: ...
    def readback(self, call: Call, snapshots: tuple[Snapshot, ...]) -> Readback: ...
    def confirm_original_hold(self, call: Call, original: tuple[Host, ...]) -> Capture: ...
    def retire(self, call: Call, original: tuple[Host, ...], capture: Capture, readback: Readback) -> dict: ...
    def restore(self, call: Call, host: Host, snapshot: Snapshot) -> Restored: ...
    def verify_replacement(self, call: Call, replacement: tuple[Host, ...]) -> Acceptance: ...
    def stop_local_writers(self, call: Call) -> bool: ...
    def cleanup(self, call: Call) -> dict: ...
    def audit(self, call: Call) -> dict: ...
    def verify_local(self, call: Call) -> bool: ...
    def disarm_expiry(self, call: Call) -> bool: ...
    def verify_expiry_inactive(self, call: Call) -> bool: ...


def private_json(directory, filename, limit=65536):
    return lease.parse_json(lease.read_private(directory / filename, limit))


def original_binding(directory):
    # Re-read the original review chain rather than proving that the dispatch
    # file alone stayed put while its inputs could have changed.
    lease.reviewed_phase_input(directory, "original")
    return {filename: hashlib.sha256(lease.read_private(directory / filename, 65536)).hexdigest()
            for filename in ("original-input.json", "original/review.json", "original-dispatched.json",
                             "original-created.json")}


def checked_hosts(call, phase, cohort, baseline, originals=()):
    hosts, inventory = cohort.hosts, cohort.inventory
    config, review = lease.reviewed_phase_input(call.directory, phase)
    require(config["run"] == call.plan.run and lease.cohort_roles(config, phase) == lease.ROLES
            and review.get("roles") == list(lease.ROLES) and review["sourceSha256"] == call.plan.creator_sha256
            and review["creates"] == sorted(apply.phase_targets(phase, call.plan.run)),
            "dispatched cohort differs from the production pair approval")
    require(type(hosts) is tuple and all(type(host) is Host for host in hosts)
            and tuple(host.role for host in hosts) == lease.ROLES and all(host.phase == phase for host in hosts),
            "cohort roles or phase differ")
    created = private_json(call.directory, f"{phase}-created.json")
    for kind, key in (("servers", "server_id"), ("primary_ips", "ip_id")):
        ids = [lease.positive_id(getattr(host, key)) for host in hosts]
        require(len(set(ids)) == len(lease.ROLES) and sorted(ids) == sorted(created[kind])
                and all(type(rid) is int for rid in created[kind])
                and all(str(rid) not in baseline[kind] for rid in ids)
                and not set(ids).intersection(getattr(host, key) for host in originals),
                "cohort contains wrong, reused or baseline identities")
    require(set(created) == set(lease.DELETION_ORDER) and created["firewalls"] == created["ssh_keys"] == [],
            "cohort created resources beyond servers and IPv4s")
    owned, collisions = lease.select_owned(call.plan.run, baseline, inventory, "final")
    expected = deepcopy(created)
    expected.update(firewalls=[config["firewallId"]], ssh_keys=[config["sshKeyId"]])
    require(not collisions and apply.ids_by_kind(owned) == {kind: sorted(ids) for kind, ids in expected.items()}
            and apply.without_owned(inventory, owned) == baseline, "live cohort or baseline drifted")
    apply.verify_foundation(owned, private_json(call.directory, "foundation-input.json"), attached=True)
    apply.verify_cohort(owned, inventory, config, created)
    servers = {row["name"]: row for row in owned["servers"]}
    for host in hosts:
        server = servers[f"terrace-r-{call.plan.run}-{phase}-{host.role}"]
        require(server["id"] == host.server_id and server["public_net"]["ipv4"]["id"] == host.ip_id,
                "live role binding rejected")
    return hosts


def check_absence(receipt, run, phase):
    require(receipt.get("run") == run and receipt.get("phase") == phase
            and receipt.get("baselinePreserved") is True and type(receipt.get("absenceReads")) is int
            and receipt["absenceReads"] == 3 and receipt.get("unresolvedDispatches") == [],
            "provider absence proof rejected")
    ids = receipt.get("verifiedAbsent")
    require(type(ids) is dict and set(ids) == set(lease.DELETION_ORDER), "provider absence scope rejected")
    for rows in ids.values():
        require(type(rows) is list and all(type(rid) is int and rid > 0 for rid in rows)
                and rows == sorted(set(rows)), "provider absence IDs rejected")


def check_access(checks):
    require(set(checks) == set(ACCESS_CHECKS) and all(value is True for value in checks.values()),
            "positive or negative access case missing or failed")


def check_capture(capture, seeded_at, now):
    require(type(capture) is Capture and set(capture.state) == set(capture.last_writes) == set(lease.ROLES)
            and capture.writers_stopped is True and type(capture.held_since) is int
            and seeded_at <= capture.held_since <= now,
            "original quiescence evidence rejected")
    for role, keys in ROLE_DATA.items():
        require(set(capture.state[role]) == set(keys) and all(map(is_digest, capture.state[role].values()))
                and type(capture.last_writes[role]) is int
                and seeded_at <= capture.last_writes[role] <= capture.held_since,
                "original state or last covered write rejected")


def distinct_backups(snapshots):
    """Each role has its own snapshot, repository and recovery credential."""
    return all(len({getattr(snapshot, field) for snapshot in snapshots}) == len(snapshots)
               for field in ("snapshot_id", "repository_config_sha256", "escrow_sha256"))


class Workflow:
    def __init__(self, directory, plan, operations, *, now=time.time, monotonic=time.monotonic):
        self.directory = Path(directory)
        self.plan = plan
        self.ops = operations
        self.now = now
        self.monotonic = monotonic
        self.step = None
        self.passed = []
        self.interrupted = False
        self.tearing_down = False
        self.arming_started = False
        self.baseline = None
        self.installs = []
        self.original_review_binding = None
        self.cleanup_failures = []
        self.failures = {}
        self.recovery = None

    def on_signal(self, _signum, _frame):
        if not self.tearing_down:
            self.interrupted = True

    def boundary(self, step, operation, *args, check=None):
        self.step = step
        bound = BOUNDS[step]
        def cancelled():
            return self.interrupted and not self.tearing_down

        require(not cancelled(), "run interrupted")
        if not self.tearing_down:
            require(self.now() + bound + RESERVE <= self.plan.expires_at, "lease cleanup reserve reached")
        deadline = self.monotonic() + bound
        call = Call(self.plan, self.directory, step, bound, cancelled, deadline, self.monotonic)
        value = operation(call, *args)
        require(not cancelled(), "run interrupted")
        require(self.monotonic() <= deadline, "operation exceeded its bound")
        if check:
            check(value)
        self.passed.append(step)
        return value

    def inventory(self, inventory):
        result = lease.baseline_from(inventory)
        owned, collisions = lease.select_owned(self.plan.run, result, inventory, "final")
        require(not collisions and not any(owned.values()) and digest(result) == self.plan.baseline_sha256,
                "provider inventory differs from approved baseline")
        return result

    def ready(self, call):
        self.plan.check_window(self.now())
        self.arming_started = True  # dispatch may complete without an acknowledgement
        require(self.ops.arm_expiry(call) is True, "independent expiry readiness was not verified")
        manifest = private_json(self.directory, "lease.json", 4 * 1024 * 1024)
        require(manifest["schema"] == 1 and manifest["run"] == self.plan.run
                and manifest["expires"] == self.plan.expires_at and manifest["baseline"] == self.baseline,
                "armed lease scope differs from the approved baseline and expiry")

    def cohort(self, phase, originals=()):
        def create(call):
            hosts = checked_hosts(call, phase, self.ops.create(call, phase), self.baseline, originals)
            if phase == "original":
                self.original_review_binding = original_binding(self.directory)
            return hosts

        hosts = self.boundary(f"create-{phase}", create)
        for host in hosts:
            def check_install(proof):
                require(type(proof) is Install and proof.host == host and proof.blank_disk_verified is True
                        and proof.writers_held is True
                        and proof.production_inputs_sha256 == self.plan.production_inputs_sha256
                        and is_digest(proof.disk_sha256) and is_digest(proof.pin_sha256)
                        and all(proof.disk_sha256 != earlier.disk_sha256 and proof.pin_sha256 != earlier.pin_sha256
                                for earlier in self.installs), "production install or fresh identity rejected")
                self.installs.append(proof)

            self.boundary(f"install-{phase}-{host.role}", self.ops.install, host, check=check_install)
        return hosts

    def readback(self, step, snapshots):
        def check(proof):
            require(type(proof) is Readback and proof.reader_scope == self.plan.reader_scope
                    and proof.full_read_and_reconciled is True and proof.snapshots == snapshots,
                    "independent full read and reconciliation rejected")

        return self.boundary(step, self.ops.readback, snapshots, check=check)

    def exercise(self):
        def preflight(value):
            require(type(value) is Preflight and value.isolated_and_synthetic is True
                    and value.storage_preflight_passed is True and all(
                        getattr(value, key) == getattr(self.plan, key) for key in (
                            "adapter_sha256", "production_inputs_sha256", "builder_scope", "storage_scope", "reader_scope"
                        )), "preflight binding, isolation, or offsite storage check rejected")
            self.baseline = self.inventory(value.inventory)

        self.boundary("preflight", self.ops.preflight, check=preflight)
        self.boundary("arm-expiry", self.ready)
        original = self.cohort("original")
        seeded_at = int(self.now())
        self.boundary("seed-and-check", self.ops.seed_and_check, original, check=check_access)
        capture = deepcopy(self.boundary("hold-original", self.ops.hold_original, original,
                                         check=lambda proof: check_capture(proof, seeded_at, self.now())))
        snapshots = []
        for host in original:
            def check_backup(proof):
                require(type(proof) is Snapshot and proof.host == host and proof.storage_scope == self.plan.storage_scope
                        and all(map(is_digest, (proof.snapshot_id, proof.repository_config_sha256, proof.escrow_sha256)))
                        and distinct_backups((*snapshots, proof))
                        and proof.state_sha256 == digest(capture.state[host.role])
                        and type(proof.last_write_at) is int and proof.last_write_at == capture.last_writes[host.role]
                        and type(proof.snapshot_at) is int and capture.held_since <= proof.snapshot_at <= self.now(),
                        "offsite snapshot or covered-write proof rejected")

            snapshots.append(self.boundary(f"backup-{host.role}", self.ops.backup, host, deepcopy(capture),
                                           check=check_backup))
        snapshots = tuple(snapshots)
        readback = self.readback("check-before-retire", snapshots)

        def confirm(proof):
            check_capture(proof, seeded_at, self.now())
            require(proof == capture, "original writes or captured state changed after backup")

        self.boundary("confirm-original-hold", self.ops.confirm_original_hold, original, check=confirm)

        def retired(receipt):
            check_absence(receipt, self.plan.run, "original")
            require(receipt.get("verifiedAbsent") == {
                "servers": sorted(host.server_id for host in original),
                "primary_ips": sorted(host.ip_id for host in original), "firewalls": [], "ssh_keys": [],
            }, "original absence names different resources")

        def dispatch_retirement(call):
            require(original_binding(self.directory) == self.original_review_binding,
                    "original review or cohort evidence changed")
            lease.write_private(self.directory / RECOVERY_PROOF, {
                "schema": 1, "run": self.plan.run, "approvedSha256": self.plan.approval_sha256(),
                "originalBindingSha256": self.original_review_binding,
                "originalHosts": [asdict(host) for host in original],
                "capture": asdict(capture), "independentReadback": asdict(readback),
            })
            if call.interrupted():
                raise InterruptedError
            return self.ops.retire(call, original, deepcopy(capture), readback)

        self.boundary("retire-original", dispatch_retirement, check=retired)
        replacement = self.cohort("replacement", original)
        self.readback("check-before-restore", snapshots)
        for host, snapshot in zip(replacement, snapshots, strict=True):
            def check_restore(proof):
                require(type(proof) is Restored and proof.host == host and proof.snapshot == snapshot
                        and proof.state == capture.state[host.role] and proof.writers_held is True,
                        "replacement restore or write hold rejected")

            self.boundary(f"restore-{host.role}", self.ops.restore, host, snapshot, check=check_restore)

        def accept(proof):
            require(type(proof) is Acceptance and proof.hosts == replacement and proof.state == capture.state
                    and proof.peer_reconnected is True and proof.write_holds_intact is True,
                    "recovered data, peer, or write hold rejected")
            check_access(proof.checks)

        self.boundary("verify-replacement", self.ops.verify_replacement, replacement, check=accept)
        self.recovery = {"heldUntilVerifiedSeconds": int(self.now()) - capture.held_since,
                         "lastCoveredWriteAt": capture.last_writes, "syntheticStateMatched": True}

    def teardown_step(self, step, operation, *, check=None):
        def checked(value):
            if check is None:
                require(value is True, "cleanup verification failed")
            else:
                check(value)

        try:
            self.boundary(step, operation, check=checked)
        except (Exception, SystemExit, KeyboardInterrupt) as exc:
            self.failures[step] = failure_site(exc)
            self.cleanup_failures.append(step)
            return False
        return True

    def final_absence(self, receipt):
        # Arming may have failed before the preparation write. Still require a
        # scoped cleanup receipt and independent inventory before disarming.
        check_absence(receipt, self.plan.run, "final")
        if os.path.lexists(self.directory / "lease.json"):
            private_json(self.directory, "closed.json", 4096)
        known = receipt["verifiedAbsent"]
        if self.baseline is not None:
            require(all(str(rid) not in self.baseline[kind] for kind, ids in known.items() for rid in ids),
                    "cleanup receipt claims baseline identities")
        for phase in ("foundation", *lease.PHASES):
            filename = f"{phase}-created.json"
            if os.path.lexists(self.directory / filename):
                created = private_json(self.directory, filename)
                require(set(created) == set(known) and all(set(created[key]) <= set(known[key]) for key in known),
                        "cleanup did not account for all recorded identities")

    def teardown(self):
        self.tearing_down = True
        stopped = self.teardown_step("stop-local-writers", self.ops.stop_local_writers)
        if stopped and self.arming_started:
            self.teardown_step("cleanup", self.ops.cleanup, check=self.final_absence)
        # Read both independently, even when a preceding cleanup operation failed.
        self.teardown_step("audit", self.ops.audit, check=self.inventory)
        self.teardown_step("verify-local", self.ops.verify_local)
        if self.arming_started and not self.cleanup_failures:
            self.teardown_step("disarm-expiry", self.ops.disarm_expiry)
            self.teardown_step("verify-expiry-inactive", self.ops.verify_expiry_inactive)

    def run(self, approved_sha256):
        """Execute once in a private run directory, with main-thread signal handlers."""
        try:
            lease.private_directory(self.directory)
            require(self.directory == self.directory.resolve(), "run directory must be canonical")
            self.plan.check(self.directory, approved_sha256, self.now())
        except (OSError, ValueError):
            raise Refused("production pair plan or private directory rejected") from None
        require(not any(os.path.lexists(self.directory / filename) for filename in (
            STARTED, RESULT, RECOVERY_PROOF, "lease.json", "closed.json",
            "foundation-created.json", "foundation-dispatched.json",
            *(f"{phase}{suffix}" for phase in lease.PHASES for suffix in (
                "-created.json", "-dispatched.json", "/review.json",
            )),
        )), "production pair directory already has execution evidence")
        previous = {sig: signal.getsignal(sig) for sig in SIGNALS}
        failed = None
        try:
            for sig in previous:
                signal.signal(sig, self.on_signal)
            try:
                lease.write_private(self.directory / STARTED, {"run": self.plan.run, "approvedSha256": approved_sha256})
            except OSError:
                raise Refused("production pair start receipt could not be written") from None
            try:
                self.exercise()
            except (InterruptedError, KeyboardInterrupt):
                failed = self.step
                self.interrupted = True
            except (Exception, SystemExit) as exc:
                failed = self.step
                self.failures[failed] = failure_site(exc)
            finally:
                self.teardown()
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        status = ("teardown-unverified" if self.cleanup_failures else "interrupted" if self.interrupted else
                  "failed" if failed else "passed")
        result = {"run": self.plan.run, "status": status, "failedStep": failed, "passedSteps": self.passed,
                  "teardownFailures": self.cleanup_failures, "recovery": self.recovery,
                  "storageDisposition": "preserve-run-storage"}
        if self.failures:
            result["failedSites"] = self.failures
        try:
            lease.write_private(self.directory / RESULT, result)
        except OSError:
            result["receiptWritten"] = False
            if result["status"] == "passed":
                result["status"] = "evidence-incomplete"
        return result
