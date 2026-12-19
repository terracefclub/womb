"""Read-only witness of the original production pair's post-backup writer hold."""

from dataclasses import asdict
import hashlib
import ipaddress
import os
import re
import shlex
import time

import rehearsal_lease as lease
import rehearsal_production_pair as pair
from rehearsal_pair_install import BOOT_GATE, EXTRA_SERVICES, MAINTENANCE, ROLE_UNITS, STOP_ALLOWANCE, TARGET

# The pair installer exposes the staged infra/nixos tools on sys.path.
import lease_host_steps
import rescue_install as rescue


RECEIPT = "production-pair-original-hold.json"
EXITED_HELPERS = frozenset(("postgresql-setup.service", "keycloakPostgreSQLInit.service"))
REMOTE_SECONDS = 15
SSH_SECONDS = 28
READ_HOLD = r"""
set -euo pipefail
expected_boot=$1 expected_system=$2 role=$3
shift 3
boot=$(cat /proc/sys/kernel/random/boot_id)
[[ $boot == "$expected_boot" && $(hostname) == "$role" ]]
for link in /run/current-system /run/booted-system; do
    [[ $(readlink -e "$link") == "$expected_system" ]]
done
printf 'terrace-held-v1 %s\n' "$boot"
for unit in "$@"; do
    state=$(systemctl show --all -p Id -p LoadState -p ActiveState -p SubState -p MainPID -p ControlPID \
        -p ControlGroup -p InactiveExitTimestampMonotonic -p ActiveEnterTimestampMonotonic \
        -p InactiveEnterTimestampMonotonic "$unit")
    grep -Fqx "Id=$unit" <<<"$state"
    grep -Fqx 'LoadState=loaded' <<<"$state"
    active=$(sed -n 's/^ActiveState=//p' <<<"$state")
    substate=$(sed -n 's/^SubState=//p' <<<"$state")
    case "$unit:$active:$substate" in
        *:inactive:dead|postgresql-setup.service:active:exited|keycloakPostgreSQLInit.service:active:exited) ;;
        *) exit 1 ;;
    esac
    if [[ $unit == *.service ]]; then
        grep -Fqx 'MainPID=0' <<<"$state"
        grep -Fqx 'ControlPID=0' <<<"$state"
        grep -q '^ControlGroup=' <<<"$state"
        group=$(sed -n 's/^ControlGroup=//p' <<<"$state")
        if [[ -n $group ]]; then
            [[ $group == "/system.slice/$unit" ]]
            dir="/sys/fs/cgroup$group"
            if [[ -e $dir ]]; then
                grep -Fqx 'populated 0' "$dir/cgroup.events"
            fi
        fi
    fi
    left=$(sed -n 's/^InactiveExitTimestampMonotonic=//p' <<<"$state")
    entered=$(sed -n 's/^ActiveEnterTimestampMonotonic=//p' <<<"$state")
    stopped=$(sed -n 's/^InactiveEnterTimestampMonotonic=//p' <<<"$state")
    [[ $left =~ ^[0-9]+$ && $entered =~ ^[0-9]+$ && $stopped =~ ^[0-9]+$ ]]
    printf '%s %s %s %s %s\n' "$unit" "$active" "$left" "$entered" "$stopped"
done
jobs=$(systemctl list-jobs --no-legend --plain "$@")
[[ -z $jobs && $(cat /proc/sys/kernel/random/boot_id) == "$boot" ]]
"""
UNIT_LINE = re.compile(r"([A-Za-z0-9_.-]+) (inactive|active) ([0-9]{1,20}) ([0-9]{1,20}) ([0-9]{1,20})")


def units_for(role):
    return (TARGET, BOOT_GATE, *ROLE_UNITS[role], *EXTRA_SERVICES[role], *MAINTENANCE)


def hold_fingerprint(output, boot_id, units):
    lines = output.decode("ascii").splitlines()
    pair.require(output.endswith(b"\n") and len(lines) == len(units) + 1
                 and lines[0] == f"terrace-held-v1 {boot_id}", "original hold boot observation rejected")
    for unit, line in zip(units, lines[1:], strict=True):
        match = UNIT_LINE.fullmatch(line)
        pair.require(match is not None and match[1] == unit and (match[2] == "inactive" or unit in EXITED_HELPERS),
                     "original hold unit observation rejected")
    return hashlib.sha256(output).hexdigest()


