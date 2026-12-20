"""Compose the trusted Linux side of one supervised signed production pair rehearsal."""

from dataclasses import dataclass
import hashlib
from pathlib import Path
import shutil
import time

import rehearsal_lease as lease
from rehearsal_pair_app import PairApp
from rehearsal_pair_forward import PairForward
from rehearsal_pair_hosts import PairHosts, Seeded
from rehearsal_pair_hosts_secrets import PairHostSecrets
from rehearsal_pair_install import read_public
from rehearsal_pair_operations import PairOperations, StorageWitness
from rehearsal_pair_peers import PairPeers
from rehearsal_pair_reader import MAX_EXPECTED
from rehearsal_pair_repository import PairRepository, RoleCredential
from rehearsal_pair_session import PairSession
from rehearsal_pair_sftp_host import ReadOnlyIdentity, SftpHost, WriterIdentity, pinned_ssh_execute
from rehearsal_pair_writer import PairWriter, tool
import rehearsal_production_pair as pair


@dataclass(frozen=True)
class RoleMaterial:
    role: str
    writer_identity: Path
    writer_public_key: bytes
    reader_public_key: bytes
    password_file: Path


@dataclass(frozen=True)
class PreparedPair:
    writer: PairWriter
    host_stage_sha256: str
    relay_ca: Path
    relay_ca_sha256: str
    tailscale: str
    tailscaled: str


def merged_observation(app, relay_state, relay_checks):
    both = app.checks.get("directPrivateAccessDenied") is True and relay_checks.get("directPrivateAccessDenied") is True
    checks = {**app.checks, **relay_checks, "directPrivateAccessDenied": both}
    pair.check_access(checks)
    return {"app": app.state, "relay": relay_state}, checks


class IndependentReader:
    """Delegate the full read to the approved independent machine."""

    def __init__(self, plan, hosts, readback):
        self.source_scope = plan.builder_scope
        self.storage_scope = plan.storage_scope
        self.reader_scope = plan.reader_scope
        self.hosts = hosts
        self.observe = readback

    def readback(self, call, snapshots):
        plan = call.plan
        pair.require((self.source_scope, self.storage_scope, self.reader_scope)
                     == (plan.builder_scope, plan.storage_scope, plan.reader_scope)
                     and call.step in ("check-before-retire", "check-before-restore"),
                     "independent readback scope rejected")
        if call.interrupted():
            raise InterruptedError
        paths = tuple(self.hosts.manifest_path(call, snapshot) for snapshot in snapshots)
        pair.require(len(paths) == len(lease.ROLES) and len(set(paths)) == len(lease.ROLES)
                     and all(isinstance(path, Path) and path == path.resolve()
                             and path.is_relative_to(call.directory) for path in paths),
                     "independent readback needs distinct protected producer manifests")
        digests = [hashlib.sha256(lease.read_private(path, MAX_EXPECTED)).hexdigest() for path in paths]
        result = self.observe(call, snapshots, paths)
        if call.interrupted():
            raise InterruptedError
        pair.require(call.monotonic() < call.deadline and type(result) is pair.Readback
                     and result.reader_scope == self.reader_scope and result.snapshots == snapshots
                     and result.full_read_and_reconciled is True
                     and digests == [hashlib.sha256(lease.read_private(path, MAX_EXPECTED)).hexdigest() for path in paths],
                     "independent readback proof or source manifests differ")
        return result


class OperatorOperations(PairOperations):
    """Extend host cleanup to the isolated builder peers and their pinned forward."""

    def stop_local_writers(self, call):
        try:
            result = super().stop_local_writers(call)
        finally:
            peers_stopped = self.peers.stop_local(call)
        return result and peers_stopped

    def verify_local(self, call):
        try:
            result = super().verify_local(call)
        finally:
            peers_stopped = self.peers.verify_local(call)
        return result and peers_stopped


