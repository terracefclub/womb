"""In-process provider operations for the guarded production pair workflow."""

from dataclasses import replace
import time
from typing import Protocol

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_production_pair as pair
import rehearsal_production_transition as transition


class Transport(Protocol):
    """One provider project and its bounded Pulumi runner, supplied by the caller."""

    @property
    def credential_sha256(self) -> str: ...

    def bind_writer(self, phase: str, action: str) -> None: ...
    def check_create_budget(self, phase: str) -> None: ...
    def inventory(self) -> dict: ...
    def get(self, kind: str, rid: int) -> dict | None: ...
    def delete(self, kind: str, rid: int) -> int | None: ...
    def action_status(self, aid: int) -> str: ...
    def pulumi(self, project, env, args, *, seconds, output=False, failure_receipt=None, targets=(),
               needles=(), dispatch=None): ...


class ProductionProvider:
    """Production transition methods. No transport, credential file or CLI is selected here."""

    def __init__(self, authority: transition.Authority, transport: Transport, *, now=time.time, now_ns=time.time_ns,
                 cleanup_delay=10):
        self.authority = replace(authority, inventory=transport.inventory)
        self.transport = transport
        self.now = now
        self.now_ns = now_ns
        self.cleanup_delay = cleanup_delay

    def preview_foundation(self, directory, *, cancelled=None):
        with self._locked(directory) as gate:
            return self._operate("preview", gate, "foundation", cancelled=cancelled)

    def create_foundation(self, directory, approved_review_sha256, *, cancelled=None):
        with self._locked(directory) as gate:
            self._operate("create", gate, "foundation", approved_review_sha256, cancelled=cancelled)
            return gate.check_foundation_created(self._provider_version(gate))

    def preview_original(self, directory, *, cancelled=None):
        with self._locked(directory) as gate:
            return self._operate("preview", gate, "original", cancelled=cancelled)

    def create_original(self, directory, approved_review_sha256, *, cancelled=None):
        with self._locked(directory) as gate:
            self._operate("create", gate, "original", approved_review_sha256, cancelled=cancelled)
            cohort = self._cohort(gate, "original")
            hosts = gate.check_original_created(cohort, approved_review_sha256, self._provider_version(gate))
            return pair.Cohort(hosts, cohort.inventory)

    def retire(self, directory, confirm_held, *, cancelled=None):
        with self._locked(directory) as gate:
            if cancelled is not None and cancelled():
                raise InterruptedError
            retiring = gate.authorize_retirement(confirm_held)
            return lease.cleanup_locked(self.transport, gate.manifest(), gate.directory, "original", retiring=retiring,
                                        delay=self.cleanup_delay, now=self.now, now_ns=self.now_ns, cancelled=cancelled)

    def preview_replacement(self, directory, *, cancelled=None):
        with self._locked(directory) as gate:
            return self._operate("preview", gate, "replacement", cancelled=cancelled)

    def create_replacement(self, directory, approved_review_sha256, *, cancelled=None):
        with self._locked(directory) as gate:
            self._operate("create", gate, "replacement", approved_review_sha256, cancelled=cancelled)
            cohort = self._cohort(gate, "replacement")
            verified = gate.check_replacement_created(cohort.hosts, self._provider_version(gate))
            return pair.Cohort(verified, cohort.inventory)

    def _cohort(self, gate, phase):
        inventory = self.transport.inventory()
        manifest = gate.manifest()
        owned, collision = lease.select_owned(manifest["run"], manifest["baseline"], inventory, "final")
        if collision:
            raise lease.Rejected("production cohort identity collision")
        servers = {row["name"]: row for row in owned["servers"]}
        hosts = []
        for role in lease.ROLES:
            name = f"terrace-r-{manifest['run']}-{phase}-{role}"
            if name not in servers:
                raise lease.Rejected("verified production cohort identity missing")
            server = servers[name]
            hosts.append(pair.Host(phase, role, server["id"], server["public_net"]["ipv4"]["id"]))
        return pair.Cohort(tuple(hosts), inventory)

    def _provider_version(self, gate):
        return apply.read_json(gate.directory / "project/package.json")["dependencies"]["@pulumi/hcloud"]

    def cleanup(self, directory):
        with self._locked(directory) as gate:
            return lease.cleanup_locked(self.transport, gate.manifest(), gate.directory, "final",
                                        delay=self.cleanup_delay, now=self.now, now_ns=self.now_ns)

    def _locked(self, directory):
        if self.transport.credential_sha256 != self.authority.credential_sha256:
            raise lease.Rejected("provider transport does not match the approved credential")
        return transition.locked(directory, self.authority, now=self.now)

    def _operate(self, action, gate, phase, approved_review=None, *, cancelled=None):
        self.transport.bind_writer(phase, action)
        return apply._operate_locked(action, gate.directory, gate.manifest(), phase, approved_review,
                                     gate.plan.creator_sha256, api=self.transport, run_pulumi=self.transport.pulumi,
                                     production=gate, now=self.now, cancelled=cancelled)
