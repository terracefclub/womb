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

    def inventory(self) -> dict: ...
    def get(self, kind: str, rid: int) -> dict | None: ...
    def delete(self, kind: str, rid: int) -> int | None: ...
    def action_status(self, aid: int) -> str: ...
    def pulumi(self, project, env, args, *, seconds, output=False, failure_receipt=None, targets=(), needles=()): ...


class ProductionProvider:
    """Production transition methods. No transport, credential file or CLI is selected here."""

    def __init__(self, authority: transition.Authority, transport: Transport, *, now=time.time, now_ns=time.time_ns,
                 cleanup_delay=10):
        self.authority = replace(authority, inventory=transport.inventory)
        self.transport = transport
        self.now = now
        self.now_ns = now_ns
        self.cleanup_delay = cleanup_delay

    def retire(self, directory, confirm_held, *, cancelled=None):
        with transition.locked(directory, self.authority, now=self.now) as gate:
            retiring = gate.authorize_retirement(confirm_held)
            return lease.cleanup_locked(self.transport, gate.manifest(), gate.directory, "original", retiring=retiring,
                                        delay=self.cleanup_delay, now=self.now, now_ns=self.now_ns, cancelled=cancelled)

    def preview_replacement(self, directory, *, cancelled=None):
        with transition.locked(directory, self.authority, now=self.now) as gate:
            return self._replacement("preview", gate, cancelled=cancelled)

    def create_replacement(self, directory, approved_review_sha256, *, cancelled=None):
        with transition.locked(directory, self.authority, now=self.now) as gate:
            self._replacement("create", gate, approved_review_sha256, cancelled=cancelled)
            inventory = self.transport.inventory()
            manifest = gate.manifest()
            owned, collision = lease.select_owned(manifest["run"], manifest["baseline"], inventory, "final")
            if collision:
                raise lease.Rejected("replacement identity collision")
            servers = {row["name"]: row for row in owned["servers"]}
            hosts = []
            for role in lease.ROLES:
                server = servers[f"terrace-r-{manifest['run']}-replacement-{role}"]
                hosts.append(pair.Host("replacement", role, server["id"], server["public_net"]["ipv4"]["id"]))
            provider_version = apply.read_json(gate.directory / "project/package.json")["dependencies"]["@pulumi/hcloud"]
            verified = gate.check_replacement_created(tuple(hosts), provider_version)
            return pair.Cohort(verified, inventory)

    def cleanup(self, directory):
        with transition.locked(directory, self.authority, now=self.now) as gate:
            return lease.cleanup_locked(self.transport, gate.manifest(), gate.directory, "final",
                                        delay=self.cleanup_delay, now=self.now, now_ns=self.now_ns)

    def _replacement(self, action, gate, approved_review=None, *, cancelled=None):
        return apply._operate_locked(action, gate.directory, gate.manifest(), "replacement", approved_review,
                                     gate.plan.creator_sha256, api=self.transport, run_pulumi=self.transport.pulumi,
                                     production=gate, now=self.now, cancelled=cancelled)
