"""Prepare and deliver the four disposable production host identities."""

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import sys
import time

import rehearsal_lease as lease
import rehearsal_production_pair as pair
from rehearsal_pair_app_probe import FIXTURE_ROLES
from rehearsal_lease_driver import Runner
from rehearsal_pair_install import PHASE_HOSTS, STOP_ALLOWANCE, read_public, rescue

RECEIPT = "production-pair-secrets.json"
PREPARED = "production-pair-secrets-started.json"
ESCROW = "production-pair-secrets-escrow.age"
INPUTS = frozenset(("tls/certificate", "tls/key", "backup/primary/repository-password", "backup/primary/sftp-key"))
ROLE_FILES = ("role", "features", "recipient", "ssh_host_ed25519_key.pub", "secrets.sops.json")
STAGING_SECONDS = 360
FILE_LIMIT = 1024 * 1024
AGE_RECIPIENT = re.compile(r"age1[02-9ac-hj-np-z]{58}")

# Runner owns this process group. Reopen the private file without following links,
# verify the exact reviewed bytes, and provide those bytes through stdin only.
PRIVATE_STDIN = r"""
import hashlib, os, stat, sys
path, expected, limit = sys.argv[1:4]
fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
info = os.fstat(fd)
if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1 or not 0 < info.st_size <= int(limit)):
    raise SystemExit(1)
digest = hashlib.sha256()
while block := os.read(fd, 65536):
    digest.update(block)
current = os.fstat(fd)
if (digest.hexdigest() != expected or current.st_mtime_ns != info.st_mtime_ns
        or current.st_ctime_ns != info.st_ctime_ns or current.st_size != info.st_size):
    raise SystemExit(1)
os.lseek(fd, 0, os.SEEK_SET)
os.dup2(fd, 0)
os.close(fd)
os.execvpe(sys.argv[4], sys.argv[4:], os.environ)
"""


APP_USERS_STDIN = r"""
import json, os, secrets, sys
roles = json.loads(sys.argv[1])
source, sink = os.pipe()
data = json.dumps([
    {"username": name, "email": name + "@terrace.invalid", "roles": permissions,
     "password": secrets.token_hex(32)} for name, permissions in roles.items()
]).encode()
if len(data) >= 4096 or os.write(sink, data) != len(data):
    raise SystemExit(1)
os.close(sink)
os.dup2(source, 0)
os.close(source)
os.execv(sys.argv[2], sys.argv[2:])
"""


def private_stdin(argv, path, expected, *, python=sys.executable, limit=FILE_LIMIT):
    return [python, "-I", "-B", "-c", PRIVATE_STDIN, str(path), expected, str(limit), *argv]


def file_sha(path, limit=FILE_LIMIT):
    return hashlib.sha256(lease.read_private(path, limit)).hexdigest()


def store_path(directory, phase):
    pair.require(phase in lease.PHASES, "secrets phase rejected")
    return directory / f"production-pair-{phase}-secrets"


def role_path(directory, phase, role):
    pair.require(role in lease.ROLES, "secrets role rejected")
    return store_path(directory, phase) / "hosts" / role


@dataclass(frozen=True)
class HostStage:
    stage: Path
    public: Path
    ciphertext: Path
    ciphertext_sha256: str


def installed_stage(directory, approved_sha256):
    directory = lease.private_directory(directory)
    path = directory / RECEIPT
    raw = lease.read_private(path, 65536)
    pair.require(pair.is_digest(approved_sha256) and hashlib.sha256(raw).hexdigest() == approved_sha256,
                 "staging receipt differs from its separately approved digest")
    receipt = lease.parse_json(raw)
    pair.require(receipt["schema"] == 1 and receipt["run"] == directory.name
                 and pair.is_digest(receipt["inputsSha256"])
                 and set(receipt["roles"]) == {f"{phase}-{role}" for phase, role in PHASE_HOSTS}
                 and AGE_RECIPIENT.fullmatch(receipt["escrowRecipient"]), "staging receipt rejected")
    return receipt


