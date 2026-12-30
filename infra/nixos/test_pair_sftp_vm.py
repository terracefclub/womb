"""Exercise production repository initialization and key-level SFTP on isolated stock Debian."""

import argparse
from contextlib import contextmanager
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace

import test_stock_kexec_native as stock


install = stock.install
ROLES = ("app", "relay")
LOOPBACK = "127.0.0.1"
PROBE = "terrace-pair-test"
REPO_FILE = "storage-probe.bin"
SHELL_TOKEN = "pair-sftp-shell-command-ran"


class RepositoryRunner:
    """Route the production child commands to the isolated guest's SSH port."""

    def __init__(self, args, run, runner, facts):
        self.args = args
        self.run_prefix = run[:8]
        self.runner = runner
        self.facts = facts

    def run(self, argv, timeout, **kwargs):
        argv = list(argv)
        alias = f"-oHostKeyAlias={LOOPBACK}"
        account = rf"tr-(app|relay)-w-{self.run_prefix}@127\.0\.0\.1"
        if argv[0] == self.args.restic:
            repo_arg = argv.index("--repo") + 1
            ssh_arg = argv.index("--option") + 1
            match = re.fullmatch(rf"sftp://{account}:22/repository/\1", argv[repo_arg])
            install.require(match is not None and argv[ssh_arg].startswith("sftp.args="),
                            "unexpected production Restic transport")
            role = match[1]
            operation = argv[repo_arg + 1]
            install.require(operation in ("init", "snapshots"), "unexpected production Restic command")
            argv[repo_arg] = argv[repo_arg].replace(f"{LOOPBACK}:22/", f"{LOOPBACK}:{self.args.port}/", 1)
            argv[ssh_arg] += " " + alias
        else:
            install.require(argv[0] == self.args.sftp and "-b" in argv, "unexpected production SFTP command")
            match = re.fullmatch(account, argv[-1])
            install.require(match is not None, "unexpected production SFTP endpoint")
            role = match[1]
            batch = Path(argv[argv.index("-b") + 1]).read_text()
            if batch == f"@cd /repository/{role}\n@ls -1a\n":
                operation = "list"
            else:
                install.require(batch.startswith(f"get /repository/{role}/config "),
                                "unexpected production SFTP batch")
                operation = "read-config"
            argv[1:1] = ["-P", str(self.args.port), alias]
        summary = {"role": role, "operation": operation}
        self.facts["repositoryCommand"] = summary
        result = self.runner.run(argv, timeout, **kwargs)
        summary.update(status=result.code, stopReason=result.reason, reaped=result.gone)
        if operation == "snapshots":
            try:
                body = json.loads(result.output)
            except (UnicodeDecodeError, ValueError):
                summary["stdoutShape"] = "invalid-json"
            else:
                summary["stdoutShape"] = "array" if type(body) is list else "non-array-json"
            diagnostic = getattr(result, "stderr", b"") or b""
            summary["stderrPresent"] = bool(diagnostic)
            summary["sshDiagnostic"] = b"subprocess ssh:" in diagnostic
        return result


def helper_from(path, sha256):
    source = path.read_bytes()
    install.require(len(source) <= 65536 and hashlib.sha256(source).hexdigest() == sha256,
                    "reviewed SFTP helper digest differs")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cloud"))
    module = ModuleType("pair_sftp_native_fixture_helper")
    module.__file__ = str(path)
    sys.modules[module.__name__] = module
    exec(compile(source, str(path), "exec"), module.__dict__)
    return module


def client_options(directory, identity):
    return ["-F", "/dev/null", "-i", str(identity), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "IdentityAgent=none", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={directory / 'role-known-hosts'}", "-o", "GlobalKnownHostsFile=/dev/null",
            "-o", "HostKeyAlgorithms=ssh-ed25519", "-o", "ControlMaster=no",
            "-o", "UpdateHostKeys=no", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=5"]


def sftp(args, directory, identity, username, command, *, allowed):
    argv = [args.sftp, *client_options(directory, identity), "-P", str(args.port), "-q", "-b", "-",
            f"{username}@{LOOPBACK}"]
    result = subprocess.run(argv, input=(command + "\n").encode(), cwd=directory,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=12, check=False)
    if not allowed and command.split(" ", 1)[0] in ("put", "rm", "rename"):
        install.require(result.returncode not in (0, 255), "storage policy test requires a working SSH transport")
    install.require((result.returncode == 0) is allowed, "stock SFTP role authorization differed")


def no_shell(args, directory, identity, username):
    argv = [args.ssh, *client_options(directory, identity), "-p", str(args.port), "-T",
            f"{username}@{LOOPBACK}", f"printf '{SHELL_TOKEN}\\n'"]
    result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=12, check=False)
    install.require(result.returncode != 0 and SHELL_TOKEN.encode() not in result.stdout,
                    "SFTP role key ran a shell command")