class PairOperator:
    def __init__(self, storage, *, placement, roles, restic, storage_review, prepare_pair, pair_review,
                 inspect_reader, readback, now=time.time, monotonic=time.monotonic):
        self.storage = storage
        self.placement = placement
        self.roles = tuple(roles)
        pair.require(all(type(role) is RoleMaterial for role in self.roles)
                     and tuple(role.role for role in self.roles) == lease.ROLES
                     and len({path for role in self.roles for path in (role.writer_identity, role.password_file)}) == 4,
                     "operator needs distinct ordered app and relay credentials")
        placement.validate()
        pair.require(placement.location == storage.plan.pair_location and placement.source == storage.plan.builder_cidr
                     and all(callable(fn) for fn in (prepare_pair, pair_review, inspect_reader, readback)),
                     "operator placement or independent controller rejected")
        self.restic = tool(str(restic))
        self.sftp = tool(shutil.which("sftp", path=storage.cfg.child_path))
        self.ssh = tool(shutil.which("ssh", path=storage.cfg.child_path))
        self.prepare_pair = prepare_pair
        self.pair_review = pair_review
        self.inspect_reader = inspect_reader
        self.readback = readback
        self.now = now
        self.monotonic = monotonic
        self.session = PairSession(storage, storage_review=storage_review, sftp_factory=self._sftp_host,
                                   compose=self._compose, synthetic_only=True, now=now, monotonic=monotonic)

    def _sftp_host(self, endpoint):
        writers = tuple(WriterIdentity(row.role, row.writer_public_key) for row in self.roles)
        readers = tuple(ReadOnlyIdentity(row.role, row.reader_public_key) for row in self.roles)
        return SftpHost(endpoint, writers, readers, self._stock_ssh, now=self.now)

    def _require_ssh(self):
        current = shutil.which("ssh")
        pair.require(current is not None and Path(current).resolve() == Path(self.ssh).resolve(),
                     "runtime SSH differs from the reviewed tool")

    def _stock_ssh(self, endpoint, operation, payload, timeout, interrupted):
        self._require_ssh()
        return pinned_ssh_execute(endpoint, operation, payload, timeout, interrupted)

    def _repositories(self, context):
        self._require_ssh()
        endpoint = context.endpoint
        credentials = tuple(RoleCredential(
            role=row.role, username=f"tr-{row.role}-w-{endpoint.run[:8]}", storage_run=endpoint.run,
            storage_host=endpoint.host, identity=row.writer_identity, password_file=row.password_file,
            known_hosts=endpoint.known_hosts, repository=f"repository/{row.role}",
        ) for row in self.roles)
        repositories = PairRepository(endpoint, credentials, self.storage.runner, self.restic,
                                      sftp=self.sftp, now=self.now)
        lifetime = max(0, int(context.deadline - self.monotonic()))
        call = pair.Call(self.storage.plan, self.storage.directory, "initialize-storage", lifetime,
                         context.interrupted, context.deadline, self.monotonic)
        digests = repositories.initialize(call)
        pair.require(type(digests) is dict and set(digests) == set(lease.ROLES)
                     and all(map(pair.is_digest, digests.values())) and len(set(digests.values())) == 2,
                     "initialized role repository config digests rejected")
        return repositories, digests

    def _storage_inspection(self, call, placement, context, repositories, digests):
        self._require_ssh()
        scope = call.plan
        pair.require(placement == self.placement and scope.storage_scope == context.storage_scope
                     and scope.baseline_sha256 == context.baseline_sha256
                     and self.storage.plan.run == context.endpoint.run and scope.run == self.storage.plan.pair_run,
                     "operator offsite preflight outside the paired scope")
        current = self.storage.storage_inventory(call.deadline, call.interrupted)
        pair.require(pair.digest(lease.baseline_from(current)) == context.baseline_sha256
                     and repositories.verify_configs(call) == digests
                     and self.inspect_reader(call, context, dict(digests)) is True,
                     "role storage or independent reader preflight failed")
        pair.require(call.monotonic() < call.deadline and not call.interrupted(), "offsite preflight deadline reached")
        return StorageWitness(scope.builder_scope, scope.storage_scope, scope.reader_scope, True, True)

    def _compose(self, context):
        repositories, digests = self._repositories(context)
        staged = self.prepare_pair(context, dict(digests))
        pair.require(type(staged) is PreparedPair and type(staged.writer) is PairWriter
                     and pair.is_digest(staged.host_stage_sha256), "approved pair preparation rejected")
        writer = staged.writer
        cfg = writer.config
        peers = PairPeers(cfg, writer.runner, relay_ca=staged.relay_ca, relay_ca_sha256=staged.relay_ca_sha256,
                          tailscale=staged.tailscale, tailscaled=staged.tailscaled)
        forward = PairForward(context.endpoint.host, context.storage_scope, builder_source_cidr=self.placement.source)

        def repository_config(call, host, snapshot_id):
            self._require_ssh()
            return repositories.repository_config(call, host, snapshot_id)

        def build_hosts(inventory):
            def seed(call, endpoints):
                observed = app.seed(call, endpoints[0])
                relay, checks = peers.observe_seed(call, endpoints[1].host, endpoints[1].address)
                state, combined = merged_observation(observed, relay, checks)
                return Seeded(state, combined, {"app": observed.observed_at, "relay": int(self.now())})

            def verify(call, endpoints):
                observed = app.observe(call, endpoints[0])
                relay, checks = peers.observe_replacement(call, endpoints[1].host, endpoints[1].address)
                state, combined = merged_observation(observed, relay, checks)
                return pair.Acceptance(tuple(endpoint.host for endpoint in endpoints), state, combined, True, True)

            hosts = PairHosts(cfg, writer.runner, inventory, deploy_secrets=None, observe_seed=seed,
                              observe_replacement=verify, repository_config=repository_config,
                              forward=forward, now=self.now)
            app = PairApp(hosts._ssh, now=self.now)
            seals = PairHostSecrets(cfg.run_directory, staged.host_stage_sha256, hosts.deliver_encrypted)
            targets = writer.installer.targets
            stages = seals.stages()
            pair.require(set(stages) == set(targets) and all(
                target.host_stage == stages[key].stage and read_public(target.host_public) == read_public(stages[key].public)
                for key, target in targets.items()
            ), "sealed host stages differ from the reviewed installer targets")
            hosts.deploy_secrets = seals.deploy_secrets
            return hosts

        def inspect(call, placement):
            return self._storage_inspection(call, placement, context, repositories, digests)

        # PairOperations constructs the scoped host adapter synchronously.
        # Bind the readback port to the host adapter's protected source manifests.
        ops = OperatorOperations(writer, self.placement, hosts=build_hosts, reader=None, inspect_storage=inspect,
                                 await_approval=self.pair_review)
        ops.reader = IndependentReader(writer.plan, ops.hosts, self.readback)
        ops.peers = peers
        return writer, ops

    def run(self):
        return self.session.run()