class PairHostSecrets:
    """Use one separately reviewed stage receipt for both synthetic phases."""

    def __init__(self, directory, approved_stage_sha256, transfer):
        self.directory = Path(directory)
        self.approved = approved_stage_sha256
        self.transfer = transfer

    def _stage(self, phase, role, receipt):
        name = f"{phase}-{role}"
        entry = receipt["roles"][name]
        store = lease.private_directory(role_path(self.directory, phase, role))
        public = store / "ssh_host_ed25519_key.pub"
        cipher = store / "secrets.sops.json"
        stage = Path(entry["stage"])
        pair.require(stage.is_absolute() and stage.resolve() == stage and stage.name == name
                     and stage.parent.name == self.directory.name and entry["hostKey"] == read_public(public)
                     and file_sha(cipher) == entry["ciphertextSha256"],
                     "phase-bound host key or encrypted store changed")
        marker = store / "replacement"
        if phase == "replacement":
            pair.require(lease.read_private(marker, 32) == b"replacement\n", "replacement secret store marker absent")
        else:
            pair.require(not os.path.lexists(marker), "original secret store is marked for replacement")
        return HostStage(stage, public, cipher, entry["ciphertextSha256"])

    def stages(self):
        receipt = installed_stage(self.directory, self.approved)
        return {key: self._stage(*key, receipt) for key in PHASE_HOSTS}

    def deploy_secrets(self, call, endpoint):
        try:
            if call.interrupted():
                raise InterruptedError
            role = endpoint.host.role
            phase = endpoint.host.phase
            pair.require(call.directory == self.directory == self.directory.resolve()
                         and call.plan.run == self.directory.name
                         and (phase, role) in PHASE_HOSTS
                         and call.step == ("seed-and-check" if phase == "original" else f"restore-{role}"),
                         "sealed secret delivery scope rejected")
            receipt = installed_stage(self.directory, self.approved)
            stage = self._stage(phase, role, receipt)
            pin = lease.read_private(endpoint.pin, 4096).decode("ascii").strip().split()
            pair.require(len(pin) == 3 and pin[:2] == [endpoint.address, "ssh-ed25519"]
                         and rescue.ed25519_key(pin[2]).decode("ascii") == receipt["roles"][f"{phase}-{role}"]["hostKey"],
                         "secret store host key differs from the installed pin")
            self.transfer(call, endpoint, stage.ciphertext, stage.ciphertext_sha256)
            pair.require(self._stage(phase, role, installed_stage(self.directory, self.approved)) == stage,
                         "secret store changed during delivery")
        except InterruptedError:
            raise
        except Exception:
            raise pair.Refused("production host encrypted delivery did not verify") from None


def _inputs(path, expected):
    raw = lease.read_private(path, 65536)
    pair.require(pair.is_digest(expected) and hashlib.sha256(raw).hexdigest() == expected,
                 "external secret sources differ from their separately approved digest")
    config = lease.parse_json(raw)
    pair.require(set(config) == {"schema", "roles"} and config["schema"] == 1 and set(config["roles"]) == set(lease.ROLES),
                 "secret source roles rejected")
    result = {}
    for role in lease.ROLES:
        sources = config["roles"][role]
        pair.require(set(sources) == INPUTS, "secret source names differ from the manual-TLS primary-only profile")
        result[role] = {}
        for name, value in sources.items():
            path = Path(value)
            pair.require(path.is_absolute() and path.resolve() == path, "secret source path rejected")
            lease.private_directory(path.parent)
            result[role][name] = (path, file_sha(path, 65536))
    for name in ("backup/primary/repository-password", "backup/primary/sftp-key"):
        pair.require(result["app"][name][1] != result["relay"][name][1], "primary backup role credentials are shared")
    return result