def verify_role(args, directory, role, writer, reader):
    other = next(candidate for candidate in ROLES if candidate != role)
    username = f"tr-{role}-w-{stock.FIXTURE_RUN[:8]}"
    wrong_user = f"tr-{other}-w-{stock.FIXTURE_RUN[:8]}"
    content = f"synthetic bytes for {role}\n"
    fixture = f"{role}-contents"
    written = f"/repository/{role}/{REPO_FILE}"
    wrong = f"/repository/{other}/{REPO_FILE}"
    stock.private_text(directory / fixture, content)

    sftp(args, directory, writer, username, f"put {fixture} {written}", allowed=True)
    sftp(args, directory, writer, username, f"get {written} {role}-writer-copy", allowed=True)
    install.require((directory / f"{role}-writer-copy").read_text() == content, "writer readback bytes differ")
    sftp(args, directory, writer, username, f"get {wrong} {role}-writer-forbidden", allowed=False)
    sftp(args, directory, writer, username, f"put {fixture} /repository/{other}/forbidden-{role}", allowed=False)
    sftp(args, directory, writer, wrong_user, f"get {wrong} {role}-wrong-account", allowed=False)
    time.sleep(6)  # Let OpenSSH expire the deliberate wrong-account authentication penalty.
    no_shell(args, directory, writer, username)

    sftp(args, directory, reader, username, f"get {written} {role}-reader-copy", allowed=True)
    install.require((directory / f"{role}-reader-copy").read_text() == content, "reader readback bytes differ")
    sftp(args, directory, reader, username, f"put {fixture} /repository/{role}/forbidden-reader", allowed=False)
    sftp(args, directory, reader, username, f"rm {written}", allowed=False)
    sftp(args, directory, reader, username, f"rename {written} /repository/{role}/forbidden-rename", allowed=False)
    sftp(args, directory, reader, username, f"get {wrong} {role}-reader-forbidden", allowed=False)
    sftp(args, directory, reader, username, f"put {fixture} /repository/{other}/forbidden-reader", allowed=False)
    sftp(args, directory, reader, wrong_user, f"ls /repository/{other}", allowed=False)
    time.sleep(6)
    no_shell(args, directory, reader, username)
    sftp(args, directory, reader, username, f"get {written} {role}-reader-after-denials", allowed=True)
    install.require((directory / f"{role}-reader-after-denials").read_text() == content,
                    "denied reader operation changed repository state")


def initialize_repositories(args, directory, run, expires, pin, writers, readers, facts):
    from rehearsal_lease_driver import Runner
    from rehearsal_pair_repository import PairRepository, RECEIPT, RoleCredential
    import rehearsal_production_pair as pair

    workspace = directory / run
    workspace.mkdir(mode=0o700)
    known_hosts = workspace / "known-hosts"
    stock.private_text(known_hosts, pin)
    endpoint = SimpleNamespace(run=run, host=LOOPBACK, expires_at=expires, known_hosts=known_hosts)
    credentials = []
    for role in ROLES:
        username = f"tr-{role}-w-{run[:8]}"
        password = workspace / f"{role}-repository-password"
        stock.private_text(password, secrets.token_hex(32) + "\n")
        credentials.append(RoleCredential(role, username, run, LOOPBACK, writers[role], password,
                                          known_hosts, f"repository/{role}"))
    adapter = PairRepository(endpoint, credentials, RepositoryRunner(args, run, Runner(), facts),
                             args.restic, sftp=args.sftp)
    plan = SimpleNamespace(run=run, pair_run="a2" * 16)
    call = pair.Call(plan, workspace, "initialize-storage", 135, lambda: False,
                     time.monotonic() + 135, time.monotonic)
    configs = adapter.initialize(call)
    receipt = pair.private_json(workspace, RECEIPT)
    install.require(set(configs) == set(ROLES) and len(set(configs.values())) == 2
                    and receipt["pairRun"] == plan.pair_run and receipt["storageRun"] == run
                    and receipt["host"] == LOOPBACK and receipt["hostPinSha256"] == hashlib.sha256(pin.encode()).hexdigest()
                    and receipt["repositoryConfigSha256"] == configs, "production repository receipt differs")
    facts["repositoriesInitialized"] = True
    for role in ROLES:
        target = f"{role}-reader-restic-config"
        sftp(args, directory, readers[role], f"tr-{role}-w-{run[:8]}",
             f"get /repository/{role}/config {target}", allowed=True)
        install.require(hashlib.sha256((directory / target).read_bytes()).hexdigest() == configs[role],
                        "reader Restic configuration differs from initialization receipt")
    facts["readerConfigsMatch"] = True


