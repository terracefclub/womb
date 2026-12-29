#!/usr/bin/env python3
"""Acquire one leased, second-site stock Debian host for synthetic pair backups."""

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields, replace
import fcntl
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import shutil
import signal
import stat
import sys
import time

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_pair_guard as guard
from rehearsal_pair_install import STOP_ALLOWANCE, refresh_binding, rescue
from rehearsal_pair_writer import (absolute, approval_key, exact_keys, require, tool, tool_path,
                                   verify_signature)
import rehearsal_production_pair as pair
from rehearsal_production_transition import INITIAL_SERVER_TYPES, protected
from rehearsal_provider_transport import ProviderTransport
import rehearsal_timer as timer


NAMESPACE = "terrace-storage-lease-v1"
STARTED = "production-storage-started.json"
EXPOSED = "production-storage-exposed.json"
PHASES = ("foundation", "original")
SITES = {"fsn1": "DE", "nbg1": "DE", "hel1": "FI"}
START_BUDGET = 1500
CLEANUP_BUDGET = 600
STOCK_PROOF_SECONDS = 320
BINDING_OBSERVATION_SECONDS = 80
DRIVER_KEYS = {"run_directory", "source", "python", "credential_file", "manifest_sha256",
               "sudo", "unit_path", "child_path", "ssh_keygen"}
BOUNDS = {"start": START_BUDGET, "cleanup": CLEANUP_BUDGET}


@dataclass(frozen=True)
class StoragePlan:
    run: str
    pair_run: str
    pair_location: str
    location: str
    server_type: str
    builder_cidr: str
    reader_cidr: str
    baseline_sha256: str
    creator_sha256: str
    adapter_sha256: str
    operator_public_key: str
    nonce_sha256: str
    pair_expires_at: int
    expires_at: int

    def approval_sha256(self):
        return pair.digest({"shape": NAMESPACE, "plan": asdict(self), "bounds": BOUNDS,
                            "expiryCleanup": driver.TIMER_CLEANUP_SECONDS})

    def check(self):
        lease.expected_names(self.run)
        lease.expected_names(self.pair_run)
        require(self.run != self.pair_run and self.location in SITES and self.pair_location in SITES
                and SITES[self.location] != SITES[self.pair_location]
                and self.server_type in INITIAL_SERVER_TYPES, "offsite storage placement rejected")
        for cidr in (self.builder_cidr, self.reader_cidr):
            net = ipaddress.IPv4Network(cidr, strict=True)
            require(str(net) == cidr and net.prefixlen == 32 and net.is_global,
                    "storage SSH requires a canonical public /32")
        require(all(pair.is_digest(getattr(self, key)) for key in (
                    "baseline_sha256", "creator_sha256", "adapter_sha256", "nonce_sha256"))
                and type(self.pair_expires_at) is int and type(self.expires_at) is int
                # The pair's expiry cleanup ends before the storage expires, even at the timer's worst case. The
                # storage's own expiry timer then has all of the same time (check_window).
                and self.expires_at >= self.pair_expires_at + driver.TIMER_CLEANUP_SECONDS,
                "storage approval digests or cleanup reserve rejected")
        approval_key(self.operator_public_key)

    def check_window(self, now, *, starting):
        create_reserve = START_BUDGET if starting else 0
        require(now + create_reserve + pair.MIN_LEASE_SECONDS <= self.pair_expires_at
                and self.expires_at <= now + 21600
                and not driver.window_conflicts(driver.utc(now),
                                                driver.utc(self.expires_at + driver.TIMER_CLEANUP_SECONDS)),
                "storage, pair or expiry cleanup exceeds the available window")


@dataclass(frozen=True)
class StorageEndpoint:
    run: str
    host: str
    server_id: int
    ip_id: int
    location: str
    admin_identity: Path
    known_hosts: Path
    expires_at: int


