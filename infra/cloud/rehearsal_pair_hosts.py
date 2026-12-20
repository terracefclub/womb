"""Operate the installed production app and relay for one disposable lease."""

from dataclasses import asdict, dataclass
from datetime import datetime
from functools import wraps
import hashlib
import ipaddress
import math
import os
from pathlib import Path
import re
import shlex
import time

import rehearsal_lease as lease
import rehearsal_pair_reader as reader
import rehearsal_production_pair as pair
from rehearsal_pair_forward import VERIFY_LISTENER
from rehearsal_pair_hold import PairHoldVerifier, READ_HOLD, hold_fingerprint, units_for
from rehearsal_pair_install import STOP_ALLOWANCE
from rehearsal_pair_hosts_secrets import private_stdin

# The installer exposes the staged infra/nixos tools on sys.path.
import lease_host_steps
import rescue_install as rescue


SEED = "production-pair-host-seed.json"
CAPTURE = "production-pair-host-capture.json"
READBACK = "production-pair-reader-check-before-restore"
DUMPS = "/var/lib/terrace-backup/dumps/"
FILE_ROOTS = {"app": (DUMPS, "/var/lib/terrace-cms-media/", "/var/lib/terrace-cms-outbox/"),
              "relay": (DUMPS, "/var/lib/headscale/")}
REQUIRED_FILES = {
    "app": (DUMPS + "created-at", DUMPS + "postgresql/globals.sql", DUMPS + "postgresql/bootstrap-role.json",
            DUMPS + "postgresql/keycloak.dump", DUMPS + "postgresql/terrace_cms.dump"),
    "relay": (DUMPS + "created-at", DUMPS + "sqlite/headscale.sqlite", "/var/lib/headscale/noise_private.key",
              "/var/lib/headscale/derp_server_private.key"),
}
SWEEP_MARKER = "/var/lib/terrace-production/service-timers-held"
# Stopping the setup unit also stops PostgreSQL through systemd dependencies.
PG = ("postgresql.target", "postgresql-setup.service", "postgresql.service")

# Every SSH action checks the installed boot and closure before touching state.
INSTALLED = r"""
set -euo pipefail
umask 077
exec 2>/dev/null
trap 'printf "terrace-guest-line %d\n" "$LINENO"' ERR
expected_boot=$1 expected_system=$2 role=$3
shift 3
[[ $(cat /proc/sys/kernel/random/boot_id) == "$expected_boot" && $(hostname) == "$role" ]]
for link in /run/current-system /run/booted-system /nix/var/nix/profiles/system; do
    [[ $(readlink -e "$link") == "$expected_system" ]]
done
"""

UNADOPTED = r"""
status=$(terrace-production status)
[[ ${status%%$'\n'*} == 'not adopted: no writer starts at boot' ]]
target_status=${status#*$'\n'}
[[ ${target_status%%$'\n'*} == inactive ]]
[[ ! -e /var/lib/terrace-production/adopting && ! -L /var/lib/terrace-production/adopting ]]
"""

NEW = UNADOPTED + r"""
[[ ! -e /var/lib/terrace-secrets/replacement && ! -L /var/lib/terrace-secrets/replacement ]]
terrace-secrets verify >/dev/null
# Allow the real adoption gate to skip maintenance timers from the first start.
install -d -m 0700 /var/lib/terrace-production
install -m 0600 /dev/null /var/lib/terrace-production/timers-held
if [[ $role == app ]]; then
    install -m 0600 /dev/null /var/lib/terrace-production/service-timers-held
fi
terrace-production adopt --new >/dev/null
"""

MIGRATE = r"""
systemctl start terrace-cms-migrate.service
[[ $(systemctl show -p Result --value terrace-cms-migrate.service) == success ]]
systemctl start terrace-cms.service terrace-web.service
systemctl is-active --quiet terrace-cms.service
systemctl is-active --quiet terrace-web.service
"""