@contextmanager
def storage_host(args, directory, facts):
    """Boot the pinned stock image and yield its proven SSH identity, like a leased host."""
    nonce = secrets.token_hex(32)
    stock.private_text(directory / f"{stock.PREFIX}-bootstrap-nonce", nonce + "\n")
    operator = directory / "operator-ed25519"
    operator_public = stock.key(operator)
    seed = directory / "seed.img"
    stock.render_seed(args, directory, seed, nonce, operator_public)
    overlay = directory / "guest.qcow2"
    efi_vars = directory / "efi-vars.fd"
    variables = Path(args.ovmf_vars).read_bytes()
    install.require(0 < len(variables) <= 8 * 1024 * 1024, "OVMF variable store rejected")
    efi_vars.write_bytes(variables)
    install.checked_process([args.qemu_img, "create", "-f", "qcow2", "-F", "qcow2", "-b", str(args.base),
                             str(overlay), "12G"], 10)
    serial = bytearray()

    with tempfile.TemporaryDirectory(prefix="terrace-pair-sftp-qmp-", dir="/tmp") as qmp, stock.guest(
        args, overlay, seed, serial, facts, Path(qmp) / "qmp.sock", efi_vars, memory_mib=2048, cpus=2,
    ) as process:
        facts["stage"] = "stock-proof"
        public = stock.await_proof(process, 150, nonce, ["-p", str(args.port), "-o", "HostKeyAlias=" + stock.ALIAS])
        stock.private_text(directory / f"{stock.PREFIX}-bootstrap-known-hosts", f"{stock.ALIAS} ssh-ed25519 {public}\n")
        root_ssh = [args.ssh, *install.ssh_options(directory, stock.PREFIX, "bootstrap"),
                    "-o", "HostKeyAlias=" + stock.ALIAS, "-p", str(args.port), f"root@{LOOPBACK}"]
        stock.await_fact(process, 130, lambda: stock.stock_kexec.stock_boot(root_ssh, public, directory))
        stock.require_fixture_ipv4(root_ssh, static=True)
        facts["stockPinned"] = True
        yield operator, public, root_ssh
    facts["qmpScratchGone"] = not Path(qmp).exists()
    install.require(facts["qmpScratchGone"] and facts["qemuOff"], "fixture compute or scratch not verified absent")


