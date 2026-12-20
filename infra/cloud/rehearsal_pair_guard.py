"""Lease and systemd boundaries for a single approved production pair."""

import hashlib
import os
from pathlib import Path
import pwd
import time

import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_timer as timer
from rehearsal_production_pair import Refused, STARTED, digest, is_digest, private_json, require


def writer_units(run):
    lease.expected_names(run)
    prefix = f"terrace-cloud-{run}"
    return [
        *(f"{prefix}-{phase}-{action}.service" for phase in ("foundation", *lease.PHASES)
          for action in ("preview", "apply")),
        *(f"{prefix}-{phase}-{role}-apply.service" for phase in lease.PHASES for role in lease.ROLES),
    ]


def _writer_unit(run, phase, action):
    lease.expected_names(run)
    require(phase in ("foundation", *lease.PHASES) and action in ("preview", "apply"),
            "writer phase or action rejected")
    return f"terrace-cloud-{run}-{phase}-{action}.service"


def bounded_writer_unit(cfg, phase, action, argv):
    """Build a pair preview/apply unit from the existing lease-driver bounds."""
    unit = _writer_unit(cfg.run, phase, action)
    uid = os.getuid()
    owner = pwd.getpwuid(uid).pw_name
    require(uid != 0 and cfg.user == owner and owner != "root", "writer unit owner rejected")
    require(bool(argv) and isinstance(argv[0], str) and Path(argv[0]).is_absolute(),
            "absolute reviewed writer executable required")
    command = driver.bounded_unit(cfg, unit, argv)
    required = ("--service-type=exec", "--property=KillMode=control-group",
                "--property=RuntimeMaxSec=230", "--property=TimeoutStopSec=10s",
                "--property=UMask=0077", "--property=NoNewPrivileges=yes",
                "--unit=" + unit, "--uid=" + cfg.user)
    require(all(item in command for item in required), "base writer unit bounds changed")
    path_index = next((index for index, item in enumerate(command) if item.startswith("--setenv=PATH=")), None)
    require(path_index is not None and command[path_index + 1:] == list(argv), "base writer command shape changed")
    return command[:path_index + 1] + ["--property=LimitCORE=0", "--"] + command[path_index + 1:]


def verify_writer_identity(run, phase, action, *, user=None, pid=None, cgroup=None, read_properties=timer.read_properties):
    """Require this process to be the main process of one exact bounded preview/apply unit."""
    unit = _writer_unit(run, phase, action)
    uid = os.getuid()
    owner = pwd.getpwuid(uid).pw_name
    require(uid != 0 and owner != "root" and user == owner, "writer unit owner mismatch or root process")
    pid = os.getpid() if pid is None else pid
    cgroup = Path("/proc/self/cgroup").read_text() if cgroup is None else cgroup
    require(type(pid) is int and pid > 1 and any(line.rpartition(":")[2] == "/system.slice/" + unit
                                                  for line in cgroup.splitlines()),
            "not running in the exact approved writer unit")
    expected = {"Id": unit, "MainPID": str(pid), "ControlPID": "0", "User": user,
                "KillMode": "control-group", "Type": "exec",
                "RuntimeMaxUSec": "3min 50s", "TimeoutStopUSec": "10s", "UMask": "0077",
                "NoNewPrivileges": "yes", "LimitCORE": "0", "LimitCORESoft": "0"}
    require(read_properties(unit, expected) == expected, "writer unit identity or bounds rejected")
    return unit


