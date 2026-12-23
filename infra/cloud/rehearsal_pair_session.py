"""Supervise the disposable offsite host, paired workflow, and both cleanup boundaries."""

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import signal
import time

import rehearsal_lease as lease
import rehearsal_production_pair as pair
from rehearsal_pair_storage_lease import CLEANUP_BUDGET, START_BUDGET, StorageEndpoint


RESULT = "production-pair-session-result.json"
SFTP_SETUP_SECONDS = 150
COMPOSE_SECONDS = 1200
MIN_COMPOSE_SECONDS = 60
PURGE_SECONDS = 110
AUDIT_SECONDS = 80


@dataclass(frozen=True)
class Composition:
    endpoint: StorageEndpoint
    witness: object
    inventory: dict
    baseline_sha256: str
    storage_scope: str
    deadline: float
    interrupted: object


def storage_scope(plan, endpoint, witness):
    return pair.digest({
        "shape": "terrace-production-pair-storage-scope-v1",
        "storagePlan": plan.approval_sha256(),
        "run": endpoint.run,
        "serverId": endpoint.server_id,
        "ipId": endpoint.ip_id,
        "location": endpoint.location,
        "sshPinSha256": witness.host_key_sha256,
        "repositories": witness.paths,
    })


class PairSession:
    """Start one storage lease and one paired workflow, then reconcile both in order."""

    def __init__(self, storage, *, storage_review, sftp_factory, compose, synthetic_only,
                 now=time.time, monotonic=time.monotonic):
        pair.require(synthetic_only is True and all(callable(fn) for fn in (storage_review, sftp_factory, compose)),
                     "session requires synthetic-only scope and established controllers")
        self.storage = storage
        self.review = storage_review
        self.sftp_factory = sftp_factory
        self.compose = compose
        self.now = now
        self.monotonic = monotonic
        self.cancelled = False
        self.cleaning = False

    def _signal(self, _signum, _frame):
        if not self.cleaning:
            self.cancelled = True

    def _interrupted(self):
        return self.cancelled and not self.cleaning

    def _check_running(self, deadline):
        if self._interrupted():
            raise InterruptedError
        pair.require(self.monotonic() < deadline, "paired session deadline reached")

    def _storage_call(self, step, seconds, deadline):
        return pair.Call(self.storage.plan, self.storage.directory, step, seconds, self._interrupted,
                         min(deadline, self.monotonic() + seconds), self.monotonic)

    def _latest_pair_start(self):
        remaining = self.storage.plan.pair_expires_at - self.now() - pair.MIN_LEASE_SECONDS
        return self.monotonic() + remaining

    def _validate_endpoint(self, endpoint):
        plan = self.storage.plan
        run = self.storage.directory
        pair.require(type(endpoint) is StorageEndpoint and endpoint.run == plan.run
                     and endpoint.location == plan.location and endpoint.expires_at == plan.expires_at
                     and endpoint.admin_identity == run / "operator-ed25519"
                     and endpoint.known_hosts == run / "original-relay-bootstrap-known-hosts",
                     "session storage endpoint differs from its independent lease")
        lease.positive_id(endpoint.server_id)
        lease.positive_id(endpoint.ip_id)
        pin = lease.read_private(endpoint.known_hosts, 4096)
        rows = pin.decode("ascii").split()
        pair.require(len(rows) == 3 and rows[:2] == [endpoint.host, "ssh-ed25519"],
                     "session storage pin does not name the observed host")
        return hashlib.sha256(pin).hexdigest()

    def _witness(self, endpoint, value, pin_sha, *, purged):
        expected = tuple(f"/srv/terrace-pair/{endpoint.run}/repository/{role}" for role in lease.ROLES)
        pair.require(value.run == endpoint.run and value.host == endpoint.host and value.roles == lease.ROLES
                     and value.paths == expected and value.host_key_sha256 == pin_sha and value.purged is purged
                     and type(value.verified_at) is int and 0 <= self.now() - value.verified_at <= 60,
                     "fresh SFTP witness differs from the exact storage endpoint")
        return value

    def _composition(self, endpoint, witness):
        deadline = min(self._latest_pair_start(), self.monotonic() + COMPOSE_SECONDS)
        self._check_running(deadline)
        items = self.storage.storage_inventory(deadline, self._interrupted)
        context = Composition(endpoint, witness, items, pair.digest(lease.baseline_from(items)),
                              storage_scope(self.storage.plan, endpoint, witness), deadline, self._interrupted)
        writer, ops = self.compose(context)
        self._check_running(deadline)
        plan = writer.plan
        offsite = self.storage.plan
        reader = ops.reader
        pair.require(type(plan) is pair.Plan and plan.run == offsite.pair_run
                     and plan.expires_at == offsite.pair_expires_at and plan.baseline_sha256 == context.baseline_sha256
                     and plan.storage_scope == context.storage_scope and ops.writer is writer
                     and ops.placement.location == offsite.pair_location and ops.placement.source == offsite.builder_cidr
                     and writer.credential_sha256 == self.storage.credential_sha256
                     and reader.source_scope == plan.builder_scope and reader.storage_scope == plan.storage_scope
                     and reader.reader_scope == plan.reader_scope and writer.approved_sha256 == plan.approval_sha256(),
                     "paired workflow and offsite storage composition differ from their approvals")
        directory = Path(writer.config.run_directory)
        pair.require(lease.private_directory(directory) == directory.resolve()
                     and directory.name == offsite.pair_run and directory != self.storage.directory
                     and not directory.is_relative_to(self.storage.directory)
                     and not self.storage.directory.is_relative_to(directory), "paired workspace overlaps storage lease")
        plan.check(directory, writer.approved_sha256, self.now())
        return writer, ops

    def _workflow(self, endpoint, witness):
        """Bind the work to the prepared storage host. Calling the result runs it."""
        writer, ops = self._composition(endpoint, witness)
        return lambda: pair.Workflow(writer.config.run_directory, writer.plan, ops, now=self.now,
                                     monotonic=self.monotonic).run(writer.approved_sha256)

    def _close(self, result, endpoint, sftp, witness, pin_sha, pair_entered):
        deadline = self.monotonic() + CLEANUP_BUDGET
        cleanup_failures = result["teardownFailures"]
        paired = result["pair"]
        claimed = self.storage.guard.claimed
        if claimed and self.storage.cleanup_proof is None:
            if pair_entered and (paired is None or paired["teardownFailures"]):
                cleanup_failures.append("pair-absence-unverified")
            elif (self.storage.directory / "lease.json").is_file():
                try:
                    if endpoint is not None:
                        self.storage.storage_inventory(min(deadline, self.monotonic() + AUDIT_SECONDS),
                                                       self._interrupted)
                    if witness is not None:
                        call = self._storage_call("purge-storage", PURGE_SECONDS, deadline)
                        try:
                            observed = sftp.purge(call, witness, synthetic_only=True)
                            self._witness(endpoint, observed, pin_sha, purged=True)
                            result["filePurgeVerified"] = True
                        except (Exception, KeyboardInterrupt, SystemExit) as exc:
                            result.setdefault("failedSites", {})["purge-storage"] = pair.failure_site(exc)
                            result["storagePurgeFailed"] = True
                    self.storage.cleanup(deadline, self._interrupted, purge_verified=result["filePurgeVerified"],
                                         discard_synthetic_host=endpoint is not None)
                except (Exception, KeyboardInterrupt, SystemExit) as exc:
                    result.setdefault("failedSites", {})["cleanup-storage"] = pair.failure_site(exc)
                    cleanup_failures.append("cleanup-storage")
            else:
                cleanup_failures.append("storage-manifest-unavailable")
        result["storageDeleted"] = self.storage.cleanup_proof is not None
        try:
            self.storage.audit_initial(self.monotonic() + AUDIT_SECONDS, self._interrupted)
            result["initialBaselineVerified"] = True
        except (Exception, KeyboardInterrupt, SystemExit) as exc:
            result.setdefault("failedSites", {})["audit-initial-baseline"] = pair.failure_site(exc)
            cleanup_failures.append("audit-initial-baseline")

    def run(self):
        """Run under a main-thread signal supervisor and retain protected evidence for every exit."""
        directory = self.storage.directory
        pair.require(lease.private_directory(directory) == directory.resolve()
                     and not os.path.lexists(directory / RESULT), "session needs a fresh private storage workspace")
        result = {"run": self.storage.plan.pair_run, "storageRun": self.storage.plan.run, "pair": None,
                  "failedStep": None, "teardownFailures": [], "filePurgeVerified": False,
                  "storagePurgeFailed": False, "storageDeleted": False, "initialBaselineVerified": False}
        endpoint = sftp = witness = pin_sha = None
        pair_entered = False
        step = "start-storage"
        previous = {sig: signal.getsignal(sig) for sig in pair.SIGNALS}
        try:
            for sig in previous:
                signal.signal(sig, self._signal)
            try:
                latest = self._latest_pair_start()
                pair.require(self.monotonic() + START_BUDGET + SFTP_SETUP_SECONDS + MIN_COMPOSE_SECONDS <= latest,
                             "session does not fit the approved storage and pair windows")
                endpoint = self.storage.start(self.monotonic() + START_BUDGET + 5, self._interrupted, self.review)
                pin_sha = self._validate_endpoint(endpoint)
                step = "prepare-sftp"
                sftp = self.sftp_factory(endpoint)
                pair.require(sftp.endpoint == endpoint, "SFTP controller is bound to a different host")
                setup_deadline = self._latest_pair_start() - MIN_COMPOSE_SECONDS
                self._check_running(setup_deadline)
                call = self._storage_call(step, SFTP_SETUP_SECONDS, setup_deadline)
                witness = self._witness(endpoint, sftp.prepare(call), pin_sha, purged=False)
                step = "compose-pair"
                workflow = self._workflow(endpoint, witness)
                step = "paired-workflow"
                self._check_running(self._latest_pair_start())
                pair_entered = True
                result["pair"] = workflow()
            except (KeyboardInterrupt, InterruptedError):
                self.cancelled = True
                result["failedStep"] = step
            except (Exception, SystemExit) as exc:
                result.setdefault("failedSites", {})[step] = pair.failure_site(exc)
                result["failedStep"] = step
            finally:
                self.cleaning = True
                self._close(result, endpoint, sftp, witness, pin_sha, pair_entered)
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        status = result["pair"]["status"] if result["pair"] else "failed"
        if self.cancelled:
            status = "interrupted"
        if result["failedStep"] is not None and status == "passed":
            status = "failed"
        if status == "passed" and (not result["filePurgeVerified"] or not result["storageDeleted"]):
            status = "failed"
        if result["teardownFailures"]:
            status = "teardown-unverified"
        result["status"] = status
        try:
            lease.write_private(directory / RESULT, result)
        except OSError:
            result["receiptWritten"] = False
            if result["status"] == "passed":
                result["status"] = "evidence-incomplete"
        return result