def exercise(args, directory, module, facts):
    writers = {role: directory / f"{role}-writer" for role in ROLES}
    readers = {role: directory / f"{role}-reader" for role in ROLES}
    writer_ids = tuple(module.WriterIdentity(role, stock.key(writers[role]).encode()) for role in ROLES)
    reader_ids = tuple(module.ReadOnlyIdentity(role, stock.key(readers[role]).encode()) for role in ROLES)
    with storage_host(args, directory, facts) as (operator, public, root_ssh):
        stock.private_text(directory / "role-known-hosts", f"[{LOOPBACK}]:{args.port} ssh-ed25519 {public}\n")
        run = stock.FIXTURE_RUN
        expires = int(time.time()) + 600
        pin = f"{LOOPBACK} ssh-ed25519 {public}\n"
        endpoint = SimpleNamespace(run=run, host=LOOPBACK, expires_at=expires, admin_identity=operator,
                                   known_hosts=pin.encode())
        call = SimpleNamespace(plan=SimpleNamespace(run=run, expires_at=expires), deadline=time.monotonic() + 180,
                               monotonic=time.monotonic, interrupted=lambda: False)
        bound = partial(module._ssh_execute, port=args.port)
        storage = module.SftpHost(endpoint, writer_ids, reader_ids, bound)
        facts["stage"] = "prepare"
        install.remote(root_ssh, 10, 'set -eu; printf "%s\\n" "$1" >/run/terrace-pair-neighbor', PROBE)
        witness = storage.prepare(call)
        facts["prepared"] = True
        try:
            facts["stage"] = "initialize-repositories"
            initialize_repositories(args, directory, run, expires, pin, writers, readers, facts)
            stock.private_text(directory / "shared-probe", "synthetic cross-role containment probe\n")
            for role in ROLES:
                facts["stage"] = f"role-{role}"
                # Both files must exist so each cross-role denial targets a real object.
                sftp(args, directory, writers[role], f"tr-{role}-w-{run[:8]}",
                     f"put shared-probe /repository/{role}/{REPO_FILE}", allowed=True)
            for role in ROLES:
                facts["stage"] = f"role-{role}"
                verify_role(args, directory, role, writers[role], readers[role])
                facts[f"{role}RoleRules"] = True
        except (Exception, KeyboardInterrupt):
            facts["primaryFailureStage"] = facts["stage"]
            import traceback
            facts["failedFixtureLines"] = [f.lineno for f in traceback.extract_tb(sys.exc_info()[2]) if f.filename == __file__]
            raise
        finally:
            facts["stage"] = "purge"
            cleanup = SimpleNamespace(plan=call.plan, deadline=time.monotonic() + 75, monotonic=time.monotonic,
                                      interrupted=lambda: False)
            purged = storage.purge(cleanup, witness, synthetic_only=True)
            install.require(purged.purged, "storage helper did not verify purge")
            facts["stage"]="verify-purge"
            install.remote(root_ssh, 15, """
set -eu
run=$1
test ! -e "/srv/terrace-pair/$run"
test ! -e "/etc/ssh/sshd_config.d/90-terrace-pair-$run.conf"
test "$(cat /run/terrace-pair-neighbor)" = "$2"
for role in app relay; do
  username="tr-$role-w-${run:0:8}"
  ! getent passwd "$username" >/dev/null
  test ! -e "/etc/ssh/authorized_keys/$username"
done
""", run, PROBE)
            for role in ROLES:
                for identity in (writers[role], readers[role]):
                    sftp(args, directory, identity, f"tr-{role}-w-{run[:8]}", "ls /", allowed=False)
            facts["purged"] = True
            facts["adminStillWorks"] = True


def add_guest_arguments(parser):
    parser.add_argument("output", type=Path)
    parser.add_argument("--base", required=True, type=Path)
    parser.add_argument("--port", required=True, type=int)
    for name in ("qemu", "qemu-img", "mkfs-vfat", "mcopy", "ovmf-code", "ovmf-vars", "ssh"):
        parser.add_argument("--" + name, required=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_guest_arguments(parser)
    parser.add_argument("--helper", required=True, type=Path)
    parser.add_argument("--helper-sha256", required=True)
    for name in ("sftp", "restic"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    facts = {"stage": "inputs"}
    try:
        output = install.private_directory(args.output)
        install.require(sys.platform == "linux" and 1024 <= args.port <= 65535 and "," not in str(output),
                        "native storage fixture requires a supervised Linux guest")
        install.require(args.base.is_absolute() and args.base.resolve() == args.base
                        and stock.base_digest(args.base) == stock.BASE_SHA512, "stock Debian image digest rejected")
        stock.require_room((4, "session", 30))
        module = helper_from(args.helper, args.helper_sha256)
        with tempfile.TemporaryDirectory(prefix="guest-", dir=output) as scratch:
            try:
                exercise(args, Path(scratch), module, facts)
            finally:
                facts["baseUnchanged"] = stock.base_digest(args.base) == stock.BASE_SHA512
                install.require(facts["baseUnchanged"], "base image changed")
        facts["stage"] = "complete"
        install.write_private(output / "pair-sftp-vm.json", facts)
        print("Stock Debian Restic initialization, SFTP role authorization and purge verified. The isolated guest is off.")
        return 0
    except (Exception, KeyboardInterrupt):
        import traceback
        for name in ("status","guest_lines","command_status"):
            if hasattr(sys.exc_info()[1], name):
                facts[name] = getattr(sys.exc_info()[1],name)
        facts["failedStepLines"] = [f.lineno for f in traceback.extract_tb(sys.exc_info()[2])]
        if "output" in locals():
            install.write_private(output / "pair-sftp-vm-failure.json", facts)
        print("Stock Debian SFTP proof failed. Private details suppressed.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    os.umask(0o077)
    for name in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(name, stock.stop)
    raise SystemExit(main())