def prepare(directory, scratch, tool, inputs, approval, runner, *, interrupted=lambda: False,
            monotonic=time.monotonic, tool_path=None):
    directory = lease.private_directory(directory)
    scratch = lease.private_directory(scratch)
    lease.expected_names(directory.name)
    pair.require(directory.resolve() == directory and scratch.resolve() == scratch
                 and not scratch.is_relative_to(directory) and not directory.is_relative_to(scratch),
                 "staging roots must be distinct and canonical")
    pair.require(not any(os.path.lexists(directory / name) for name in (
        PREPARED, RECEIPT, ESCROW, pair.STARTED, "lease.json", "closed.json",
    )), "this stage may already have been attempted")
    tool = Path(tool)
    pair.require(tool.is_absolute() and tool == tool.resolve() and tool.is_file() and os.access(tool, os.X_OK),
                 "native terrace-secrets tool path rejected")
    source = _inputs(inputs, approval)
    end = monotonic() + STAGING_SECONDS
    home = scratch / directory.name
    env = {"PATH": tool_path or os.environ["PATH"], "HOME": str(scratch), "LANG": "C.UTF-8",
           "TERRACE_SECRETS_SCRATCH": str(scratch)}

    def invoke(argv, *, extra=None, seconds=35):
        if interrupted():
            raise InterruptedError
        budget = min(seconds, end - monotonic() - STOP_ALLOWANCE)
        pair.require(budget > 0, "secrets staging deadline reached")
        outcome = runner.run(argv, budget, label="prepare disposable host secrets", cwd=directory,
                             env={**env, **(extra or {})}, grace=5, interrupted=interrupted)
        if outcome.reason == "interrupted" or interrupted():
            raise InterruptedError
        pair.require(outcome.code == 0 and outcome.reason is None and outcome.gone and monotonic() < end,
                     "native secrets stage command failed")
        return outcome.output

    pair.require(invoke(["stat", "-f", "-c", "%T", "--", str(scratch)], seconds=5).strip() == b"tmpfs",
                 "host SSH key staging requires a private Linux tmpfs")
    lease.write_private(directory / PREPARED, {"run": directory.name, "inputsSha256": approval})
    home.mkdir(mode=0o700)
    escrow = directory / ESCROW
    original = store_path(directory, "original")
    replacement = store_path(directory, "replacement")
    original.mkdir(mode=0o700)
    replacement.mkdir(mode=0o700)
    invoke([str(tool), "escrow", "create", str(escrow)], extra={"TERRACE_SECRETS_STORE": str(original)})
    lease.read_private(escrow, 4096)
    escrow_pub = (original / "escrow.recipient").read_text(encoding="ascii").strip()
    pair.require(AGE_RECIPIENT.fullmatch(escrow_pub), "synthetic escrow recipient rejected")
    shutil.copy2(original / "escrow.recipient", replacement / "escrow.recipient")
    roles = {}
    for phase, role in PHASE_HOSTS:
        name = f"{phase}-{role}"
        store = store_path(directory, phase)
        stage = home / name
        extra = {"TERRACE_SECRETS_STORE": str(store), "TERRACE_ESCROW_RECIPIENT": escrow_pub,
                 "SOPS_AGE_KEY_FILE": str(escrow)}
        command = [str(tool), "host", "create", role, "--role", role, "--stage", str(stage)]
        if phase == "replacement":
            old = role_path(directory, "original", role)
            new = role_path(directory, phase, role)
            new.mkdir(mode=0o700, parents=True)
            for filename in ROLE_FILES:
                shutil.copy2(old / filename, new / filename)
            invoke([*command, "--replace"], extra=extra)
            invoke([str(tool), "rekey", role], extra=extra)
        else:
            invoke(command, extra=extra)
            invoke([str(tool), "generate", role], extra=extra)
            for secret, (path, sha) in sorted(source[role].items()):
                invoke(private_stdin([str(tool), "set", role, secret], path, sha, limit=65536), extra=extra)
            if role == "app":
                invoke([sys.executable, "-I", "-B", "-c", APP_USERS_STDIN, json.dumps(FIXTURE_ROLES),
                        str(tool), "set", role, "rehearsal/users-json", "--rehearsal"], extra=extra)
        check = [str(tool), "check", role] + (["--rehearsal"] if role == "app" else [])
        invoke(check, extra=extra)
        lease.private_directory(stage)
        lease.read_private(stage / "ssh_host_ed25519_key", 4096)
        role_dir = lease.private_directory(role_path(directory, phase, role))
        fingerprint = read_public(role_dir / "ssh_host_ed25519_key.pub")
        pair.require(fingerprint == read_public(stage / "ssh_host_ed25519_key.pub"), "staged host key differs from native store")
        roles[name] = {"stage": str(stage), "hostKey": fingerprint, "ciphertextSha256": file_sha(role_dir / "secrets.sops.json")}
    pair.require(len({entry["hostKey"] for entry in roles.values()}) == len(PHASE_HOSTS),
                 "production stage reused an SSH key")
    lease.write_private(directory / RECEIPT, {"schema": 1, "run": directory.name, "inputsSha256": approval,
                                             "escrowRecipient": escrow_pub, "roles": roles})
    return file_sha(directory / RECEIPT, 65536)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--tool", required=True, type=Path)
    parser.add_argument("--inputs", required=True, type=Path)
    parser.add_argument("--approved-input-sha", required=True)
    args = parser.parse_args(argv)
    interrupted = False

    def stop(_signal, _frame):
        nonlocal interrupted
        interrupted = True

    previous = {sig: signal.getsignal(sig) for sig in pair.SIGNALS}
    runner = Runner()
    try:
        os.umask(0o077)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        for sig in previous:
            signal.signal(sig, stop)
        digest = prepare(args.directory, args.scratch, args.tool, args.inputs, args.approved_input_sha,
                         runner, interrupted=lambda: interrupted)
    except (Exception, KeyboardInterrupt):
        raise SystemExit("Disposable production secret staging failed. Preserve the private run evidence.") from None
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    print(f"Production host stage receipt SHA-256 {digest}")


if __name__ == "__main__":
    main()