def storage_approval_message(plan, phase, review_sha256):
    require(type(plan) is StoragePlan and phase in PHASES and pair.is_digest(review_sha256),
            "storage preview approval scope rejected")
    return (json.dumps({"schema": 1, "run": plan.run, "phase": phase, "action": "apply",
                        "planSha256": plan.approval_sha256(), "reviewSha256": review_sha256},
                       sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


@contextmanager
def storage_lock(directory):
    fd = os.open(directory / "lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r+b") as lock:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600, "storage lease lock rejected")
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


class StorageLease:
    """One independent disposable lease around a leased production pair."""

    def __init__(self, config_path, config_sha256, runner):
        self.path = absolute(str(config_path))
        self.sha = config_sha256
        settings_dir = lease.private_directory(self.path.parent)
        require(self.path == self.path.resolve(), "storage configuration path must be canonical")
        doc = self._load()
        exact_keys(doc, {"schema", "plan", "approved_sha256", "credential_sha256", "config", "approval_public_key"})
        require(type(doc["schema"]) is int and doc["schema"] == 1, "storage configuration schema rejected")
        exact_keys(doc["plan"], {f.name for f in fields(StoragePlan)})
        self.plan = StoragePlan(**doc["plan"])
        self.plan.check()
        self.approved_sha256 = doc["approved_sha256"]
        self.credential_sha256 = doc["credential_sha256"]
        self.approver = approval_key(doc["approval_public_key"])
        require(self.approved_sha256 == self.plan.approval_sha256() and pair.is_digest(self.credential_sha256)
                and self.approver != approval_key(self.plan.operator_public_key), "storage authority rejected")
        values = doc["config"]
        exact_keys(values, DRIVER_KEYS)
        tool_path(values["unit_path"])
        tool_path(values["child_path"])
        self.pulumi = tool(shutil.which("pulumi", path=values["unit_path"]))
        self.cfg = driver.Config(**{**values, **{key: tool(values[key]) for key in ("python", "sudo", "ssh_keygen")},
                                    **{key: absolute(values[key]) for key in (
                                        "run_directory", "source", "credential_file",
                                    )}})
        self.directory = self.cfg.run_directory
        require(lease.private_directory(self.directory) == self.directory.resolve()
                and self.directory.name == self.plan.run and settings_dir.parent == self.directory.parent
                and settings_dir != self.directory
                and self.cfg.source == self.cfg.source.resolve(strict=True)
                and self.cfg.source.is_dir() and not self.directory.is_relative_to(self.cfg.source)
                and not self.cfg.source.is_relative_to(self.directory)
                and self.cfg.manifest_sha256 == self.plan.adapter_sha256, "storage config paths or source pin rejected")
        self.runner = runner
        self.cleanup_proof = None
        self.guard = guard.PairGuard(self.cfg, runner, self.plan, self.credential_sha256)
        self.writers = [guard._writer_unit(self.plan.run, phase, action)
                        for phase in PHASES for action in ("preview", "apply")]

    def _load(self):
        raw = lease.read_private(self.path, 65536)
        require(pair.is_digest(self.sha) and hashlib.sha256(raw).hexdigest() == self.sha,
                "storage configuration pin rejected")
        return lease.parse_json(raw)

    def _started(self):
        return {"run": self.plan.run, "planSha256": self.approved_sha256, "configSha256": self.sha}

    def _current(self):
        self._load()
        self.guard._inputs()
        require(pair.private_json(self.directory, STARTED) == self._started(), "storage start receipt rejected")
        return self.guard._manifest()

    def _api(self, deadline, cancelled):
        return ProviderTransport(self.directory, self.cfg.credential_file, self.credential_sha256,
                                 pulumi_binary=self.pulumi, tool_path=self.cfg.unit_path, deadline=deadline,
                                 cancelled=cancelled, runner=self.runner)

    def _call(self, step, deadline, cancelled):
        require(math.isfinite(deadline) and callable(cancelled) and time.monotonic() < deadline,
                "storage supervisor deadline rejected")
        return pair.Call(self.plan, self.directory, step, BOUNDS[step], cancelled,
                         min(deadline, time.monotonic() + BOUNDS[step]), time.monotonic)

    def _phase_input(self, phase):
        key = approval_key(self.plan.operator_public_key)
        common = {"run": self.plan.run, "phase": phase}
        if phase == "foundation":
            return {**common, "sshPublicKey": key, "sshCidrs": sorted({self.plan.builder_cidr, self.plan.reader_cidr})}
        ids = pair.private_json(self.directory, "foundation-created.json")
        require(set(ids) == set(lease.DELETION_ORDER) and ids["servers"] == ids["primary_ips"] == []
                and len(ids["firewalls"]) == len(ids["ssh_keys"]) == 1, "storage foundation identity rejected")
        return {**common, "sshKeyId": lease.positive_id(ids["ssh_keys"][0]),
                "firewallId": lease.positive_id(ids["firewalls"][0]), "image": "debian-13",
                "location": self.plan.location, "appType": self.plan.server_type, "relayType": self.plan.server_type,
                "probeOnly": True, "bootstrapOperatorPublicKey": key,
                "bootstrapProofs": {"relay": {"nonceSha256": self.plan.nonce_sha256}}}

    def _approval(self, phase, review_sha256, deadline):
        _, actual = protected(self.directory, f"{phase}/review.json")
        require(review_sha256 == actual, "storage review differs from its exact preview")
        verify_signature(self.cfg, self.approver, self.path.parent / f"{phase}-approval.sig", NAMESPACE,
                         storage_approval_message(self.plan, phase, review_sha256), deadline)

    def _writer(self, phase, action, deadline, review_sha256, cancelled):
        require(phase in PHASES and action in ("preview", "apply")
                and math.isfinite(deadline) and time.monotonic() < deadline, "storage writer scope rejected")
        guard.verify_writer_identity(self.plan.run, phase, action, user=self.cfg.user)
        self.plan.check_window(time.time(), starting=False)
        manifest = self._current()
        require(apply.read_json(self.directory / f"{phase}-input.json", 4096) == self._phase_input(phase),
                "storage phase does not match the approved stock scope")
        if action == "apply":
            self._approval(phase, review_sha256, deadline)
        else:
            require(review_sha256 is None, "storage preview approval rejected")
        timer.check_ready(self.directory, manifest, self.cfg.credential_file)
        token = lease.read_private(self.cfg.credential_file, 4096).strip()
        with storage_lock(self.directory):
            # Check scope again under the same lock as the expiry service and apply engine.
            require(self._current() == manifest and not os.path.lexists(self.directory / "closed.json")
                    and apply.read_json(self.directory / f"{phase}-input.json", 4096) == self._phase_input(phase),
                    "storage lease or input changed")
            if cancelled():
                raise InterruptedError
            apply._operate_locked(
                "create" if action == "apply" else "preview", self.directory, manifest, phase, review_sha256,
                self.plan.creator_sha256, api=lease.Api(token.decode("ascii")), run_pulumi=apply.pulumi,
                provider_token=token.decode("ascii"), cancelled=cancelled,
                check_ready=lambda: timer.check_ready(self.directory, manifest, self.cfg.credential_file),
            )

    def _dispatch(self, call, phase, action, approval=None):
        cutoff = min(call.deadline - 25, call.monotonic() + 240)
        if action == "apply":
            self._approval(phase, approval, cutoff)
        argv = self.cfg.py("infra", "cloud", "rehearsal_pair_storage_lease.py") + [
            str(self.path), self.sha, phase, action, repr(cutoff),
        ]
        if approval is not None:
            argv.append(approval)
        writer_call = pair.Call(call.plan, call.directory, call.step, call.timeout_seconds,
                                call.interrupted, min(call.deadline, cutoff + 25), call.monotonic)
        self.guard._command(writer_call, guard.bounded_writer_unit(self.cfg, phase, action, argv))

    def _create(self, call, phase, review):
        lease.write_private(self.directory / f"{phase}-input.json", self._phase_input(phase))
        self._dispatch(call, phase, "preview")
        _, actual = protected(self.directory, f"{phase}/review.json")
        review(phase, actual, call.deadline - 25)
        self._dispatch(call, phase, "apply", actual)
        return pair.private_json(self.directory, f"{phase}-created.json", 4096)

    def _prepare(self, call):
        self.plan.check_window(time.time(), starting=True)
        require(not any(os.path.lexists(self.directory / name) for name in (
            STARTED, EXPOSED, "lease.json", "lock", "closed.json", "timer-armed.json",
            "foundation-input.json", "original-input.json", "foundation", "original",
        )), "storage lease directory already used")
        self._load()
        self.guard._inputs()
        require(apply.source_sha(self.directory / "project/rehearsal-create") == self.plan.creator_sha256,
                "storage creator source drift")
        rescue.proof_nonce(self.directory, "original-relay", self.plan.nonce_sha256)
        lease.read_private(self.directory / "operator-ed25519", 16384)
        key_line = self.guard._command(call, [self.cfg.ssh_keygen, "-y", "-P", "", "-f",
                                             str(self.directory / "operator-ed25519")]).decode("ascii").strip()
        require(approval_key(key_line) == approval_key(self.plan.operator_public_key),
                "stock operator key differs from the reviewed storage key")
        self.guard._absent(call, self.guard.writers + self.guard.expiry)
        inventory = self._api(call.deadline, call.interrupted).inventory()
        require(pair.digest(lease.baseline_from(inventory)) == self.plan.baseline_sha256,
                "initial storage provider inventory differs from its approved baseline")
        lease.write_private(self.directory / STARTED, self._started())
        self.guard.claimed = True
        self.guard._tool(call, "rehearsal_lease.py", "prepare", "--run", self.plan.run,
                         "--expires", str(self.plan.expires_at))
        self._current()
        self.guard._tool(call, "rehearsal_timer.py", "arm")
        self.guard._tool(call, "rehearsal_timer.py", "ready")
        self.guard.armed = True

    def _inventory(self, deadline, cancelled, *, complete):
        manifest = self._current()
        items = self._api(deadline, cancelled).inventory()
        owned, collision = lease.select_owned(self.plan.run, manifest["baseline"], items, "final")
        require(not collision and apply.without_owned(items, owned) == manifest["baseline"],
                "storage or paired provider baseline drift")
        if complete:
            foundation = pair.private_json(self.directory, "foundation-created.json")
            created = pair.private_json(self.directory, "original-created.json")
            expected = {"servers": created["servers"], "primary_ips": created["primary_ips"],
                        "firewalls": foundation["firewalls"], "ssh_keys": foundation["ssh_keys"]}
            require(all(type(ids) is list and len(ids) == 1 for ids in expected.values())
                    and apply.ids_by_kind(owned) == expected, "storage provider identities differ from creation")
            apply.verify_foundation(owned, self._phase_input("foundation"), attached=True)
            apply.verify_cohort(owned, items, self._phase_input("original"), created)
        return items, owned

    def storage_inventory(self, deadline, cancelled):
        """Return the exact live storage-plus-baseline inventory for the paired lease."""
        return self._inventory(deadline, cancelled, complete=True)[0]

    def audit_initial(self, deadline, cancelled):
        """Read the initial baseline with a fresh bounded provider session."""
        final = self._api(deadline, cancelled).inventory()
        require(pair.digest(lease.baseline_from(final)) == self.plan.baseline_sha256,
                "independent initial baseline readback disagrees")
        return final

    def _refresh_binding(self, call):
        with storage_lock(self.directory):
            manifest = self._current()
            api = self._api(min(call.deadline, call.monotonic() + BINDING_OBSERVATION_SECONDS), call.interrupted)
            binding = apply.observe_server(api, self.directory, manifest, "original", "relay")
            if any(self.directory.glob("original-relay-binding-*.json")):
                previous = rescue.lease_binding(self.directory, "original", "relay", time.time())
                require(previous == {key: value for key, value in binding.items() if key != "observedAt"},
                        "storage provider binding changed")
            if call.interrupted():
                raise InterruptedError
            lease.write_private(self.directory / f"original-relay-binding-{time.time_ns()}.json", binding)

    def _pin(self, call):
        self._refresh_binding(call)
        pin = self.cfg.py("infra", "nixos", "stock_kexec.py") + [
            str(self.directory), "original", "relay", "--pin-proof",
        ]
        pin_call = replace(call, deadline=min(call.deadline,
                                              call.monotonic() + STOCK_PROOF_SECONDS + STOP_ALLOWANCE))

        def refresh(abort):
            # ProviderTransport forks only in a single-threaded main process.
            deadline = min(pin_call.deadline, call.monotonic() + BINDING_OBSERVATION_SECONDS + STOP_ALLOWANCE)
            child = self.cfg.py("infra", "cloud", "rehearsal_pair_storage_lease.py") + [
                str(self.path), self.sha, "original", "refresh-binding", str(deadline - STOP_ALLOWANCE),
            ]
            self.guard._command(replace(call, deadline=deadline, interrupted=abort), child, foreground=False)

        with refresh_binding(call.interrupted, refresh) as abort:
            self.guard._command(replace(pin_call, interrupted=abort), pin)
        self._refresh_binding(call)
        binding, _, _, _ = rescue.bootstrap_authority(self.directory, "original", "relay")
        _, owned = self._inventory(call.deadline, call.interrupted, complete=True)
        row, = owned["servers"]
        primary, = owned["primary_ips"]
        require((row["id"], row["public_net"]["ipv4"]["id"], primary["ip"]) ==
                (binding["serverId"], primary["id"], binding["ipv4"]), "storage SSH and live provider IDs differ")
        return StorageEndpoint(self.plan.run, binding["ipv4"], row["id"], primary["id"], self.plan.location,
                               self.directory / "operator-ed25519",
                               self.directory / "original-relay-bootstrap-known-hosts", self.plan.expires_at)

    def start(self, deadline, cancelled, review):
        """Prepare the baseline, arm expiry and acquire the independently signed stock host."""
        call = self._call("start", deadline, cancelled)
        require(call.deadline - call.monotonic() >= START_BUDGET - 1 and callable(review),
                "complete storage acquisition budget required")
        try:
            self._prepare(call)
            for phase in PHASES:
                self._create(call, phase, review)
            endpoint = self._pin(call)
            lease.write_private(self.directory / EXPOSED, {"run": self.plan.run, "serverId": endpoint.server_id})
            return endpoint
        except (Exception, KeyboardInterrupt):
            if self.guard.claimed and (self.directory / "lease.json").exists():
                try:
                    self.cleanup(time.monotonic() + CLEANUP_BUDGET, lambda: False)
                except (Exception, KeyboardInterrupt):
                    # An ambiguous provider operation remains covered by independent expiry.
                    pass
            raise

    def cleanup(self, deadline, cancelled, *, purge_verified=False, discard_synthetic_host=False):
        """Delete scoped storage with a verified purge or explicit synthetic-only fallback."""
        if self.cleanup_proof is not None:
            return self.cleanup_proof
        call = self._call("cleanup", deadline, cancelled)
        manifest = self._current()
        require(not os.path.lexists(self.directory / EXPOSED) or purge_verified is True
                or discard_synthetic_host is True,
                "storage repositories have no verified synthetic purge")
        for unit in self.writers:
            state = self.guard._command(call, [driver.SYSTEMCTL, "show", unit, "--property=LoadState", "--value"])
            if state != b"not-found\n":
                require(state == b"loaded\n", "storage writer state unknown")
                self.guard._command(call, [self.cfg.sudo, "-n", driver.SYSTEMCTL, "stop", unit], stopping=True)
        self.guard._settled(call)
        self.guard._absent(call, self.guard.writers)
        self._inventory(call.deadline, call.interrupted, complete=False)
        self.guard._tool(call, "rehearsal_lease.py", "cleanup")
        receipts = sorted(self.directory.glob("final-absence-*.json"))
        require(bool(receipts), "storage cleanup has no absence receipt")
        proof = pair.private_json(self.directory, receipts[-1].name)
        pair.check_absence(proof, self.plan.run, "final")
        final = self.audit_initial(call.deadline, call.interrupted)
        require(lease.baseline_from(final) == manifest["baseline"], "independent storage baseline readback disagrees")
        if os.path.lexists(self.directory / "timer-armed.json"):
            self.guard._tool(call, "rehearsal_timer.py", "disarm")
        self.guard._absent(call, self.guard.expiry + self.guard.writers)
        self.guard.armed = False
        self.cleanup_proof = proof
        return proof


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error=False)
    parser.add_argument("config_path")
    parser.add_argument("config_sha256")
    parser.add_argument("phase", choices=PHASES)
    parser.add_argument("action", choices=("preview", "apply", "refresh-binding"))
    parser.add_argument("deadline", type=float)
    parser.add_argument("review_sha256", nargs="?")
    os.umask(0o077)
    interrupted = False

    def stop(_signal, _frame):
        nonlocal interrupted
        interrupted = True

    args = None
    try:
        args, extra = parser.parse_known_args(argv)
        require(not extra and sys.platform == "linux", "storage writer arguments or operating system rejected")
        for sig in pair.SIGNALS:
            signal.signal(sig, stop)
        storage = StorageLease(args.config_path, args.config_sha256, driver.Runner())
        if args.action == "refresh-binding":
            require(args.phase == "original" and args.review_sha256 is None, "storage refresh scope rejected")
            storage._refresh_binding(storage._call("start", args.deadline, lambda: interrupted))
        else:
            storage._writer(args.phase, args.action, args.deadline, args.review_sha256, lambda: interrupted)
    except (Exception, KeyboardInterrupt) as exc:
        if args is not None:
            try:
                directory = lease.private_directory(Path(args.config_path).parent)
                lease.write_private(directory / f"{args.phase}-{args.action}-failure.json", pair.failure_site(exc))
            except (OSError, ValueError):
                pass
        print("Storage lease writer failed. Inspect protected evidence and retain expiry.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