VERIFY_IDENTITY = r"""
[[ $role == app ]]
# The scheduled check can run while the synthetic bootstrap admin restarts Keycloak.
# Prove recovery before shutting it down, retaining any fresh failure.
systemctl start terrace-identity-health.service
[[ $(systemctl show -p Result --value terrace-identity-health.service) == success ]]
"""

QUIESCE = r"""
systemctl stop "$@"
"""

LIST_SNAPSHOTS = r"""
terrace-backup restic primary snapshots --json --host "$role" --tag terrace
"""

BACKUP_PRIMARY = r"""
if [[ $role == app ]]; then
    systemctl is-active --quiet postgresql.service
    # A direct Restic init can leave a private parent before the first scheduled unit.
    # Match the unit's StateDirectoryMode so postgres can reach its own dump directory.
    state=/var/lib/terrace-backup
    [[ -d $state && ! -L $state && $(stat -c '%u:%g:%a' "$state") =~ ^0:0:(700|711)$ ]]
    chmod 0711 "$state"
    # Even if the SSH client goes away, the guest timeout sends TERM and this queues the stop.
    trap 'systemctl --no-block stop postgresql.target postgresql-setup.service postgresql.service' EXIT
fi
TERRACE_BACKUP_CAPTURE_REHEARSAL=1 terrace-backup run primary >/dev/null
"""

READ_MANIFEST = r"""
file=/var/lib/terrace-backup/rehearsal-files.json
[[ -f $file && ! -L $file && $(stat -c '%u:%a:%h' "$file") == 0:600:1 ]]
cat "$file"
"""

READ_ESCROW_DIGEST = r"""
file=/run/secrets/backup/primary/repository-password
[[ -f $file && $(stat -Lc '%u:%a:%h' "$file") == 0:400:1 ]]
sha256sum <"$file" | cut -d' ' -f1
"""

RESTORE_STAGE = UNADOPTED + r"""
[[ -f /var/lib/terrace-secrets/replacement && ! -L /var/lib/terrace-secrets/replacement ]]
terrace-secrets verify >/dev/null
[[ ! -e /var/lib/terrace-restore && ! -L /var/lib/terrace-restore ]]
terrace-backup-restore --target primary --snapshot "$1" --dest /var/lib/terrace-restore >/dev/null
grep -qx 'RECONCILIATION OK' /var/lib/terrace-restore/reconciliation.txt
"""

STAGED_HASHES = r"""
grep -qx 'RECONCILIATION OK' /var/lib/terrace-restore/reconciliation.txt
cd /var/lib/terrace-restore/files
[[ -z $(find . ! -type f ! -type d -print -quit) ]]
find . -type f -print0 | xargs -0 -r sha256sum --zero --
"""

RESTORE_LOAD = UNADOPTED + r"""
[[ -f /var/lib/terrace-secrets/replacement && ! -L /var/lib/terrace-secrets/replacement ]]
grep -qx 'RECONCILIATION OK' /var/lib/terrace-restore/reconciliation.txt
restored=/var/lib/terrace-restore
empty() {
    [[ ! -L $1 ]]
    if [[ -e $1 ]]; then
        [[ -d $1 && -z $(find "$1" -mindepth 1 -maxdepth 1 -printf x -quit) ]]
    fi
}
copy_fileset() {
    mkdir -p -- "$1"
    cp -a -- "$restored/files$1/." "$1/"
}
if [[ $role == app ]]; then
    pg_dir=/var/lib/postgresql/18
    for path in /var/lib/terrace-cms-media /var/lib/terrace-cms-outbox "$pg_dir"; do empty "$path"; done
    copy_fileset /var/lib/terrace-cms-media
    copy_fileset /var/lib/terrace-cms-outbox
    [[ $(stat -c %U:%a /var/lib/terrace-cms-outbox) == terrace_cms:700 ]]
    [[ $(cat "$restored/pgdata/PG_VERSION") == 18 && ! -e "$restored/pgdata/postmaster.pid" ]]
    install -d -m 0700 -o postgres -g postgres "$pg_dir"
    cp -a -- "$restored/pgdata/." "$pg_dir/"
    chown -R postgres:postgres "$pg_dir"
else
    path=/var/lib/headscale
    empty "$path"
    copy_fileset "$path"
    sqlite=$restored/files/var/lib/terrace-backup/dumps/sqlite/headscale.sqlite
    install -m 0600 -o headscale -g headscale "$sqlite" "$path/db.sqlite"
    cmp -s -- "$sqlite" "$path/db.sqlite"
    for file in "$path" "$path/noise_private.key" "$path/derp_server_private.key"; do
        [[ $(stat -c %U:%G "$file") == headscale:headscale ]]
    done
fi
"""