class PairHoldVerifier:
    """Record and recheck actual systemd holds without changing a host or taking the lease lock."""

    def __init__(self, config, runner, inventory, *, now=time.time):
        self.cfg = config
        self.runner = runner
        self.inventory = inventory
        self.now = now

    def _scope(self, call, steps):
        if call.interrupted():
            raise InterruptedError
        directory = lease.private_directory(call.directory)
        pair.require(directory == self.cfg.run_directory == directory.resolve()
                     and directory.name == call.plan.run and call.step in steps
                     and call.monotonic() < call.deadline and self.now() < call.plan.expires_at
                     and not os.path.lexists(directory / "closed.json"), "original hold call scope rejected")
        manifest = pair.private_json(directory, "lease.json", 4 * 1024 * 1024)
        pair.require(type(manifest["schema"]) is int and manifest["schema"] == 1 and manifest["run"] == call.plan.run
                     and manifest["expires"] == call.plan.expires_at
                     and pair.digest(manifest["baseline"]) == call.plan.baseline_sha256
                     and pair.private_json(directory, pair.STARTED) == {
                         "run": call.plan.run, "approvedSha256": call.plan.approval_sha256(),
                     }, "original hold lease or approval rejected")
        return manifest["baseline"]

    def _identity(self, call, host, address):
        prefix = f"original-{host.role}"
        directory = call.directory
        installed = pair.private_json(directory, f"{prefix}-installed.json")
        proof = pair.private_json(directory, f"{prefix}-production-install-proof.json")
        reviewed, plan_sha = rescue.read_json(directory / f"{prefix}-install.json")
        binding = {"run": call.plan.run, "phase": "original", "role": host.role,
                   "serverId": host.server_id, "ipv4": address, "expires": call.plan.expires_at}
        pair.require(installed["binding"] == binding and installed["mountedExt4Verified"] is True
                     and pair.private_json(directory, f"{prefix}-installed-boot.json") == binding
                     and proof["productionInputsSha256"] == call.plan.production_inputs_sha256
                     and lease.positive_id(proof["serverId"]) == host.server_id
                     and lease.positive_id(proof["ipId"]) == host.ip_id
                     and proof["planSha256"] == installed["planSha256"] == plan_sha
                     and reviewed["diskSha256"] == proof["diskSha256"] and reviewed["system"] == installed["system"]
                     and all(pair.is_digest(proof[name]) for name in ("diskSha256", "planSha256", "pinSha256"))
                     and proof["blankDiskVerified"] is True and proof["writersHeld"] is True
                     and rescue.STORE.fullmatch(installed["system"])
                     and rescue.BOOT_ID.fullmatch(proof["installedBootId"]), "original installed identity rejected")
        public = installed["installedHostKey"]
        pin = directory / f"{prefix}-installed-known-hosts"
        pin_data = lease.read_private(pin, 4096)
        pair.require(hashlib.sha256(public.encode("ascii")).hexdigest() == proof["pinSha256"]
                     and rescue.known_key(pin_data, address, rescue.ed25519_key(public)) == public,
                     "original installed SSH pin rejected")
        return pin, pin_data, proof["installedBootId"], installed["system"]

    def _observe(self, call, host, address):
        pin, pin_data, boot, system = self._identity(call, host, address)
        units = units_for(host.role)
        identity = call.directory / lease_host_steps.OPERATOR_KEY
        lease.read_private(identity, 4096)
        options = lease_host_steps.pinned_ssh_options(call.directory, 22, identity=identity, known_hosts=pin)
        command = shlex.join(["sudo", "-n", "timeout", "--kill-after=5", str(REMOTE_SECONDS),
                              "bash", "-c", READ_HOLD, "terrace", boot, system, host.role, *units])
        argv = [self.cfg.ssh or "ssh", *options, "-T", "-o", "IdentityAgent=none", "-o", "ClearAllForwardings=yes",
                f"operator@{address}", command]
        if call.interrupted():
            raise InterruptedError
        budget = min(SSH_SECONDS, call.deadline - call.monotonic() - STOP_ALLOWANCE)
        pair.require(budget > 0, "original hold SSH budget exhausted")
        result = self.runner.run(argv, budget, label="read original writer hold", cwd=call.directory,
                                 env=self.cfg.child_env(), grace=5, interrupted=call.interrupted)
        if result.reason == "interrupted" or call.interrupted():
            raise InterruptedError
        pair.require(result.code == 0 and result.reason is None and result.gone
                     and call.monotonic() <= call.deadline, "original host writer hold was not verified")
        pair.require((pin, pin_data, boot, system) == self._identity(call, host, address),
                     "original installed identity changed during hold check")
        return {"host": asdict(host), "bootId": boot, "pinSha256": hashlib.sha256(pin_data).hexdigest(),
                "systemdSha256": hold_fingerprint(result.output, boot, units)}

    def _observations(self, call, hosts, baseline):
        # Must be supplied as bounded in-process inventory. The retirement caller
        # already holds the provider lease lock. No command may reacquire it here.
        if call.interrupted():
            raise InterruptedError
        inventory = self.inventory()
        pair.checked_hosts(call, "original", pair.Cohort(hosts, inventory), baseline)
        by_id = {row["id"]: row for row in inventory["servers"]}
        observed = {}
        for host in hosts:
            address = by_id[host.server_id]["public_net"]["ipv4"]["ip"]
            parsed = ipaddress.IPv4Address(address)
            pair.require(str(parsed) == address and parsed.is_global, "original provider SSH address rejected")
            observed[host.role] = self._observe(call, host, address)
        return observed

    def record_after_backup(self, call, originals, capture, snapshots):
        """Set the post-backup witness during check-before-retire, before either retirement check."""
        try:
            baseline = self._scope(call, ("check-before-retire",))
            earliest = call.plan.expires_at - 21600
            pair.check_capture(capture, earliest, self.now())
            pair.require(type(snapshots) is tuple and len(snapshots) == len(lease.ROLES)
                         and all(type(snapshot) is pair.Snapshot for snapshot in snapshots)
                         and tuple(snapshot.host for snapshot in snapshots) == originals
                         and len({snapshot.snapshot_id for snapshot in snapshots}) == len(lease.ROLES)
                         and not os.path.lexists(call.directory / RECEIPT), "original post-backup scope rejected")
            for snapshot in snapshots:
                role = snapshot.host.role
                pair.require(snapshot.storage_scope == call.plan.storage_scope
                             and all(map(pair.is_digest, (snapshot.snapshot_id, snapshot.repository_config_sha256,
                                                         snapshot.escrow_sha256)))
                             and snapshot.state_sha256 == pair.digest(capture.state[role])
                             and type(snapshot.last_write_at) is int and snapshot.last_write_at == capture.last_writes[role]
                             and type(snapshot.snapshot_at) is int and capture.held_since <= snapshot.snapshot_at <= self.now(),
                             "post-backup snapshot does not cover the captured hold")
            binding = pair.original_binding(call.directory)
            observed = self._observations(call, originals, baseline)
            self._scope(call, ("check-before-retire",))
            pair.require(pair.original_binding(call.directory) == binding, "original cohort changed during hold check")
            lease.write_private(call.directory / RECEIPT, {
                "schema": 1, "run": call.plan.run, "approvalSha256": call.plan.approval_sha256(),
                "originalBinding": binding, "capture": asdict(capture),
                "snapshots": [asdict(snapshot) for snapshot in snapshots], "observations": observed,
            })
        except (pair.Refused, InterruptedError):
            raise
        except (OSError, ValueError, KeyError, TypeError):
            raise pair.Refused("original post-backup hold evidence rejected") from None

    def confirm_original_hold(self, call, originals):
        """Return the captured state only after a new scoped SSH observation matches the witness."""
        try:
            steps = ("confirm-original-hold", "retire-original")
            baseline = self._scope(call, steps)
            record = pair.private_json(call.directory, RECEIPT)
            pair.require(type(record["schema"]) is int and record["schema"] == 1 and record["run"] == call.plan.run
                         and record["approvalSha256"] == call.plan.approval_sha256()
                         and record["originalBinding"] == pair.original_binding(call.directory)
                         and [entry["host"] for entry in record["snapshots"]] == [asdict(host) for host in originals],
                         "post-backup hold witness differs from the approved original cohort")
            capture = pair.Capture(**record["capture"])
            pair.check_capture(capture, call.plan.expires_at - 21600, self.now())
            if call.step == "retire-original":
                proof = pair.private_json(call.directory, pair.RECOVERY_PROOF)
                readback = proof["independentReadback"]
                pair.require(type(proof["schema"]) is int and proof["schema"] == 1 and proof["run"] == call.plan.run
                             and proof["approvedSha256"] == record["approvalSha256"]
                             and proof["originalBindingSha256"] == record["originalBinding"]
                             and proof["originalHosts"] == [asdict(host) for host in originals]
                             and proof["capture"] == record["capture"] and readback["reader_scope"] == call.plan.reader_scope
                             and readback["full_read_and_reconciled"] is True and readback["snapshots"] == record["snapshots"],
                             "retirement recovery proof differs from the hold witness")
            observed = self._observations(call, originals, baseline)
            self._scope(call, steps)
            pair.require(pair.private_json(call.directory, RECEIPT) == record
                         and pair.original_binding(call.directory) == record["originalBinding"]
                         and observed == record["observations"], "original writer hold changed after backup")
            return capture
        except (pair.Refused, InterruptedError):
            raise
        except (OSError, ValueError, KeyError, TypeError):
            raise pair.Refused("original hold recheck rejected") from None

    def retirement_check(self, call):
        """The callable passed to ProductionProvider.retire as confirm_held."""
        pair.require(call.step == "retire-original", "retirement hold callback requires the retirement call")
        return lambda originals: self.confirm_original_hold(call, originals)
