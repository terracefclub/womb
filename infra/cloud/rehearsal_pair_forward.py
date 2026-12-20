"""Bind a reviewed storage endpoint to one bounded installed-host SSH command."""

import ipaddress

import rehearsal_lease as lease
import rehearsal_production_pair as pair


GUEST_PORT = 22433
STORAGE_PORT = 22
GUEST_LOOPBACK = "127.0.0.1"

# Refuse a wildcard listener if the installed guest's sshd forwarding policy differs
# from the reviewed profile. OpenSSH has already confirmed the remote bind.
VERIFY_LISTENER = r"""
listeners=$(ss -Hlt 'sport = :22433')
[[ $(awk '{print $4}' <<<"$listeners") == 127.0.0.1:22433 ]]
"""


class PairForward:
    """Supply reverse-forward arguments only for native primary repository calls."""

    def __init__(self, storage_address, storage_scope, *, builder_source_cidr):
        destination = ipaddress.IPv4Address(storage_address)
        source = ipaddress.IPv4Network(builder_source_cidr, strict=True)
        pair.require(str(destination) == storage_address and destination.is_global
                     and str(source) == builder_source_cidr and source.prefixlen == 32 and source.network_address.is_global
                     and source.network_address != destination and pair.is_digest(storage_scope),
                     "reviewed provider storage route rejected")
        self.storage_address = storage_address
        self.storage_scope = storage_scope
        self.builder_source_cidr = builder_source_cidr

    def ssh_arguments(self, call, endpoint):
        if call.interrupted():
            raise InterruptedError
        role = endpoint.host.role
        phase = endpoint.host.phase
        steps = (("seed-and-check", f"backup-{role}") + (("hold-original",) if role == "app" else ())
                 if phase == "original" else (f"restore-{role}",))
        pair.require(role in lease.ROLES and phase in lease.PHASES and call.step in steps
                     and call.plan.storage_scope == self.storage_scope
                     and call.monotonic() < call.deadline and endpoint.address != self.storage_address,
                     "production storage route outside the approved operation")
        return ("-o", "ExitOnForwardFailure=yes", "-R",
                f"{GUEST_LOOPBACK}:{GUEST_PORT}:{self.storage_address}:{STORAGE_PORT}")
