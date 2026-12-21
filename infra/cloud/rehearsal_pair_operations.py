"""Join the bounded pair writers, SSH operations and independent reader under one workflow."""

from copy import deepcopy
from dataclasses import dataclass
import ipaddress
import os

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_production_pair as pair
import rehearsal_production_transition as transition
from rehearsal_pair_hold import PairHoldVerifier
from rehearsal_pair_install import public_bytes, public_key, rescue
from rehearsal_production_provider import ProductionProvider


@dataclass(frozen=True)
class Placement:
    source: str
    location: str
    app_type: str
    relay_type: str

    def validate(self):
        network = ipaddress.IPv4Network(self.source, strict=True)
        pair.require(str(network) == self.source and network.prefixlen == 32
                     and self.location in transition.INITIAL_LOCATIONS
                     and all(value in transition.INITIAL_SERVER_TYPES for value in (self.app_type, self.relay_type)),
                     "pair placement or operator address rejected")


def bootstrap_key(directory):
    value = public_bytes(directory / "operator-ed25519.pub")
    public_key(value)
    return " ".join(value.decode("ascii").split()[:2])


@dataclass(frozen=True)
class StorageWitness:
    builder_scope: str
    storage_scope: str
    reader_scope: str
    isolated_and_synthetic: bool
    storage_preflight_passed: bool


