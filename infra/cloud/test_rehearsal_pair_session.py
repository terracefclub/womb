"""End-to-end session cleanup with a signed synthetic storage lease and paired outcomes."""

from dataclasses import dataclass, replace
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rehearsal_lease as lease
import rehearsal_pair_session as session
import rehearsal_production_pair as pair
from test_rehearsal_pair_storage_lease import Fixture
from test_rehearsal_lease import inventory, resource
from test_rehearsal_production_pair import START


@dataclass(frozen=True)
class Witness:
    run: str
    host: str
    host_key_sha256: str
    roles: tuple
    paths: tuple
    verified_at: int
    purged: bool


class Host:
    def __init__(self, fixture, endpoint, fault):
        self.fixture = fixture
        self.endpoint = endpoint
        self.fault = fault
        self.prepared = False
        self.purge_attempted = False

    def prepare(self, call):
        assert call.plan.run == self.endpoint.run and not call.interrupted()
        self.prepared = True
        if self.fault == "setup-ack":
            raise TimeoutError
        paths = tuple(f"/srv/terrace-pair/{self.endpoint.run}/repository/{role}" for role in lease.ROLES)
        return Witness(self.endpoint.run, self.endpoint.host,
                       hashlib.sha256(self.endpoint.known_hosts.read_bytes()).hexdigest(),
                       lease.ROLES, paths, START, False)

    def purge(self, call, witness, *, synthetic_only):
        assert self.prepared and call.plan.run == self.endpoint.run and synthetic_only is True
        assert not call.interrupted()
        self.purge_attempted = True
        if self.fault == "purge-ack":
            raise TimeoutError
        return replace(witness, purged=True)


class SessionFixture:
    def __init__(self, root, fault):
        self.fixture = Fixture(root)
        self.fault = fault
        self.root = root
        self.host = None
        self.pair_started = False
        self.audits = 0
        self.plan = self.fixture.plan
        self.session = session.PairSession(self.fixture.lease, storage_review=self.fixture.review,
                                           sftp_factory=self.sftp, compose=self.compose, synthetic_only=True,
                                           now=lambda: START)

    def sftp(self, endpoint):
        self.host = Host(self.fixture, endpoint, self.fault)
        return self.host

    def compose(self, context):
        if self.fault == "interrupt":
            self.session._signal(None, None)
            raise InterruptedError
        if self.fault == "repo-init":
            raise RuntimeError("synthetic initial repository setup refused")
        directory = self.root / self.plan.pair_run
        directory.mkdir(mode=0o700)
        plan = pair.Plan(self.plan.pair_run, pair.digest("creator"), pair.digest("inputs"), context.baseline_sha256,
                         pair.digest("adapter"), pair.digest("builder"), context.storage_scope, pair.digest("reader"),
                         self.plan.pair_expires_at)
        writer = SimpleNamespace(config=SimpleNamespace(run_directory=directory), plan=plan,
                                 approved_sha256=plan.approval_sha256(),
                                 credential_sha256=self.fixture.lease.credential_sha256)
        source_scope = pair.digest("wrong builder") if self.fault == "scope" else plan.builder_scope
        reader = SimpleNamespace(source_scope=source_scope, storage_scope=plan.storage_scope,
                                 reader_scope=plan.reader_scope)
        placement = SimpleNamespace(source=self.plan.builder_cidr, location=self.plan.pair_location)
        return writer, SimpleNamespace(writer=writer, reader=reader, placement=placement)

    def workflow(self, directory, plan, ops, **kwargs):
        assert directory == self.root / self.plan.pair_run and ops.writer.plan == plan
        return SimpleNamespace(run=lambda approval: self.run_pair(plan, approval))

    def run_pair(self, plan, approval):
        assert approval == plan.approval_sha256()
        self.pair_started = True
        if self.fault == "leaked-pair":
            self.fixture.api.data["servers"].append(resource(42, "synthetic-main-run-server"))
        if self.fault == "unverified-pair":
            return {"status": "teardown-unverified", "teardownFailures": ["cleanup"]}
        return {"status": "passed", "teardownFailures": []}

    def run(self):
        if self.fault == "storage-ack":
            self.fixture.fail_after = ("foundation", "apply")
        with (self.fixture.isolated(), patch.object(session.pair, "Workflow", side_effect=self.workflow),
              patch.object(self.fixture.lease, "audit_initial", wraps=self.fixture.lease.audit_initial) as audits):
            result = self.session.run()
        self.audits = audits.call_count
        self.receipt = pair.private_json(self.fixture.directory, session.RESULT)
        return result


class SessionTests(unittest.TestCase):
    def exercise(self, fault=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        fixture = SessionFixture(Path(directory.name).resolve(), fault)
        result = fixture.run()
        self.assertEqual(fixture.receipt, result)
        return fixture, result

    def assert_clean(self, fixture, result, purged):
        self.assertTrue(result["storageDeleted"])
        self.assertTrue(result["initialBaselineVerified"])
        self.assertEqual(result["filePurgeVerified"], purged)
        self.assertFalse(fixture.fixture.armed)
        self.assertEqual(fixture.fixture.api.inventory(), inventory())
        self.assertGreaterEqual(fixture.audits, 2)

    def test_success_reconciles_scoped_storage_then_initial_baseline(self):
        fixture, result = self.exercise()
        self.assertEqual(result["status"], "passed")
        self.assertTrue(fixture.pair_started)
        self.assertTrue(fixture.host.purge_attempted)
        self.assert_clean(fixture, result, True)

    def test_lost_setup_or_purge_ack_is_destroyed_without_file_purge_claim(self):
        for fault, step in (("setup-ack", "prepare-sftp"), ("purge-ack", None)):
            with self.subTest(fault=fault):
                fixture, result = self.exercise(fault)
                self.assertEqual((result["status"], result["failedStep"]), ("failed", step))
                self.assertEqual(fixture.host.purge_attempted, fault == "purge-ack")
                self.assertEqual(result["storagePurgeFailed"], fault == "purge-ack")
                self.assert_clean(fixture, result, False)

    def test_composition_failure_or_interruption_still_purges(self):
        for fault in ("repo-init", "scope", "interrupt"):
            with self.subTest(fault=fault):
                fixture, result = self.exercise(fault)
                expected = "interrupted" if fault == "interrupt" else "failed"
                self.assertEqual((result["status"], result["failedStep"]), (expected, "compose-pair"))
                self.assertFalse(fixture.pair_started)
                self.assert_clean(fixture, result, True)

    def test_pair_inventory_drift_or_unverified_teardown_preserves_expiry(self):
        for fault, expected in (("leaked-pair", "cleanup-storage"), ("unverified-pair", "pair-absence-unverified")):
            with self.subTest(fault=fault):
                fixture, result = self.exercise(fault)
                self.assertEqual(result["status"], "teardown-unverified")
                self.assertEqual(result["teardownFailures"], [expected, "audit-initial-baseline"])
                self.assertFalse(result["storageDeleted"])
                self.assertFalse(fixture.host.purge_attempted)
                self.assertTrue(fixture.fixture.armed)
                self.assertEqual(fixture.audits, 1)

    def test_storage_start_lost_ack_is_audited_after_recovered_cleanup(self):
        fixture, result = self.exercise("storage-ack")
        self.assertEqual((result["status"], result["failedStep"]), ("failed", "start-storage"))
        self.assertIsNone(fixture.host)
        self.assert_clean(fixture, result, False)


if __name__ == "__main__":
    unittest.main()