class PairGuard:
    """Own only the units of a fresh run, leaving expiry armed through the final audit."""

    def __init__(self, config, runner, plan, credential_sha256):
        self.cfg = config
        self.runner = runner
        self.plan = plan
        self.credential = credential_sha256
        self.writers = writer_units(plan.run)
        self.expiry = driver.timer_units(plan.run)
        self.claimed = False
        self.armed = False

    def _scope(self, call, step):
        require(call.step == step and call.directory == self.cfg.run_directory
                and call.directory.name == self.plan.run and self.plan == call.plan
                and lease.private_directory(call.directory) == call.directory.resolve()
                and private_json(call.directory, STARTED) == {
                    "run": self.plan.run, "approvedSha256": self.plan.approval_sha256(),
                }, "pair guard scope mismatch")

    def _inputs(self):
        cfg = self.cfg
        require(is_digest(self.credential) and hashlib.sha256(
            lease.read_private(cfg.credential_file, 4096).strip()).hexdigest() == self.credential,
            "provider credential drift")
        require(driver.tree_manifest(cfg.source) == cfg.manifest_sha256
                and lease.read_private(cfg.run_directory / "rehearsal_lease.py", 65536)
                == (cfg.source / "infra/cloud/rehearsal_lease.py").read_bytes(),
                "staged source or expiry cleanup code changed")

    def _manifest(self):
        manifest = private_json(self.cfg.run_directory, "lease.json", 4 * 1024 * 1024)
        require(type(manifest["schema"]) is int and manifest["schema"] == 1
                and manifest["run"] == self.plan.run and manifest["credentialSha256"] == self.credential
                and type(manifest["expires"]) is int and manifest["expires"] == self.plan.expires_at
                and set(manifest["baseline"]) == set(lease.INVENTORY)
                and digest(manifest["baseline"]) == self.plan.baseline_sha256, "pair lease scope drift")
        return manifest

    def _command(self, call, argv, *, stopping=False, foreground=True):
        if call.interrupted():
            raise InterruptedError
        # Reserve time for the supervisor to terminate and reap the child group.
        remaining = call.deadline - call.monotonic() - 25
        require(remaining > 0, "insufficient pair command budget")
        result = self.runner.run(argv, remaining, label=call.step, cwd=call.directory, env=self.cfg.child_env(),
                                 grace=5, interrupted=call.interrupted, foreground=foreground)
        if result.reason == "interrupted":
            raise InterruptedError
        # A --collect unit can disappear between the status read and stop.
        require(result.gone and result.reason is None and result.code in ((0, 5) if stopping else (0,)),
                "pair guard command failed")
        return result.output

    def _tool(self, call, script, action, *args):
        argv = self.cfg.py("infra", "cloud", script) + [
            action, "--directory", str(call.directory), "--credential-file", str(self.cfg.credential_file), *args]
        self._command(call, argv)

    def _absent(self, call, units):
        for unit in units:
            expected = {"Id": unit, "ActiveState": "inactive", "SubState": "dead", "LoadState": "not-found",
                        "Job": ""}
            if unit.endswith(".service"):
                expected.update(MainPID="0", ControlPID="0", ControlGroup="")
            command = [driver.SYSTEMCTL, "show", unit, "--property=" + ",".join(expected), "--all"]
            for attempt in range(5):
                lines = self._command(call, command).decode("ascii").splitlines()
                if sorted(lines) == sorted(f"{key}={value}" for key, value in expected.items()):
                    if not unit.endswith(".service"):
                        break
                    try:
                        (timer.CGROUP / unit).lstat()
                    except FileNotFoundError:
                        break
                if not self.claimed or attempt == 4:
                    raise lease.Rejected("pair unit or cgroup remains or systemd response incomplete")
                time.sleep(0.2)
        return True

    def arm_expiry(self, call):
        self._scope(call, "arm-expiry")
        require(not self.claimed and not any(os.path.lexists(call.directory / filename) for filename in (
            "lease.json", "lock", "closed.json", "timer-armed.json")), "pair lease already used")
        self._inputs()
        self._absent(call, self.writers + self.expiry)
        self.claimed = True
        self._tool(call, "rehearsal_lease.py", "prepare", "--run", self.plan.run,
                   "--expires", str(self.plan.expires_at))
        self._manifest()
        self._inputs()
        self._tool(call, "rehearsal_timer.py", "arm")
        self._tool(call, "rehearsal_timer.py", "ready")
        self.armed = True
        return True

    def _external_authority(self, authority):
        from rehearsal_production_transition import Authority
        require(type(authority) is Authority and authority.plan == self.plan
                and authority.approved_sha256 == self.plan.approval_sha256()
                and authority.adapter_sha256 == self.plan.adapter_sha256
                and authority.credential_sha256 == self.credential
                and authority.current_production_inputs_sha256() == self.plan.production_inputs_sha256,
                "external production approval or identity rejected")
        self._inputs()
        manifest = self._manifest()
        require(private_json(self.cfg.run_directory, STARTED) == {
            "run": self.plan.run, "approvedSha256": authority.approved_sha256,
        }, "durable production approval receipt rejected")
        timer.check_ready(self.cfg.run_directory, manifest, self.cfg.credential_file)

    def expiry_ready(self):
        """Parent transition readiness for retirement and cleanup, not a writer-unit check."""
        require(self.armed, "expiry has not been armed")
        self._inputs()
        timer.check_ready(self.cfg.run_directory, self._manifest(), self.cfg.credential_file)
        return True

    def writer_expiry_ready(self, authority, phase, action):
        """Read expiry authority from an external plan while in its exact bounded writer unit."""
        require(verify_writer_identity(self.plan.run, phase, action, user=self.cfg.user)
                in self.writers, "writer unit is outside the claimed run scope")
        self._external_authority(authority)
        return True

    def stop_local_writers(self, call):
        self._scope(call, "stop-local-writers")
        self.runner.abort_current()
        if self.claimed:
            for unit in self.writers:
                state = self._command(call, [driver.SYSTEMCTL, "show", unit, "--property=LoadState", "--value"])
                if state != b"not-found\n":
                    require(state == b"loaded\n", "pair writer state unknown")
                    self._command(call, [self.cfg.sudo, "-n", driver.SYSTEMCTL, "stop", unit], stopping=True)
        return self._settled(call) and self._absent(call, self.writers)

    def _settled(self, call):
        remaining = call.deadline - call.monotonic()
        require(remaining > 0 and self.runner.settle(min(30, remaining)) is True,
                "pair child processes not verified gone")
        return True

    def verify_local(self, call):
        self._scope(call, "verify-local")
        return self._settled(call) and self._absent(call, self.writers)

    def disarm_expiry(self, call):
        self._scope(call, "disarm-expiry")
        require(self.claimed, "pair timer scope not claimed")
        self._inputs()
        self._manifest()
        self._absent(call, self.writers)
        self._tool(call, "rehearsal_timer.py", "disarm")
        self.armed = False
        return True

    def verify_expiry_inactive(self, call):
        self._scope(call, "verify-expiry-inactive")
        require(self.claimed and not self.armed, "disarm has not completed")
        return self._settled(call) and self._absent(call, self.expiry + self.writers)
