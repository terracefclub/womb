"""Install one reviewed production-pair host using the bounded lease tools."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shlex
import stat
import threading
import time

import rehearsal_lease as lease
from rehearsal_lease_driver import SSH_INTERVAL, SYSTEMCTL, bounded_unit, tree_manifest
from rehearsal_production_pair import Host, Install, Refused, digest, is_digest, private_json, require

# rehearsal_lease_driver exposes the staged infra/nixos tools on sys.path.
import lease_host_steps
import lease_install_plan
import rescue_install as rescue
import stock_kexec


PHASE_HOSTS = tuple((phase, role) for phase in lease.PHASES for role in lease.ROLES)
TARGET = "terrace-production.target"
BOOT_GATE = "terrace-production-boot.service"
COMMON_UNITS = ("nginx.service", "terrace-backup.timer", "terrace-backup-check.timer",
                "terrace-backup-freshness.timer")
ROLE_UNITS = {
    "app": (*COMMON_UNITS, "postgresql.target", "postgresql.service", "keycloak.service",
            "terrace-cms.service", "terrace-web.service", "terrace-cms-sweep.timer", "terrace-identity-health.timer",
            "terrace-identity-temporary-admin-check.timer"),
    "relay": (*COMMON_UNITS, "headscale.service"),
}
EXTRA_SERVICES = {
    "app": ("keycloakPostgreSQLInit.service", "postgresql-setup.service", "terrace-website-inputs.service",
            "terrace-cms-migrate.service", "terrace-cms-sweep.service", "terrace-identity-health.service",
            "terrace-identity-temporary-admin-check.service"),
    "relay": (),
}
MAINTENANCE = ("terrace-backup.service", "terrace-backup-check.service", "terrace-backup-freshness.service")
READBACK = r"""
set -euo pipefail
system=$1 role=$2 disk=$3 size=$4 ram_boot=$5
shift 5
boot_id=$(cat /proc/sys/kernel/random/boot_id)
[[ $boot_id != "$ram_boot" && $(hostname) == "$role" ]]
for system_link in /run/current-system /run/booted-system /nix/var/nix/profiles/system; do
    [[ $(readlink -e "$system_link") == "$system" ]]
done
[[ $(findmnt -rn --mountpoint / -o FSTYPE) == ext4 ]]
root_partition=$(findmnt -rn --mountpoint / -o SOURCE)
root_disk=$(lsblk --nodeps --paths --noheadings --raw --output PKNAME -- "$root_partition")
[[ $(readlink -e "$root_disk") == "$(readlink -e "$disk")" ]]
[[ $(blockdev --getsize64 "$root_disk") == "$size" ]]
status=$(terrace-production status)
[[ ${status%%$'\n'*} == 'not adopted: no writer starts at boot' ]]
for witness in /var/lib/terrace-restore/reconciliation.txt /var/lib/terrace-production/adopted \
               /var/lib/terrace-production/adopting /var/lib/terrace-production/timers-held \
               /var/lib/terrace-production/service-timers-held; do
    [[ ! -e $witness && ! -L $witness ]]