ADOPT_RESTORED = r"""
[[ -f /var/lib/terrace-secrets/replacement && ! -L /var/lib/terrace-secrets/replacement ]]
terrace-production adopt --restored >/dev/null
"""

ACTIVE_HOLDS = r"""
status=$(terrace-production status)
[[ $status == adopted\ *$'\nactive\n'* && ! -e /var/lib/terrace-secrets/replacement ]]
wants=$(systemctl show -p Wants --value terrace-production.target)
for marker in /var/lib/terrace-production/timers-held "$@"; do
    [[ -f $marker && ! -L $marker && $(stat -c '%u:%a:%h' "$marker") == 0:600:1 ]]
done
timers=(terrace-backup.timer terrace-backup-check.timer terrace-backup-freshness.timer)
services=(terrace-backup.service terrace-backup-check.service terrace-backup-freshness.service)
if [[ $role == app ]]; then
    timers+=(terrace-cms-sweep.timer)
    services+=(terrace-cms-sweep.service)
    for unit in postgresql.service keycloak.service nginx.service terrace-cms.service terrace-web.service; do
        systemctl is-active --quiet "$unit"
    done
else
    systemctl is-active --quiet headscale.service
    systemctl is-active --quiet nginx.service
fi
for unit in "${timers[@]}"; do
    [[ " $wants " == *" $unit "* ]]
    [[ $(systemctl show "$unit" -p LoadState --value) == loaded ]]
    [[ $(systemctl show "$unit" -p ActiveState --value) == inactive ]]
    [[ $(systemctl show "$unit" -p ConditionResult --value) == no ]]
done
for unit in "${services[@]}"; do
    [[ $(systemctl show "$unit" -p ActiveState --value) == inactive ]]
    [[ $(systemctl show "$unit" -p MainPID --value) == 0 ]]
    [[ $(systemctl show "$unit" -p ControlPID --value) == 0 ]]
done
jobs=$(systemctl list-jobs --no-legend --plain "${timers[@]}" "${services[@]}")
[[ -z $jobs ]]
printf 'terrace-active-holds-v1\n'
"""


@dataclass(frozen=True)
class Endpoint:
    host: pair.Host
    address: str
    pin: Path
    identity: Path
    boot_id: str
    system: str


@dataclass(frozen=True)
class Seeded:
    state: dict
    checks: dict
    last_writes: dict


def protected(method):
    @wraps(method)
    def invoke(*args, **kwargs):
        try:
            return method(*args, **kwargs)
        except InterruptedError:
            raise
        except Exception:
            # Callback, local parsing and SSH errors can carry protected paths or values.
            raise pair.Refused(f"production host {method.__name__.replace('_', ' ')} did not verify") from None
    return invoke


def snapshots(output, role):
    records = lease.parse_json(output)
    pair.require(type(records) is list, "snapshot listing rejected")
    result = {}
    for item in records:
        identifier = item["id"]
        pair.require(pair.is_digest(identifier) and identifier not in result and item["hostname"] == role
                     and item["tags"] == ["terrace"], "snapshot listing contains the wrong role")
        stamp = datetime.fromisoformat(item["time"])
        pair.require(stamp.utcoffset() is not None, "snapshot time is missing a zone")
        result[identifier] = int(stamp.timestamp())
    return result


def restored_hashes(output):
    pair.require(output.endswith(b"\0"), "restore file map was truncated")
    result = {}
    for record in output[:-1].split(b"\0"):
        digest, marker, name = record.partition(b"  ./")
        key = "/" + name.decode("utf-8")
        pair.require(marker and pair.is_digest(digest.decode("ascii")) and key not in result,
                     "restore file record rejected")
        result[key] = digest.decode("ascii")
    return result


