"""VM rehearsal of the production lease host: install it the lease's way, then run the host steps driver against it.

One UEFI/KVM guest shaped like the leased CPX42 (OVMF, one 320 GiB sparse virtio-SCSI disk beside a CD-ROM, a virtio
NIC on QEMU's user network, which hands out the address by DHCP) boots the pinned Debian 13 stock image, as the
provider's server does. The fixture then takes the lease's own path, with the same committed tools:

1. `lease_host_steps.py prepare` makes the run material (step 0.6) in the run directory, and the lease host builder
   (`lease-host.nix`) builds V0's install outputs and the seven variant systems from it (step 0.7);
2. the stock guest proves its host key through the keyed banner, `stock_kexec.dispatch` kexecs the RAM installer,
   `stock_kexec.verify_ram` and `inspect_ram_target` record the disk receipt (step 1.5);
3. `lease_install_plan.py` writes the plan and the installed host key from the secrets store's staged key, and
   `rescue_install.install` installs V0 onto the disk with the approved digest (step 1.6);
4. a QMP reset stands in for the provider's reboot into the disk (step 1.7): the firmware boots systemd-boot through
   the removable `\\EFI\\BOOT\\BOOTX64.EFI`, and the installed system takes its address by DHCP;
5. `lease_host_steps.py pin` and `run` carry out steps 2.1 to 6 over pinned SSH on the forwarded loopback port,
   including the real reboots through the boot loader (4.1, 5.3, 5.5).

Only the provider binding, the bootstrap review and the store copy's address are substituted (as in
test_stock_kexec_native.py). The guest is stopped when the fixture ends, also after a failure, and verified gone.
With --device (infra/nixos/lease-device.nix) it rehearses a demonstration of the full profile instead
(docs/production-demo.md, "On a rented server"): the applications' steps, and their update as the only one.

The host steps run with the command and the whole environment the lease driver gives them.
docs/cloud-rehearsal.md, "VM rehearsal of the host steps", says how to rerun it and what it cannot show.
"""

import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

import lease_host_steps as steps

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cloud"))
import rehearsal_lease_driver as lease_driver
import lease_install_plan as plan
import loopback_distance
import rescue_install as install
import stock_kexec
import test_stock_kexec_native as native
import user_memory

PHASE, ROLE = "original", "app"
PREFIX = f"{PHASE}-{ROLE}"
CONTEXT = (native.FIXTURE_RUN, PHASE, ROLE)
ALIAS = "terrace-lease-host-fixture"
ADOPTED = "/var/lib/terrace-production/adopted"
HERE = Path(__file__).resolve().parent


class Stage:
    def __init__(self, facts):
        self.facts = facts

    def __call__(self, name):
        # A wait that retries can swallow the stop signal (out_of_memory): the next stage does not begin.
        install.require(not self.facts.get("memory"), self.facts.get("memory"))
        self.facts["stage"] = name
        self.facts.setdefault("stageStarts", {})[name] = int(time.time())


def logged(argv, log, seconds, cwd=None, env=None):
    """A long local command whose output goes to an evidence log file (no secrets pass through these)."""
    with open(log, "ab") as stream:
        stream.write(f"$ {' '.join(argv)}\n".encode())
        stream.flush()
        result = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=stream, timeout=seconds, check=False)
        stream.write(f"# exit {result.returncode}\n".encode())
    install.require(result.returncode == 0, f"{Path(argv[0]).name} failed; see {Path(log).name}")
    return result.stdout.decode()


