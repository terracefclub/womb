"""Exercise the Linux composition with independent-reader and guarded host stand-ins."""

from dataclasses import replace
from pathlib import Path
import shutil
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import rehearsal_lease as lease
import rehearsal_pair_operator as operator
from rehearsal_pair_app import APP_CHECKS
from rehearsal_pair_operations import Placement
from rehearsal_pair_session import Composition
from rehearsal_pair_storage_lease import StorageEndpoint
import rehearsal_production_pair as pair
from test_rehearsal_lease import inventory


STORAGE_RUN = "a" * 32
PAIR_RUN = "b" * 32
DIGESTS = {role: pair.digest(role) for role in lease.ROLES}


class Writer:
    pass


class Repository:
    def __init__(self, endpoint, credentials, _runner, _restic, *, sftp, now):
        assert all(item.storage_host == endpoint.host and item.storage_run == endpoint.run
                   and item.username == f"tr-{item.role}-w-{endpoint.run[:8]}"
                   and item.repository == f"repository/{item.role}"
                   and item.known_hosts == endpoint.known_hosts for item in credentials)
        self.credentials = credentials
        self.calls = []

    def initialize(self, call):
        assert call.step == "initialize-storage" and call.plan.run == STORAGE_RUN
        assert call.directory.name == STORAGE_RUN and call.deadline > call.monotonic()
        self.calls.append(call.step)
        return DIGESTS.copy()

    def verify_configs(self, call):
        assert call.plan.run == PAIR_RUN and call.step == "preflight"
        self.calls.append(call.step)
        return DIGESTS.copy()

    def repository_config(self, call, host, snapshot):
        assert call.step == "backup-" + host.role and pair.is_digest(snapshot)
        return DIGESTS[host.role]


class Hosts:
    def __init__(self, config, _runner, _inventory, **ports):
        self.cfg = config
        self.__dict__.update(ports)

    def manifest_path(self, call, snapshot):
        return call.directory / f"{snapshot.host.role}.manifest"

    def _ssh(self):
        raise AssertionError("test unexpectedly attempted SSH")

    def deliver_encrypted(self):
        raise AssertionError("test unexpectedly delivered encrypted inputs")


class Seals:
    def __init__(self, directory, approved, transfer):
        assert directory.name == PAIR_RUN and pair.is_digest(approved) and callable(transfer)
        self.directory = directory

    def stages(self):
        return {key: SimpleNamespace(stage=self.directory / "-".join(key),
                                     public=self.directory / ("-".join(key) + ".pub"))
                for key in [(phase, role) for phase in lease.PHASES for role in lease.ROLES]}

    def deploy_secrets(self, call, endpoint):
        return (call, endpoint)


class PeerPorts:
    active = set()

    def __init__(self, *_args, **_kwargs):
        self.stops = 0
        self.verifications = 0

    def observe_seed(self, _call, relay, address):
        assert relay.role == "relay" and address == "8.8.8.8"
        return ({name: pair.digest(name) for name in pair.ROLE_DATA["relay"]},
                dict.fromkeys(pair.ACCESS_CHECKS[4:], True))

    observe_replacement = observe_seed

    def stop_local(self, _call):
        self.stops += 1
        return True

    def verify_local(self, _call):
        self.verifications += 1
        return True


class AppPorts:
    def __init__(self, *_args, **_kwargs):
        pass

    def seed(self, _call, endpoint):
        assert endpoint.host.role == "app"
        return SimpleNamespace(state={name: pair.digest(name) for name in pair.ROLE_DATA["app"]},
                               checks=dict.fromkeys(APP_CHECKS, True), observed_at=123)

    observe = seed


class OperatorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name).resolve()
        self.run_directory = self.directory / PAIR_RUN
        self.run_directory.mkdir(mode=0o700)
        self.storage_directory = self.directory / STORAGE_RUN
        self.storage_directory.mkdir(mode=0o700)
        now = time.time()
        self.plan = pair.Plan(PAIR_RUN, pair.digest("creator"), pair.digest("inputs"),
                              pair.digest(lease.baseline_from(inventory())), pair.digest("adapter"),
                              pair.digest("builder"), pair.digest("storage"), pair.digest("reader"), int(now + 21000))
        storage_plan = SimpleNamespace(run=STORAGE_RUN, pair_run=PAIR_RUN,
                                       pair_location="nbg1", builder_cidr="1.1.1.1/32")
        ssh = Path(shutil.which("ssh")).parent
        storage = SimpleNamespace(plan=storage_plan, directory=self.storage_directory, runner=None,
                                  cfg=SimpleNamespace(child_path=str(ssh)), storage_inventory=lambda *_: inventory())
        self.writer = Writer()
        self.writer.plan = self.plan
        self.writer.config = SimpleNamespace(run_directory=self.run_directory)
        self.writer.guard = SimpleNamespace(stop_local_writers=lambda _: True, verify_local=lambda _: True)
        self.writer.runner = None
        self.writer.installer = SimpleNamespace(targets={
            (phase, role): SimpleNamespace(host_stage=self.run_directory / f"{phase}-{role}",
                                          host_public=self.run_directory / f"{phase}-{role}.pub")
            for phase in lease.PHASES for role in lease.ROLES
        })
        roles = tuple(operator.RoleMaterial(role, self.directory / (role + "-id"), b"writer", b"reader",
                                            self.directory / (role + "-password")) for role in lease.ROLES)
        self.readbacks = []
        self.reader_ready = True
        self.app = operator.PairOperator(
            storage, placement=Placement("1.1.1.1/32", "nbg1", "cx23", "cx23"), roles=roles,
            restic=sys.executable, storage_review=lambda *_: None, prepare_pair=self.prepared,
            pair_review=lambda *_: True, inspect_reader=lambda *_: self.reader_ready, readback=self.readback,
        )
        endpoint = StorageEndpoint(STORAGE_RUN, "9.9.9.9", 8, 9, "hel1", self.storage_directory / "id",
                                   self.storage_directory / "pin", int(now + 21600))
        self.context = Composition(endpoint, None, inventory(), self.plan.baseline_sha256, self.plan.storage_scope,
                                   time.monotonic() + 120, lambda: False)
        for role in lease.ROLES:
            lease.write_private(self.run_directory / f"{role}.manifest", {"role": role})

    def prepared(self, context, digests):
        self.assertEqual(digests, DIGESTS)
        self.assertEqual(context, self.context)
        return operator.PreparedPair(self.writer, pair.digest("stage"), self.directory / "ca",
                                     pair.digest("ca"), sys.executable, sys.executable)

    def readback(self, call, snapshots, paths):
        self.assertEqual(tuple(path.name for path in paths), ("app.manifest", "relay.manifest"))
        self.readbacks.append(call.step)
        return pair.Readback(self.plan.reader_scope, snapshots, True)

    def call(self, step):
        return pair.Call(self.plan, self.run_directory, step, pair.BOUNDS[step], lambda: False,
                         time.monotonic() + pair.BOUNDS[step], time.monotonic)

    def compose(self):
        with patch.multiple(operator, PairWriter=Writer, PairRepository=Repository, PairHosts=Hosts,
                            PairHostSecrets=Seals, PairPeers=PeerPorts, PairApp=AppPorts,
                            read_public=lambda path: path.name):
            return self.app._compose(self.context)

    def test_operator_composes_real_operations_with_scoped_repository_and_peer_owners(self):
        writer, ops = self.compose()
        self.assertIs(writer, self.writer)
        self.assertEqual(ops.hosts.forward.storage_address, self.context.endpoint.host)
        self.assertEqual(ops.hosts.deploy_secrets.__self__.directory, self.run_directory)
        witness = ops.inspect_storage(self.call("preflight"), self.app.placement)
        self.assertTrue(witness.storage_preflight_passed)
        first = tuple(SimpleNamespace(host=pair.Host("original", role, i, i + 10), address="8.8.8.8")
                      for i, role in enumerate(lease.ROLES, start=1))
        self.assertTrue(all(ops.hosts.observe_seed(self.call("seed-and-check"), first).checks.values()))
        replacements = tuple(replace(e.host, phase="replacement") for e in first)
        endpoints = tuple(SimpleNamespace(host=host, address="8.8.8.8") for host in replacements)
        accepted = ops.hosts.observe_replacement(self.call("verify-replacement"), endpoints)
        self.assertEqual(accepted.hosts, replacements)
        self.assertTrue(accepted.peer_reconnected)
        self.assertTrue(ops.stop_local_writers(self.call("stop-local-writers")))
        self.assertTrue(ops.verify_local(self.call("verify-local")))
        self.assertEqual((ops.peers.stops, ops.peers.verifications), (1, 1))

    def test_independent_reader_receives_both_protected_manifests_twice(self):
        _, ops = self.compose()
        snapshots = tuple(SimpleNamespace(host=pair.Host("original", role, i, i + 10))
                          for i, role in enumerate(lease.ROLES, start=1))
        for step in ("check-before-retire", "check-before-restore"):
            self.assertTrue(ops.reader.readback(self.call(step), snapshots).full_read_and_reconciled)
        self.assertEqual(self.readbacks, ["check-before-retire", "check-before-restore"])

        def tampered(call, snapshots, paths):
            paths[0].write_text("changed")
            return pair.Readback(self.plan.reader_scope, snapshots, True)

        ops.reader.observe = tampered
        with self.assertRaisesRegex(pair.Refused, "source manifests differ"):
            ops.reader.readback(self.call("check-before-restore"), snapshots)

    def test_missing_reader_preflight_or_wrong_target_refuses_composition(self):
        _, ops = self.compose()
        self.reader_ready = False
        with self.assertRaisesRegex(pair.Refused, "independent reader preflight failed"):
            ops.inspect_storage(self.call("preflight"), self.app.placement)
        stage = self.writer.installer.targets["original", "app"]
        stage.host_stage = self.directory / "different"
        with self.assertRaisesRegex(pair.Refused, "sealed host stages differ"):
            self.compose()

    def test_all_local_writer_groups_are_stopped_even_on_provider_failure(self):
        _, ops = self.compose()

        def refuse(_call):
            raise pair.Refused("synthetic guard failure")

        ops.guard.stop_local_writers = refuse
        with self.assertRaisesRegex(pair.Refused, "synthetic guard failure"):
            ops.stop_local_writers(self.call("stop-local-writers"))
        self.assertEqual(ops.peers.stops, 1)


if __name__ == "__main__":
    unittest.main()