class PairOperations:
    """One instance per run. Host and reader connections are supplied by the supervised controller."""

    def __init__(self, writer, placement, *, hosts, reader, inspect_storage, await_approval):
        self.writer = writer
        self.guard = writer.guard
        self.placement = placement
        self.reader = reader
        self.inspect_storage = inspect_storage
        self.await_approval = await_approval
        self.host_inventory = None
        self.hosts = hosts(self._host_inventory)
        self.originals = None
        self.original_addresses = None
        self.capture = None
        self.read_proof = None

    def _transport(self, call):
        pair.require(call.plan == self.writer.plan and call.directory == self.writer.config.run_directory,
                     "pair operation outside reviewed scope")
        return self.writer.transport(call.deadline, call.interrupted)

    def _provider(self, transport):
        auth = self.writer.authority(self.guard.expiry_ready, transport.inventory)
        return ProductionProvider(auth, transport)

    def _hold(self, transport):
        return PairHoldVerifier(self.writer.config, self.writer.runner, transport.inventory)

    def _host_inventory(self):
        pair.require(self.host_inventory is not None, "host inventory outside a bounded operation")
        return self.host_inventory()

    def _host(self, call, function, *args):
        pair.require(self.host_inventory is None, "overlapping host operations")
        self.host_inventory = self._transport(call).inventory
        try:
            return function(call, *args)
        finally:
            self.host_inventory = None

    def preflight(self, call):
        self.placement.validate()
        directory = call.directory
        bootstrap_key(directory)
        pair.require(not any(os.path.lexists(directory / name) for name in (
            "lock", "timer-armed.json", "foundation/review.json",
            *(f"{phase}-input.json" for phase in apply.PHASES),
            *(f"{phase}-{role}-bootstrap-nonce" for phase in lease.PHASES for role in lease.ROLES),
        )), "pair requires fresh inputs")
        pair.require(apply.source_sha(directory / "project/rehearsal-create") == call.plan.creator_sha256,
                     "creator staging differs from approval")
        # Observe the off-site path first so inventory timing is the last pre-launch check.
        witness = self.inspect_storage(call, self.placement)
        pair.require(type(witness) is StorageWitness, "offsite preflight witness rejected")
        inputs = self.writer.installer.production_inputs_sha256()
        inventory = self.writer.preflight_inventory(call)
        return pair.Preflight(inventory, self.writer.config.manifest_sha256, inputs, witness.builder_scope,
                              witness.storage_scope, witness.reader_scope, witness.isolated_and_synthetic,
                              witness.storage_preflight_passed)

    def arm_expiry(self, call):
        return self.guard.arm_expiry(call)

    def _stage(self, call, phase, foundation):
        transport = self._transport(call)
        auth = self.writer.authority(self.guard.expiry_ready, transport.inventory)
        with transition.locked(call.directory, auth) as gate:
            gate.manifest()
            pair.require(self.guard.expiry_ready() is True and not call.interrupted()
                         and call.monotonic() < call.deadline, "pair staging interrupted or expiry unavailable")
            key = bootstrap_key(call.directory)
            spec = self.placement
            config = {"phase": phase, "run": call.plan.run}
            if phase == "foundation":
                config.update(sshPublicKey=key, sshCidrs=[spec.source])
            else:
                pair.require(foundation == pair.private_json(call.directory, "foundation-created.json", 4096)
                             and set(foundation) == set(lease.DELETION_ORDER)
                             and foundation["servers"] == foundation["primary_ips"] == []
                             and len(foundation["firewalls"]) == len(foundation["ssh_keys"]) == 1,
                             "foundation identity mismatch")
                location = spec.location if phase == "original" else transition.replacement_location(spec.location)
                config.update(sshKeyId=foundation["ssh_keys"][0], firewallId=foundation["firewalls"][0],
                              image="debian-13", location=location, appType=spec.app_type, relayType=spec.relay_type,
                              bootstrapOperatorPublicKey=key, bootstrapProofs={
                                  role: {"nonceSha256": rescue.write_proof_nonce(
                                      call.directory / f"{phase}-{role}-bootstrap-nonce")}
                                  for role in lease.ROLES})
                apply.bootstrap_material(call.directory, phase, config, probe_only=False)
            if phase in transition.INITIAL_PHASES:
                gate.check_initial_input(phase, config)
            else:
                original, _ = lease.reviewed_phase_input(call.directory, "original")
                pair.require(config == dict(original, phase=phase, bootstrapProofs=config["bootstrapProofs"],
                                            location=transition.replacement_location(original["location"])),
                             "replacement placement differs from original")
            lease.write_private(call.directory / f"{phase}-input.json", config)

    def _create(self, call, phase, foundation=None):
        self._stage(call, phase, foundation)
        reviewed = self.writer.preview(call, phase)
        pair.require(pair.is_digest(reviewed) and self.await_approval(call, phase, reviewed) is True,
                     "external approval absent")
        if call.interrupted():
            raise InterruptedError
        pair.require(call.monotonic() < call.deadline and self.guard.expiry_ready() is True,
                     "approval arrived outside dispatch window")
        # The writer verifies the detached signature again inside the bounded unit.
        return self.writer.apply(call, phase, reviewed)

    def create(self, call, phase):
        pair.require(phase in lease.PHASES and call.step == f"create-{phase}", "pair create scope rejected")
        if phase == "original":
            result = self._create(call, phase, self._create(call, "foundation"))
            self.originals = result.hosts
            self.original_addresses = self._addresses(result)
            return result
        pair.require(self.original_addresses is not None, "missing original address observation")
        result = self._create(call, phase, pair.private_json(call.directory, "foundation-created.json", 4096))
        pair.require(self.original_addresses.isdisjoint(self._addresses(result)),
                     "provider recycled an original address before installation")
        return result

    @staticmethod
    def _addresses(cohort):
        ids = {host.server_id for host in cohort.hosts}
        addresses = {ipaddress.IPv4Address(row["public_net"]["ipv4"]["ip"])
                     for row in cohort.inventory["servers"] if row["id"] in ids}
        pair.require(len(addresses) == len(lease.ROLES) and all(ip.is_global for ip in addresses),
                     "pair requires distinct public addresses")
        return addresses

    def install(self, call, host):
        return self.writer.installer.install(call, host)

    def seed_and_check(self, call, original):
        return self._host(call, self.hosts.seed_and_check, original)

    def hold_original(self, call, original):
        self.capture = deepcopy(self._host(call, self.hosts.hold_original, original))
        return deepcopy(self.capture)

    def backup(self, call, host, capture):
        pair.require(capture == self.capture, "backup capture changed")
        return self._host(call, self.hosts.backup, host, capture)

    def readback(self, call, snapshots):
        if call.step == "check-before-retire":
            self._hold(self._transport(call)).record_after_backup(call, self.originals, deepcopy(self.capture), snapshots)
        else:
            pair.require(call.step == "check-before-restore" and self.read_proof is not None
                         and self.read_proof.snapshots == snapshots, "restore read differs from retirement read")
        result = self.reader.readback(call, snapshots)
        if call.step == "check-before-retire":
            self.read_proof = deepcopy(result)
        return result

    def confirm_original_hold(self, call, original):
        return self._hold(self._transport(call)).confirm_original_hold(call, original)

    def retire(self, call, original, capture, readback):
        pair.require((original, capture, readback) == (self.originals, self.capture, self.read_proof),
                     "retirement evidence changed")
        transport = self._transport(call)
        return self._provider(transport).retire(call.directory, self._hold(transport).retirement_check(call),
                                                cancelled=call.interrupted)

    def restore(self, call, host, snapshot):
        return self._host(call, self.hosts.restore, host, snapshot)

    def verify_replacement(self, call, replacement):
        return self._host(call, self.hosts.verify_replacement, replacement)

    def stop_local_writers(self, call):
        return self.guard.stop_local_writers(call)

    def cleanup(self, call):
        return self._provider(self._transport(call)).cleanup(call.directory)

    def audit(self, call):
        return self._transport(call).inventory()

    def verify_local(self, call):
        return self.guard.verify_local(call)

    def disarm_expiry(self, call):
        return self.guard.disarm_expiry(call)

    def verify_expiry_inactive(self, call):
        return self.guard.verify_expiry_inactive(call)