def prepare_and_build(args, run, evidence, facts):
    revision = subprocess.run(["git", "-C", str(args.checkout), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
    facts["wombRevision"] = revision
    logged([sys.executable, "-B", str(HERE / "lease_host_steps.py"), "prepare", str(run),
            "--terrace-secrets", args.terrace_secrets, "--openssl", args.openssl, "--ssh-keygen", args.ssh_keygen,
            "--web-archive", args.web_archive, "--cms-archive", args.cms_archive,
            *(["--device", args.device] if args.device else
              ["--previous-web-archive", args.previous_web_archive, "--previous-cms-archive", args.previous_cms_archive]),
            "--tfc-source", args.tfc_source, "--womb-revision", revision], evidence / "prepare.log", 600)
    outputs = {}
    for name in ("install", "variants"):
        start = time.monotonic()
        expression = f"(import {args.checkout}/infra/nixos/lease-host.nix (import {run / steps.INPUTS_NIX})).{name}"
        out = logged(["nix", "build", "--impure", "--option", "builders", "", "--print-out-paths",
                      "--out-link", str(run / f"gcroot-{name}"), "--expr", expression],
                     evidence / f"build-{name}.log", 4 * 3600, cwd=args.checkout)
        outputs[name] = out.strip()
        facts[f"build{name.title()}Seconds"] = round(time.monotonic() - start)
    install_outputs = json.loads(Path(outputs["install"]).read_text())
    variants = json.loads(Path(outputs["variants"]).read_text())
    install.require(install_outputs["system"] == variants["v0"], "V0 of the variants is the installed system")
    sizes = logged(["nix", "path-info", "-S", install_outputs["system"], install_outputs["disko"],
                    install_outputs["installer"], *variants.values()], evidence / "sizes.log", 300)
    (evidence / "outputs.json").write_text(json.dumps({"install": install_outputs, "variants": variants,
                                                       "sizes": sizes.splitlines()}, indent=1) + "\n")
    return run / "gcroot-install", run / "gcroot-variants", install_outputs


def operator_ssh(args, run):
    return ["ssh", "-F", "/dev/null", "-i", str(run / steps.OPERATOR_KEY), "-o", "IdentitiesOnly=yes",
            "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={run / steps.KNOWN_HOSTS}",
            "-o", "GlobalKnownHostsFile=/dev/null", "-o", "HostKeyAlgorithms=ssh-ed25519", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3", "-p", str(args.port), "operator@127.0.0.1"]


def boot_installed(args, run, process, qmp, facts):
    """The provider's reboot into the disk: a reset; then the installed system must answer the pinned operator key."""
    with native.qmp_commands(qmp) as ask:
        install.require(ask("system_reset") == {}, "guest reset failed")
    start = time.monotonic()
    install.require(subprocess.run([sys.executable, "-B", str(HERE / "lease_host_steps.py"), "pin", str(run),
                                    "--address", "127.0.0.1", "--port", str(args.port)],
                                   stdout=subprocess.DEVNULL, check=False).returncode == 0, "pin refused")
    ssh = operator_ssh(args, run)
    native.await_fact(process, 600, lambda: install.remote(ssh, 20, "true"))
    facts["installedBootSeconds"] = round(time.monotonic() - start)
    # Read-only: the firmware used the removable loader path (no variable names this disk).
    raw = install.remote(ssh, 10, 'if test -e "$1"; then base64 -w0 "$1"; fi', native.LOADER_IMAGE, capture=True)
    loader = base64.b64decode(raw)[4:].decode("utf-16-le").rstrip("\0") if raw else None
    facts["installedLoaderImage"] = loader
    install.require(loader is not None and loader.lower() == "\\efi\\boot\\bootx64.efi",
                    "installed system did not boot from the fallback loader")
    # The layout has no fixed size but the boot partition's: the root file system must fill any disk.
    disk, root = map(int, install.remote(ssh, 10, f"lsblk -bdno SIZE {native.FIXTURE_DISK}; df -B1 --output=size / | tail -n 1",
                                         capture=True).split())
    facts["installedRootBytes"] = root
    install.require(disk >= args.disk_gb * 10 ** 9 and root >= disk * 0.95, "the root file system does not fill the disk")


@contextmanager
def caches_returned(ssh, declared_mib):
    """Drop the guest's clean file caches above 2 GiB while the host steps run; its balloon then hands the memory back.

    The builder is shared and limits what one user's processes may hold together, so the guest is also smaller than the
    rented server. `terrace-production adopt` rightly refuses that: until it is done, /proc/meminfo names `declared_mib`
    (this guest only; `platform/production-demo` proves the real size and its refusal is tested in platform/production).
    By default only free blocks of 2 MiB go back, and dropped caches leave smaller ones: blocks of 32 KiB (order 3) do.
    """
    small = (f"if ! test -e {ADOPTED}; then test -e /run/lease-meminfo || "
             f"{{ sed 's/^MemTotal:.*/MemTotal: {declared_mib * 1024} kB/' /proc/meminfo >/run/lease-meminfo; "
             "mount --bind /run/lease-meminfo /proc/meminfo; }; "
             f"until test -e {ADOPTED}; do sleep 1; done; umount -l /proc/meminfo; fi; ")
    loop = (small + "echo 3 >/sys/module/page_reporting/parameters/page_reporting_order; while sleep 5; do files=0; "
            "while read -r name size _; do case $name in Cached:) ((files += size));; Shmem:) ((files -= size));; esac; "
            "done </proc/meminfo; ((files <= 2097152)) || echo 1 >/proc/sys/vm/drop_caches; done")
    command = [*ssh, "sudo -n bash -c " + shlex.quote(loop)]
    done = threading.Event()
    sessions = []

    def keep():
        while not done.is_set():  # the host restarts once
            sessions.append(subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL))
            sessions[-1].wait()
            done.wait(15)
    keeper = threading.Thread(target=keep, daemon=True)
    keeper.start()
    try:
        yield
    finally:
        done.set()
        for session in sessions:
            if session.poll() is None:
                session.terminate()
        keeper.join(timeout=30)


def run_driver(args, run, variants, evidence, facts):
    cfg = lease_driver.Config(run_directory=run, source=args.checkout, variants=variants, rclone=args.rclone,
                              restic=args.restic, sops=args.sops, terrace_secrets=args.terrace_secrets,
                              nix=args.nix, child_path=args.child_path, applications=bool(args.device))
    step = lease_driver.run_steps(cfg)[-1]
    install.require(step.host, "the lease driver's last step is the host steps")
    argv = [part.format(address="127.0.0.1") for part in step.command]
    argv[argv.index("--evidence") + 1] = str(evidence / "driver")
    argv += ["--port", str(args.port)]
    if args.device:
        argv += ["--load-minutes", str(args.load_minutes)]
    if args.steps:
        argv += ["--steps", args.steps]
    facts["driverEnvironment"] = sorted(cfg.child_env())
    start = time.monotonic()
    with open(evidence / "driver.out", "wb") as out:
        driver = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                  env=cfg.child_env(), cwd=run)
        try:
            code = driver.wait()
        except BaseException:
            # Interrupted: the driver runs its own clean-up on SIGTERM.
            driver.send_signal(signal.SIGTERM)
            driver.wait(timeout=600)
            raise
    facts["driverExit"] = code
    facts["driverSeconds"] = round(time.monotonic() - start)
    return code


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def require_memory(run):
    """Before a long stage: stop with the reason when others leave this user too little memory (user_memory)."""
    short = user_memory.Watch(os.getpid(), {str(run), str(run.resolve())}).look(before=True)
    install.require(short is None, short)


def out_of_memory(facts):
    """Stop the installation as a signal does, so its own clean-up runs; `main` reports the reason."""
    def stop_run(message):
        facts["memory"] = message
        print(message, file=sys.stderr, flush=True)
        os.kill(os.getpid(), signal.SIGTERM)
    return stop_run


def exercise(args, run, evidence, facts):
    stage = Stage(facts)
    stage("prepare-build")
    install_out, variants_out, outputs = prepare_and_build(args, run, evidence, facts)
    stage("guest")
    nonce = secrets.token_hex(32)
    native.private_text(run / f"{PREFIX}-bootstrap-nonce", nonce + "\n")
    bootstrap_public = native.key(run / steps.BOOTSTRAP_KEY)
    # Checked before the builds too (lease-host-vm-run.sh); they take minutes.
    # A few looks: the builds that just ended still count in the one-minute memory pressure.
    room = [str(args.checkout / "platform/heavy-room"), "--once", "10", "session",
            str(85 + args.load_minutes) if args.device else "135"]
    for look in range(6):
        time.sleep(60 if look else 0)
        code = subprocess.run(room, stdin=subprocess.DEVNULL, check=False).returncode
        if code != 75:
            break
    install.require(code == 0, "the builder has no room")
    require_memory(run)
    seed = run / "seed.img"
    native.render_seed(args, run, seed, nonce, bootstrap_public, prefix=PREFIX, context=CONTEXT)
    overlay = run / "guest.qcow2"
    template = Path(args.ovmf_vars).read_bytes()
    install.require(0 < len(template) <= 8 * 1024 * 1024, "unexpected OVMF variable store")
    with os.fdopen(os.open(run / "efi-vars.fd", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(template)
    install.checked_process([args.qemu_img, "create", "-f", "qcow2", "-F", "qcow2", "-b", str(args.base.resolve()),
                             str(overlay), f"{args.disk_gb}G"], 10)
    options = [*install.ssh_options(run, PREFIX, "bootstrap"), "-o", "HostKeyAlias=" + ALIAS, "-p", str(args.port)]
    ssh = ["ssh", *options, "root@127.0.0.1"]
    now = int(time.time())
    stock_binding = {"run": native.FIXTURE_RUN, "phase": PHASE, "role": ROLE, "serverId": 1, "ipv4": "127.0.0.1",
                     "expires": now + 86400, "observedAt": now}
    binding = dict(stock_binding, ipv4=native.FIXTURE_IP)
    serial = bytearray()
    public = None
    monitor = tempfile.mkdtemp(prefix="terrace-lease-qmp-", dir="/tmp")
    qmp = Path(monitor) / "qmp.sock"
    try:
        near = argparse.Namespace(**vars(args) | {"port": free_port()})
        with loopback_distance.forward(args.port, near.port) as distance, \
                native.guest(near, overlay, seed, serial, facts, qmp, run / "efi-vars.fd",
                          memory_mib=args.memory_mib, cpus=args.cpus,
                          extra=["-device", "virtio-balloon-pci,free-page-reporting=on"]) as process, \
                patch.object(install, "bootstrap_authority", side_effect=lambda *_a: (stock_binding, public, options, ssh)), \
                patch.object(install, "remaining", side_effect=lambda _d, _b, limit: limit):
            # The host steps watch for themselves; the installation before them is watched from here.
            with user_memory.guard(user_memory.Watch(os.getpid(), {str(run), str(run.resolve())}), out_of_memory(facts)):
                stage("proof")
                public = native.await_proof(process, 300, nonce, ["-p", str(args.port), "-o", "HostKeyAlias=" + ALIAS],
                                            context=CONTEXT)
                native.private_text(run / f"{PREFIX}-bootstrap-known-hosts", f"{ALIAS} ssh-ed25519 {public}\n")
                stage("stock")
                native.await_fact(process, 300, lambda: stock_kexec.stock_boot(ssh, public, run))
                stage("dispatch")
                try:
                    stock_kexec.dispatch(run, PHASE, ROLE, args.archive, args.archive_sha256)
                except install.Rejected:
                    # The live SSH session can end during the kernel switch.
                    if not (run / f"{PREFIX}-kexec-dispatched.json").is_file():
                        raise
                stage("ram")
                stock_kexec.verify_ram(run, PHASE, ROLE)
                ready, _ = install.read_json(run / f"{PREFIX}-ram-ready.json")
                facts["ramWaitSeconds"] = ready["waitSeconds"]
                bound = (binding, public, options, ssh)
                with patch.object(install, "authority", return_value=bound), \
                        patch.object(install, "reviewed_probe_mode", return_value=False), \
                        patch.object(install, "reviewed_bootstrap", return_value=(native.FIXTURE_RUN, "0" * 64)):
                    stage("disk-receipt")
                    _, _, disk, _ = stock_kexec.inspect_ram_target(run, PHASE, ROLE, args.disk_gb)
                    install.require(disk["device"] == native.FIXTURE_DISK, "the receipt names another disk")
                    stage("plan")
                    approved = plan.record_plan(run, PHASE, ROLE, install_out, run / steps.STAGE,
                                                run / steps.STORE / "hosts" / ROLE / "ssh_host_ed25519_key.pub")
                    facts["planSha256"] = approved
                    stage("install")
                    require_memory(run)
                    copy = install.copy_store

                    def loopback_copy(copy_binding, copy_options, seconds, paths, *, target=False):
                        return copy({**copy_binding, "ipv4": "127.0.0.1"}, copy_options, seconds, paths, target=target)

                    start = time.monotonic()
                    with patch.object(install, "copy_store", side_effect=loopback_copy):
                        try:
                            install.install(run, PHASE, ROLE, approved, None, large=bool(args.device))
                        except install.InstallFailed as failure:
                            facts["installFailure"] = {"label": failure.label, "line": failure.line, "status": failure.status}
                            raise
                    facts["installSeconds"] = round(time.monotonic() - start)
                installed, _ = install.read_json(run / f"{PREFIX}-installed.json")
                install.require(installed["system"] == outputs["system"], "installed receipt names another system")
                # The installed key copy is not needed any more: the host has it, the store keeps the public half.
                steps.remove_file(run / f"{PREFIX}-installed-ed25519")
                stage("installed-boot")
                boot_installed(args, run, process, qmp, facts)
            # From here on the guest is as far away as a rented server; its installation was not, to save time.
            distance.round_trip = args.round_trip_ms / 1000
            stage("host-steps")
            facts["declaredMiBShownUntilAdoption"] = steps.DECLARED_MIB if args.device else 15360
            with caches_returned(operator_ssh(args, run), facts["declaredMiBShownUntilAdoption"]):
                code = run_driver(args, run, variants_out, evidence, facts)
            install.require(code == 0, f"host steps driver exit {code}")
            stage("complete")
    finally:
        forbidden = {b"PRIVATE KEY-----"}
        for name in (steps.BOOTSTRAP_KEY, steps.OPERATOR_KEY, steps.DEPLOY_KEY, steps.SPARE_KEY, steps.ESCROW):
            path = run / name
            if path.exists():
                lines = path.read_bytes().splitlines()
                forbidden.update(line.strip() for line in (lines[1:-1] if len(lines) > 2 else lines) if len(line) > 16)
        facts["serialPrivateKeyFound"] = any(marker in serial for marker in forbidden)
        facts["serialBytesCaptured"] = len(serial)
        lower = serial.lower()
        facts["serialMarkers"] = {name: any(m.lower() in lower for m in markers)
                                  for name, markers in native.SERIAL_MARKERS.items()}
        os.rmdir(monitor) if os.path.isdir(monitor) and not os.listdir(monitor) else None
        facts["qmpScratchGone"] = not os.path.exists(monitor)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("output", type=Path, help="a new 0700 directory on scratch storage for the run's disks and keys")
    parser.add_argument("--evidence", type=Path, required=True, help="a new directory for the evidence")
    parser.add_argument("--checkout", type=Path, required=True, help="a clean checkout of this revision")
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--memory-mib", type=int, default=8192, help="less than the rented server has (caches_returned)")
    parser.add_argument("--cpus", type=int, default=8, help="the CPX42's 8 vCPUs")
    parser.add_argument("--disk-gb", type=int, default=native.FIXTURE_DISK_GB, help="the rented server type's disk (sparse here)")
    parser.add_argument("--round-trip-ms", type=int, default=0,
                        help="hold back what the host steps and the guest say to each other, as the way to a rented server does")
    parser.add_argument("--steps", help="development: pass a step selection to the driver")
    for tool in ("qemu", "qemu-img", "mkfs-vfat", "mcopy", "ovmf-code", "ovmf-vars", "openssl", "ssh-keygen",
                 "terrace-secrets", "rclone", "restic", "sops", "web-archive", "cms-archive", "tfc-source"):
        parser.add_argument("--" + tool, required=True)
    parser.add_argument("--previous-web-archive", help="required without --device")
    parser.add_argument("--previous-cms-archive", help="required without --device")
    parser.add_argument("--device", help="rehearse a demonstration of the full profile with this device")
    parser.add_argument("--load-minutes", type=int, default=30)
    parser.add_argument("--nix", default="/run/current-system/sw/bin/nix")
    parser.add_argument("--child-path", default="/run/wrappers/bin:/run/current-system/sw/bin",
                        help="the whole PATH of the host steps, as the lease driver's option of this name")
    args = parser.parse_args()
    facts = {"stage": "inputs", "memoryMiB": args.memory_mib, "cpus": args.cpus, "diskGb": args.disk_gb,
             "roundTripMs": args.round_trip_ms}
    code = 1
    try:
        args.evidence.mkdir(mode=0o700)
        output = install.private_directory(args.output)
        install.require(1024 <= args.port <= 65535, "unsafe fixture transport")
        install.require(native.base_digest(args.base) == native.BASE_SHA512, "Debian base digest differs")
        run = output / "run"
        run.mkdir(mode=0o700)
        try:
            exercise(args, run, args.evidence, facts)
            code = 0
        finally:
            facts["baseUnchanged"] = native.base_digest(args.base) == native.BASE_SHA512
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, InterruptedError) as error:
        facts["error"] = facts.get("memory") or (str(error) if isinstance(error, install.Rejected) else type(error).__name__)
    finally:
        facts["guestOff"] = facts.get("qemuOff")
        with open(args.evidence / "fixture.json", "w") as stream:
            json.dump(facts, stream, indent=1, sort_keys=True)
    print("Lease host VM rehearsal " + ("passed" if code == 0 else f"failed at stage {facts['stage']}")
          + "; the guest is off." * bool(facts.get("qemuOff")))
    return code


def stop(_signum, _frame):
    raise InterruptedError("lease host VM rehearsal interrupted")


if __name__ == "__main__":
    os.umask(0o077)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    sys.exit(main())