done
case "$role" in
    app)
        for witness in /var/lib/postgresql/*/PG_VERSION /var/lib/terrace-cms/migrated-revision; do
            [[ ! -e $witness && ! -L $witness ]]
        done
        ;;
    relay)
        [[ ! -L /var/lib/headscale ]]
        if [[ -e /var/lib/headscale ]]; then
            contents=$(ls -A -- /var/lib/headscale)
            [[ -z $contents ]]
        fi
        ;;
esac
for unit in "$@"; do
    state=$(systemctl show -p LoadState -p ActiveState -p MainPID -p ControlPID "$unit")
    grep -Fqx 'LoadState=loaded' <<<"$state"
    grep -Fqx 'ActiveState=inactive' <<<"$state"
    if [[ $unit == *.service ]]; then
        grep -Fqx 'MainPID=0' <<<"$state"
        grep -Fqx 'ControlPID=0' <<<"$state"
    fi
done
[[ $(systemctl show -p ConditionResult --value terrace-production-boot.service) == no ]]
ports=$(ss -Htln)
[[ $(awk '{split($4, addr, ":"); print addr[length(addr)]}' <<<"$ports" | sort -u) == 22 ]]
jobs=$(systemctl list-jobs --no-legend --plain "$@")
[[ -z $jobs ]]
printf 'terrace-installed-v1 %s\n' "$boot_id"
"""
PINNED_BOOT = re.compile(rb"terrace-installed-v1 ([0-9a-f-]{36})\n")
PLAN_DIGEST = re.compile(rb"Reviewed install plan and installed host key recorded; approve with --install-approved-sha "
                         rb"([0-9a-f]{64})\n")
# Runner can consume this much additional time to terminate and reap a failed process group.
STOP_ALLOWANCE = 25
REFRESH_SECONDS = 40


@contextmanager
def refresh_binding(interrupted, refresh):
    """Maintain provider authority alongside one bounded installer or proof child."""
    stopping = threading.Event()
    failed = threading.Event()

    def abort():
        return failed.is_set() or interrupted()

    def worker():
        try:
            while not stopping.wait(REFRESH_SECONDS):
                refresh(lambda: stopping.is_set() or abort())
        except Exception:
            if not stopping.is_set() and not interrupted():
                failed.set()

    thread = threading.Thread(target=worker, name="pair-binding-refresh")
    thread.start()
    try:
        yield abort
    except InterruptedError:
        require(not failed.is_set(), "provider binding refresh failed")
        raise
    finally:
        stopping.set()
        thread.join(STOP_ALLOWANCE)
        require(not thread.is_alive(), "provider binding refresher did not stop")
    require(not failed.is_set(), "provider binding refresh failed")


@dataclass(frozen=True)
class InstallTarget:
    outputs: Path
    host_stage: Path
    host_public: Path
    disk_gb: int


def boot_unit(run, phase, role):
    lease.expected_names(run)
    require((phase, role) in PHASE_HOSTS, "install unit scope rejected")
    return f"terrace-cloud-{run}-{phase}-{role}-apply.service"


def public_key(data):
    match = lease_install_plan.PUBLIC_LINE.fullmatch(data.decode("ascii"))
    require(match is not None, "production SSH public key rejected")
    return rescue.ed25519_key(match[1]).decode("ascii")


def public_bytes(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and not info.st_mode & 0o022 and 0 < info.st_size <= 4096,
                "production SSH public key file rejected")
        data = stream.read(4097)
    require(len(data) == info.st_size, "production SSH public key file changed")
    return data


def read_public(path):
    return public_key(public_bytes(path))


class PairInstaller:
    """An Operations.install implementation for an already armed, reviewed production pair."""

    def __init__(self, config, targets, runner):
        self.cfg = config
        self.targets = dict(targets)
        self.runner = runner
        require(set(self.targets) == set(PHASE_HOSTS), "install targets must cover both roles and phases")

    def _inputs(self):
        cfg = self.cfg
        require(tree_manifest(cfg.source) == cfg.manifest_sha256 and is_digest(cfg.kexec_sha256) and cfg.kexec_archive,
                "production installer source or archive review differs")
        operator = read_public(cfg.run_directory / (lease_host_steps.OPERATOR_KEY + ".pub"))
        entries = {}
        for (phase, role), target in self.targets.items():
            require(type(target.disk_gb) is int and 10 <= target.disk_gb <= 4000, "reviewed disk capacity rejected")
            outputs = lease_install_plan.read_outputs(target.outputs, role, cfg.store_dir)
            require(all(Path(outputs[name]).exists() for name in lease_install_plan.PLAN_FIELDS),
                    "reviewed install paths unavailable")
            entries[f"{phase}-{role}"] = {"outputs": outputs, "diskGB": target.disk_gb,
                                             "hostKey": read_public(target.host_public)}
        require(len({operator, *(entry["hostKey"] for entry in entries.values())}) == len(entries) + 1,
                "production SSH keys must be distinct")
        inputs = digest({"shape": "production-pair-install-v1", "run": cfg.run,
                         "sourceSha256": cfg.manifest_sha256, "kexecSha256": cfg.kexec_sha256,
                         "operator": operator, "targets": entries})
        return inputs, operator, entries

    def production_inputs_sha256(self):
        """Read the current reviewed source, install closures and SSH pins for Plan approval."""
        try:
            return self._inputs()[0]
        except (OSError, ValueError, TypeError, KeyError):
            raise Refused("production install inputs rejected") from None

    def _run(self, call, argv, seconds, label, *, abort=None, foreground=True, expect_success=True, reserve=0):
        cancelled = abort or call.interrupted
        if cancelled():
            raise InterruptedError
        budget = min(seconds, call.deadline - call.monotonic() - STOP_ALLOWANCE - reserve)
        require(budget > 0, f"{label} has no remaining time")
        outcome = self.runner.run(argv, budget, label=label, cwd=call.directory, env=self.cfg.child_env(),
                                  foreground=foreground, grace=5, interrupted=cancelled)
        if outcome.reason == "interrupted" or cancelled():
            raise InterruptedError
        require(outcome.gone and call.monotonic() <= call.deadline, f"{label} did not settle within its bound")
        if expect_success:
            require(outcome.reason is None and outcome.code == 0, f"{label} failed")
        return outcome

    def _binding(self, call, host):
        binding = rescue.lease_binding(call.directory, host.phase, host.role, time.time())
        require(binding["serverId"] == host.server_id and binding["expires"] == call.plan.expires_at,
                "current install binding differs from the approved host")
        return binding

    def _fresh_binding(self, call, host, creds, *, abort=None, foreground=True):
        prefix = f"{host.phase}-{host.role}"
        pattern = f"{prefix}-binding-*.json"
        before = set(call.directory.glob(pattern))
        old = rescue.latest_binding(call.directory, prefix) if before else None
        self._run(call, self.cfg.py("infra", "cloud", "rehearsal_apply.py") +
                  ["binding", host.phase, *creds, "--role", host.role], 55, "provider install binding",
                  abort=abort, foreground=foreground)
        written = set(call.directory.glob(pattern)) - before
        require(len(written) == 1, "fresh provider install binding missing")
        newest = rescue.latest_binding(call.directory, prefix)
        require(rescue.read_json(written.pop())[0] == newest, "provider install binding is not the newest receipt")
        current = self._binding(call, host)
        if old is not None:
            require({key: value for key, value in old.items() if key != "observedAt"} == current,
                    "provider install binding changed")
        return current

    def _refresh(self, call, host, creds):
        def refresh(abort):
            self._fresh_binding(call, host, creds, abort=abort, foreground=False)

        return refresh_binding(call.interrupted, refresh)

    def _boot(self, call, host, creds):
        unit = boot_unit(call.plan.run, host.phase, host.role)
        argv = self.cfg.py("infra", "cloud", "rehearsal_provider_actions.py") + [
            "boot-installed", host.phase, host.role, *creds]
        try:
            self._run(call, bounded_unit(self.cfg, unit, argv), 240, "installed disk boot", reserve=25)
        except (Refused, InterruptedError, OSError):
            # A systemd-run client's exit does not stop the service it dispatched. Global teardown
            # independently verifies this exact unit along with the other pair writer units.
            self._run(call, [self.cfg.sudo, "-n", SYSTEMCTL, "stop", unit], 20, "stop installed boot unit",
                      abort=lambda: False, expect_success=False)
            raise

    def _readback(self, call, host, binding, disk, outputs, pin, abort):
        options = lease_host_steps.pinned_ssh_options(call.directory, 22, known_hosts=pin)
        units = (TARGET, BOOT_GATE, *ROLE_UNITS[host.role], *EXTRA_SERVICES[host.role], *MAINTENANCE)
        command = shlex.join(["sudo", "-n", "timeout", "--kill-after=5", "20", "bash", "-c", READBACK,
                              "terrace", outputs["system"], host.role, disk["canonical"], str(disk["size"]),
                              disk["bootId"], *units])
        ssh = [self.cfg.ssh or "ssh", *options, f"operator@{binding['ipv4']}"]
        deadline = min(call.monotonic() + 270, call.deadline - STOP_ALLOWANCE)
        while call.monotonic() < deadline:
            started = call.monotonic()
            # Retry only the SSH handshake while the host reboots. A successful handshake followed by
            # any disk, system, or writer verification failure is terminal.
            require(self._binding(call, host) == binding, "installed SSH binding changed")
            probe = self._run(call, [*ssh, "true"], min(25, deadline - started), "wait for installed SSH",
                              expect_success=False, abort=abort)
            if probe.reason is None and probe.code == 0:
                fact = self._run(call, [*ssh, command], 45, "read installed disk and writer hold", abort=abort).output
                match = PINNED_BOOT.fullmatch(fact)
                require(match is not None, "installed boot proof rejected")
                boot_id = match[1].decode("ascii")
                require(rescue.BOOT_ID.fullmatch(boot_id) and boot_id != disk["bootId"],
                        "installed boot reused the RAM boot")
                return boot_id
            retry_at = min(started + SSH_INTERVAL, deadline)
            while (remaining := retry_at - call.monotonic()) > 0:
                if abort():
                    raise InterruptedError
                time.sleep(min(0.1, remaining))
        raise Refused("installed SSH did not answer within its bound")

    def install(self, call, host):
        try:
            return self._install(call, host)
        except (Refused, InterruptedError):
            raise
        except (OSError, KeyError, TypeError, ValueError):
            raise Refused("production install evidence rejected") from None

    def _install(self, call, host):
        require(type(host) is Host and call.directory == self.cfg.run_directory and call.plan.run == self.cfg.run
                and (host.phase, host.role) in PHASE_HOSTS and call.step == f"install-{host.phase}-{host.role}",
                "production install call scope rejected")
        if call.interrupted():
            raise InterruptedError
        directory = lease.private_directory(call.directory)
        phase, role = host.phase, host.role
        prefix = f"{phase}-{role}"
        target = self.targets[(phase, role)]
        approved, operator, entries = self._inputs()
        require(approved == call.plan.production_inputs_sha256, "production install inputs changed after approval")
        outputs = entries[prefix]["outputs"]
        stage = lease.private_directory(target.host_stage)
        lease.read_private(stage / lease_install_plan.STAGED_KEY, 4096)
        manifest = private_json(directory, "lease.json", 4 * 1024 * 1024)
        require(manifest["schema"] == 1 and manifest["run"] == call.plan.run
                and manifest["expires"] == call.plan.expires_at
                and digest(manifest["baseline"]) == call.plan.baseline_sha256
                and not os.path.lexists(directory / "closed.json"), "production install lease drifted")
        config, review = lease.reviewed_phase_input(directory, phase)
        require(config["run"] == call.plan.run and lease.cohort_roles(config, phase) == lease.ROLES
                and review["sourceSha256"] == call.plan.creator_sha256
                and rescue.reviewed_bootstrap(directory, phase, role) is not None,
                "production bootstrap review rejected")
        created = private_json(directory, f"{phase}-created.json")
        require(lease.positive_id(host.server_id) in created["servers"]
                and lease.positive_id(host.ip_id) in created["primary_ips"]
                and str(host.server_id) not in manifest["baseline"]["servers"]
                and str(host.ip_id) not in manifest["baseline"]["primary_ips"],
                "install host was not exclusively created by the lease")
        require(not any(os.path.lexists(directory / f"{prefix}-{name}") for name in (
                "bootstrap-proof.json", "bootstrap-known-hosts", "kexec-dispatched.json", "ram-ready.json",
                "disk.json", "install.json", "install-dispatched.json", "installed.json",
                "installed-boot-dispatched.json", "installed-boot.json", "production-install-proof.json",
                )), "production install may already have been dispatched")
        identity = directory / lease_host_steps.OPERATOR_KEY
        lease.read_private(identity, 4096)
        require(public_key(self._run(call, [self.cfg.ssh_keygen or "ssh-keygen", "-y", "-f", str(identity)],
                                    5, "check installed operator key").output) == operator,
                "installed operator key differs from the review")
        creds = ["--directory", str(directory), "--credential-file", str(self.cfg.credential_file)]
        params = [str(directory), phase, role]
        stock = self.cfg.py("infra", "nixos", "stock_kexec.py") + params
        binding = self._fresh_binding(call, host, creds)
        with self._refresh(call, host, creds) as abort:
            self._run(call, stock + ["--pin-proof"], 320, "pin stock SSH", abort=abort)
            self._run(call, stock + ["--dispatch", str(Path(self.cfg.kexec_archive).resolve()), self.cfg.kexec_sha256],
                      300, "dispatch RAM installer", abort=abort)
            self._run(call, stock + ["--verify-ram"], 230, "verify RAM installer", abort=abort)
            self._run(call, stock + ["--inspect-target", str(target.disk_gb)], 130, "inspect whole disk", abort=abort)
            receipt, disk_sha = rescue.read_json(directory / f"{prefix}-disk.json")
            disk = receipt["disk"]
            ram = private_json(directory, f"{prefix}-ram-ready.json")
            require(receipt["binding"] == binding and disk["bootId"] == ram["bootId"]
                    and rescue.BOOT_ID.fullmatch(disk["bootId"]) and disk["device"] == outputs["device"]
                    and rescue.DISK.fullmatch(disk["canonical"]) and stock_kexec.disk_size_fits(disk["size"], target.disk_gb),
                    "whole-disk receipt differs from the approved RAM target")
            plan = self.cfg.py("infra", "nixos", "lease_install_plan.py") + params + [
                "--outputs", str(target.outputs), "--host-stage", str(target.host_stage),
                "--host-public", str(target.host_public)]
            approved_line = PLAN_DIGEST.fullmatch(self._run(call, plan, 30, "record install plan", abort=abort).output)
            install, install_sha = rescue.read_json(directory / f"{prefix}-install.json")
            require(approved_line is not None and approved_line[1].decode("ascii") == install_sha
                    and install == {"diskSha256": disk_sha, **{name: outputs[name]
                                                             for name in lease_install_plan.PLAN_FIELDS}},
                    "recorded install plan differs from approved outputs")
            pin = directory / f"{prefix}-installed-known-hosts"
            fingerprint = entries[prefix]["hostKey"]
            key = rescue.known_key(lease.read_private(pin, 4096), binding["ipv4"], fingerprint.encode("ascii"))
            require(key != receipt["rescueKey"], "installed SSH pin matches the RAM installer")
            # Reserve time for reboot, the final binding and an installed boot probe.
            self._run(call, self.cfg.py("infra", "nixos", "rescue_install.py") + params +
                      ["--install-approved-sha", install_sha], 2700 if role == "app" else 1000,
                      "install reviewed production system", abort=abort, reserve=300)
        installed = private_json(directory, f"{prefix}-installed.json")
        require(installed == {"binding": binding, "system": outputs["system"], "planSha256": install_sha,
                              "mountedExt4Verified": True, "installedHostKey": key},
                "installed disk receipt rejected")
        dispatched = private_json(directory, f"{prefix}-install-dispatched.json")
        require(dispatched == {"binding": binding, "diskSha256": disk_sha, "planSha256": install_sha},
                "disk format dispatch differs from reviewed disk")
        self._boot(call, host, creds)
        require(private_json(directory, f"{prefix}-installed-boot.json") == self._fresh_binding(call, host, creds)
                == binding, "installed boot binding rejected")
        pin_data = lease.read_private(pin, 4096)
        require(rescue.known_key(pin_data, binding["ipv4"], fingerprint.encode("ascii")) == key,
                "installed SSH pin changed before readback")
        with self._refresh(call, host, creds) as abort:
            boot = self._readback(call, host, binding, disk, outputs, pin, abort)
        if call.interrupted():
            raise InterruptedError
        require(self._binding(call, host) == binding and pin_data == lease.read_private(pin, 4096)
                and call.monotonic() <= call.deadline,
                "installed SSH pin changed during readback or install exceeded its bound")
        pin_sha = hashlib.sha256(key.encode("ascii")).hexdigest()
        lease.write_private(directory / f"{prefix}-production-install-proof.json", {
            "productionInputsSha256": approved, "serverId": host.server_id, "ipId": host.ip_id,
            "diskSha256": disk_sha, "planSha256": install_sha, "pinSha256": pin_sha,
            "installedBootId": boot, "blankDiskVerified": True, "writersHeld": True,
        })
        return Install(host, approved, disk_sha, pin_sha, True, True)