def record_name(role, kind):
    pair.require(role in lease.ROLES, "production role rejected")
    return f"production-pair-host-{role}-{kind}.json"


class PairHosts:
    """Run native production commands on reviewed hosts and bind results to the lease."""

    def __init__(self, config, runner, inventory, *, deploy_secrets, observe_seed, observe_replacement,
                 repository_config, forward=None, now=time.time):
        self.cfg = config
        self.runner = runner
        self.inventory = inventory
        self.deploy_secrets = deploy_secrets
        self.observe_seed = observe_seed
        self.observe_replacement = observe_replacement
        self.repository_config = repository_config
        self.forward = forward
        self.now = now
        self.hold = PairHoldVerifier(config, runner, inventory, now=now)

    def _scope(self, call, *steps):
        pair.require(self.cfg.run == call.plan.run, "host config and plan differ")
        return self.hold._scope(call, steps)

    def _binding(self, call):
        return {"run": call.plan.run, "approvalSha256": call.plan.approval_sha256()}

    def _installed(self, call, host, address):
        directory = call.directory
        prefix = f"{host.phase}-{host.role}"
        installed = pair.private_json(directory, f"{prefix}-installed.json")
        proof = pair.private_json(directory, f"{prefix}-production-install-proof.json")
        reviewed, plan_sha = rescue.read_json(directory / f"{prefix}-install.json")
        binding = {"run": call.plan.run, "phase": host.phase, "role": host.role,
                   "serverId": host.server_id, "ipv4": address, "expires": call.plan.expires_at}
        pair.require(installed["binding"] == binding and installed["mountedExt4Verified"] is True
                     and pair.private_json(directory, f"{prefix}-installed-boot.json") == binding
                     and proof["productionInputsSha256"] == call.plan.production_inputs_sha256
                     and lease.positive_id(proof["serverId"]) == host.server_id
                     and lease.positive_id(proof["ipId"]) == host.ip_id
                     and proof["planSha256"] == installed["planSha256"] == plan_sha
                     and reviewed["diskSha256"] == proof["diskSha256"]
                     and pair.is_digest(proof["diskSha256"])
                     and reviewed["system"] == installed["system"]
                     and proof["blankDiskVerified"] is True and proof["writersHeld"] is True
                     and rescue.STORE.fullmatch(installed["system"])
                     and rescue.BOOT_ID.fullmatch(proof["installedBootId"]), "installed host identity rejected")
        pin = directory / f"{prefix}-installed-known-hosts"
        identity = directory / lease_host_steps.OPERATOR_KEY
        lease.read_private(identity, 4096)
        public = installed["installedHostKey"]
        pin_bytes = lease.read_private(pin, 4096)
        pair.require(hashlib.sha256(public.encode("ascii")).hexdigest() == proof["pinSha256"]
                     and rescue.known_key(pin_bytes, address, rescue.ed25519_key(public)) == public,
                     "installed SSH pin rejected")
        return Endpoint(host, address, pin, identity, proof["installedBootId"], installed["system"]), pin_bytes

    def _endpoints(self, call, hosts, phase, baseline, originals=()):
        inventory = self.inventory()
        self._remaining(call)
        pair.checked_hosts(call, phase, pair.Cohort(hosts, inventory), baseline, originals)
        by_id = {row["id"]: row for row in inventory["servers"]}
        result = []
        for host in hosts:
            address = by_id[host.server_id]["public_net"]["ipv4"]["ip"]
            parsed = ipaddress.IPv4Address(address)
            pair.require(parsed.is_global and str(parsed) == address, "provider SSH address rejected")
            result.append(self._installed(call, host, address)[0])
        return tuple(result)

    def _remaining(self, call):
        if call.interrupted():
            raise InterruptedError
        remaining = min(call.deadline - call.monotonic(), call.plan.expires_at - self.now())
        pair.require(remaining > 0, "production host operation expired")
        return remaining

    def _ssh(self, call, endpoint, script, args=(), *, seconds=30, reserve=0, input_file=None, repository=False):
        host = endpoint.host
        before = self._installed(call, host, endpoint.address)
        pair.require(before[0] == endpoint, "installed SSH endpoint changed")
        available = self._remaining(call) - STOP_ALLOWANCE - reserve
        # Keep the guest's timeout ahead of the local SSH stop, including connection setup and guest TERM/KILL.
        remote = min(seconds, math.floor(available - 16))
        pair.require(remote >= 1, "production SSH budget exhausted")
        options = lease_host_steps.pinned_ssh_options(call.directory, 22, identity=endpoint.identity,
                                                     known_hosts=endpoint.pin)
        command_scope = INSTALLED
        routing = ("-o", "ClearAllForwardings=yes")
        if repository and self.forward is not None:
            routing = self.forward.ssh_arguments(call, endpoint)
            command_scope += VERIFY_LISTENER
        command = shlex.join(["sudo", "-n", "timeout", "--kill-after=5", str(remote), "bash", "-c",
                              command_scope + script, "terrace", endpoint.boot_id, endpoint.system, host.role, *args])
        argv = [self.cfg.ssh or "ssh", *options, "-T", "-o", "IdentityAgent=none", *routing,
                f"operator@{endpoint.address}", command]
        if input_file is not None:
            argv = private_stdin(argv, *input_file, python=self.cfg.python)
        outcome = self.runner.run(argv, remote + 16, label="production host SSH", cwd=call.directory,
                                  env=self.cfg.child_env(), grace=5, interrupted=call.interrupted, stdout_only=True)
        if outcome.reason == "interrupted":
            raise InterruptedError
        self._remaining(call)
        if outcome.code != 0:
            # Never persist SSH output. Only retain a line reported by our fixed shell or app probe.
            line = re.search(rb"(?:^|\n)terrace-(guest|probe)-line ([1-9][0-9]{0,3})\n$", outcome.output)
            if line:
                self._journal(call, f"production-pair-{host.phase}-{host.role}-{call.step}-failure.json",
                              {"source": line[1].decode("ascii"), "line": int(line[2])})
        pair.require(outcome.code == 0 and outcome.reason is None and outcome.gone
                     and self._installed(call, host, endpoint.address) == before, "production host SSH failed")
        return outcome.output

    @protected
    def deliver_encrypted(self, call, endpoint, ciphertext, ciphertext_sha256):
        role = endpoint.host.role
        phase = endpoint.host.phase
        self._scope(call, "seed-and-check" if phase == "original" else f"restore-{role}")
        pair.require(phase in lease.PHASES and role in lease.ROLES
                     and ciphertext == call.directory / f"production-pair-{phase}-secrets" / "hosts" / role / "secrets.sops.json"
                     and pair.is_digest(ciphertext_sha256), "secret delivery scope rejected")
        script = UNADOPTED + r"""
if [[ $1 == replacement ]]; then
    terrace-secrets install --replacement >/dev/null
    [[ -f /var/lib/terrace-secrets/replacement ]]
else
    terrace-secrets install >/dev/null
    [[ ! -e /var/lib/terrace-secrets/replacement ]]
fi
"""
        self._ssh(call, endpoint, script, (phase,), seconds=80, input_file=(ciphertext, ciphertext_sha256))

    def _read_hold(self, call, endpoint, units=None, *, reserve=0):
        units = units_for(endpoint.host.role) if units is None else units
        # READ_HOLD receives the identity arguments itself.
        output = self._ssh(call, endpoint, 'set -- "$expected_boot" "$expected_system" "$role" "$@"\n' + READ_HOLD,
                           units, seconds=15, reserve=reserve)
        return hold_fingerprint(output, endpoint.boot_id, units)

    def _active_holds(self, call, endpoint):
        args = (SWEEP_MARKER,) if endpoint.host.role == "app" else ()
        pair.require(self._ssh(call, endpoint, ACTIVE_HOLDS, args, seconds=15) == b"terrace-active-holds-v1\n",
                     "production writer timers released or services unavailable")

    def _journal(self, call, name, evidence):
        self._remaining(call)
        lease.write_private(call.directory / name, {**self._binding(call), **evidence})

    def _receipt(self, call, name):
        record = pair.private_json(call.directory, name)
        pair.require(all(record[key] == val for key, val in self._binding(call).items()),
                     "production host receipt belongs to a different run")
        return record

    @protected
    def seed_and_check(self, call, originals):
        baseline = self._scope(call, "seed-and-check")
        endpoints = self._endpoints(call, originals, "original", baseline)
        began = int(self.now())
        self._journal(call, "production-pair-host-seed-started.json", {"hosts": [asdict(host) for host in originals]})
        for endpoint in endpoints:
            self._read_hold(call, endpoint)
            self.deploy_secrets(call, endpoint)
            self._ssh(call, endpoint, NEW, seconds=180, repository=True)
            if endpoint.host.role == "app":
                self._ssh(call, endpoint, MIGRATE, seconds=120)
            self._active_holds(call, endpoint)
        seeded = self.observe_seed(call, endpoints)
        pair.require(type(seeded) is Seeded, "original seed witness rejected")
        pair.check_access(seeded.checks)
        pair.check_capture(pair.Capture(seeded.state, seeded.last_writes, int(self.now()), True), began, self.now())
        for endpoint in endpoints:
            self._active_holds(call, endpoint)
        self._journal(call, SEED, {"hosts": [asdict(host) for host in originals], "seeded": asdict(seeded)})
        return seeded.checks

    def _backup_on_host(self, call, endpoint, *, reserve=0):
        role = endpoint.host.role
        before = snapshots(self._ssh(call, endpoint, LIST_SNAPSHOTS, seconds=25, reserve=reserve, repository=True), role)
        self._ssh(call, endpoint, BACKUP_PRIMARY, seconds=290, reserve=reserve + 45, repository=True)
        after = snapshots(self._ssh(call, endpoint, LIST_SNAPSHOTS, seconds=25, reserve=reserve, repository=True), role)
        added = set(after) - set(before)
        pair.require(len(added) == 1 and all(after.get(key, stamp) == stamp for key, stamp in before.items()),
                     "final backup did not produce one new exact snapshot")
        snapshot = added.pop()
        return snapshot, after[snapshot]

    @protected
    def hold_original(self, call, originals):
        baseline = self._scope(call, "hold-original")
        seeded = self._receipt(call, SEED)
        pair.require([asdict(host) for host in originals] == seeded["hosts"], "seeded cohort differs")
        app, relay = self._endpoints(call, originals, "original", baseline)
        self._journal(call, "production-pair-host-hold-started.json", {"hosts": seeded["hosts"]})
        for endpoint in (relay, app):
            role = endpoint.host.role
            units = tuple(unit for unit in units_for(role) if unit not in PG)
            timers = tuple(unit for unit in units if unit.endswith(".timer"))
            services = tuple(unit for unit in units if unit not in timers)
            self._ssh(call, endpoint, QUIESCE, timers, seconds=20)
            if role == "app":
                self._ssh(call, endpoint, VERIFY_IDENTITY, seconds=15)
            self._ssh(call, endpoint, QUIESCE, services, seconds=35)
            self._read_hold(call, endpoint, units=units)
        quiesced_at = int(self.now())
        # The app's last read-only pg_dump needs native PostgreSQL alive with all other writers held.
        try:
            identifier, taken = self._backup_on_host(call, app, reserve=40)
        finally:
            self._ssh(call, app, QUIESCE, PG, seconds=25)
        fingerprints = {endpoint.host.role: self._read_hold(call, endpoint) for endpoint in (app, relay)}
        pair.require(quiesced_at <= taken <= self.now(), "app snapshot predates quiescence")
        witness = seeded["seeded"]
        capture = pair.Capture(witness["state"], witness["last_writes"], quiesced_at, True)
        pair.check_capture(capture, call.plan.expires_at - 21600, self.now())
        self._journal(call, CAPTURE, {"hosts": seeded["hosts"], "capture": asdict(capture),
                                      "fingerprints": fingerprints, "appSnapshot": [identifier, taken]})
        return capture

    @protected
    def backup(self, call, host, capture):
        baseline = self._scope(call, f"backup-{host.role}")
        held = self._receipt(call, CAPTURE)
        originals = tuple(pair.Host(**entry) for entry in held["hosts"])
        pair.require(host in originals and asdict(capture) == held["capture"], "backup capture differs")
        endpoints = self._endpoints(call, originals, "original", baseline)
        endpoint = next(endpoint for endpoint in endpoints if endpoint.host == host)
        role = host.role
        hold = held["fingerprints"][role]
        self._journal(call, record_name(role, "backup-started"), {"host": asdict(host)})
        pair.require(self._read_hold(call, endpoint) == hold, "writer hold changed before final backup")
        if role == "app":
            identifier, taken = held["appSnapshot"]
        else:
            identifier, taken = self._backup_on_host(call, endpoint)
        exact = snapshots(self._ssh(call, endpoint, LIST_SNAPSHOTS, seconds=25, repository=True), role)
        pair.require(exact.get(identifier) == taken and capture.held_since <= taken <= self.now(),
                     "exact final snapshot is unavailable")
        # Fetch hashes directly from the pinned producer, separately from the repository export.
        files = lease.parse_json(self._ssh(call, endpoint, READ_MANIFEST, seconds=25))
        pair.require(type(files) is dict and set(REQUIRED_FILES[role]).issubset(files)
                     and all(name.startswith(FILE_ROOTS[role]) for name in files),
                     "backup contents differ from the reviewed production profile")
        escrow_output = self._ssh(call, endpoint, READ_ESCROW_DIGEST, seconds=15)
        pair.require(re.fullmatch(rb"[0-9a-f]{64}\n", escrow_output), "repository escrow digest rejected")
        escrow = escrow_output.decode("ascii").strip()
        config = self.repository_config(call, host, identifier)
        expected = reader._validate_expected({"schema": 1, "host": role, "tag": "terrace", "snapshotId": identifier,
                                              "configSha256": config, "escrowSha256": escrow, "files": files})
        pair.require(self._read_hold(call, endpoint) == hold, "writer hold changed during final backup")
        result = pair.Snapshot(host, call.plan.storage_scope, identifier, config, escrow,
                               pair.digest(capture.state[role]), capture.last_writes[role], taken)
        path = call.directory / record_name(role, "manifest")
        lease.write_private(path, expected)
        manifest_sha = hashlib.sha256(lease.read_private(path, reader.MAX_EXPECTED)).hexdigest()
        self._journal(call, record_name(role, "backup"), {"snapshot": asdict(result), "manifestSha256": manifest_sha})
        return result

    @protected
    def manifest_path(self, call, snapshot):
        self._scope(call, "check-before-retire", "check-before-restore", "restore-app", "restore-relay")
        role = snapshot.host.role
        saved = self._receipt(call, record_name(role, "backup"))
        path = call.directory / record_name(role, "manifest")
        raw = lease.read_private(path, reader.MAX_EXPECTED)
        pair.require(saved["snapshot"] == asdict(snapshot)
                     and hashlib.sha256(raw).hexdigest() == saved["manifestSha256"], "source manifest differs from backup")
        return path

    def _restoration_inputs(self, call, host, snapshot, baseline):
        original = self._receipt(call, CAPTURE)
        originals = tuple(pair.Host(**entry) for entry in original["hosts"])
        started = pair.private_json(call.directory, READBACK + "-started.json")
        verified = pair.private_json(call.directory, READBACK + "-verified.json")
        backups = [self._receipt(call, record_name(role, "backup")) for role in lease.ROLES]
        records = [backup["snapshot"] for backup in backups]
        pair.require(verified == {**started, "verified": True}
                     and type(verified["schema"]) is int and verified["schema"] == 1
                     and verified["run"] == call.plan.run and verified["step"] == "check-before-restore"
                     and verified["approvalSha256"] == call.plan.approval_sha256()
                     and verified["readerScope"] == call.plan.reader_scope
                     and verified["snapshots"] == records and asdict(snapshot) in records
                     and snapshot.host.role == host.role
                     and [(entry["role"], entry["manifestSha256"]) for entry in verified["exports"]]
                     == [(role, backup["manifestSha256"]) for role, backup in zip(lease.ROLES, backups, strict=True)],
                     "independent reader did not verify the replacement inputs")
        saved = pair.private_json(call.directory, "replacement-created.json")
        config, _review = lease.reviewed_phase_input(call.directory, "replacement")
        inventory = self.inventory()
        self._remaining(call)
        servers = {row["name"]: row for row in inventory["servers"] if row["id"] in saved["servers"]}
        replacements = []
        for role in lease.ROLES:
            row = servers[f"terrace-r-{config['run']}-replacement-{role}"]
            replacements.append(pair.Host("replacement", role, row["id"], row["public_net"]["ipv4"]["id"]))
        pair.require(host in replacements, "replacement host does not match the verified cohort")
        endpoints = self._endpoints(call, tuple(replacements), "replacement", baseline, originals)
        return next(endpoint for endpoint in endpoints if endpoint.host == host), original["capture"]["state"][host.role]

    @protected
    def restore(self, call, host, snapshot):
        baseline = self._scope(call, f"restore-{host.role}")
        endpoint, state = self._restoration_inputs(call, host, snapshot, baseline)
        path = self.manifest_path(call, snapshot)
        expected = reader._validate_expected(lease.parse_json(lease.read_private(path, reader.MAX_EXPECTED)))
        pair.require(pair.digest(state) == snapshot.state_sha256, "restore state digest differs from capture")
        self._journal(call, record_name(host.role, "restore-started"), {"host": asdict(host), "snapshot": asdict(snapshot)})
        self._read_hold(call, endpoint)
        self.deploy_secrets(call, endpoint)
        self._read_hold(call, endpoint)
        self._ssh(call, endpoint, RESTORE_STAGE, (snapshot.snapshot_id,), seconds=500, repository=True)
        actual = restored_hashes(self._ssh(call, endpoint, STAGED_HASHES, seconds=30))
        pair.require(actual == expected["files"], "replacement's staged files differ from source")
        self._read_hold(call, endpoint)
        self._ssh(call, endpoint, RESTORE_LOAD, seconds=110)
        self._read_hold(call, endpoint)
        self._ssh(call, endpoint, ADOPT_RESTORED, seconds=240)
        if host.role == "app":
            self._ssh(call, endpoint, MIGRATE, seconds=140)
        self._active_holds(call, endpoint)
        self._journal(call, record_name(host.role, "restored"),
                      {"host": asdict(host), "snapshot": asdict(snapshot), "state": state})
        return pair.Restored(host, snapshot, state, True)

    @protected
    def verify_replacement(self, call, replacements):
        baseline = self._scope(call, "verify-replacement")
        original = self._receipt(call, CAPTURE)
        originals = tuple(pair.Host(**record) for record in original["hosts"])
        endpoints = self._endpoints(call, replacements, "replacement", baseline, originals)
        for endpoint in endpoints:
            host = endpoint.host
            restored = self._receipt(call, record_name(host.role, "restored"))
            pair.require(restored["host"] == asdict(host) and restored["state"] == original["capture"]["state"][host.role],
                         "restored host differs from the captured original")
            self._active_holds(call, endpoint)
        proof = self.observe_replacement(call, endpoints)
        pair.require(type(proof) is pair.Acceptance and proof.hosts == replacements
                     and proof.state == original["capture"]["state"] and proof.peer_reconnected is True,
                     "replacement state or peer observation differs from the captured original")
        pair.check_access(proof.checks)
        for endpoint in endpoints:
            self._active_holds(call, endpoint)
        return pair.Acceptance(proof.hosts, proof.state, proof.checks, proof.peer_reconnected, True)
