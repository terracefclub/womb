"""Prewarm and materialize reviewed production pair installs on the Linux controller."""

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import resource
import signal
import stat
import sys
import time

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_production_pair as pair
from rehearsal_pair_forward import GUEST_PORT
from rehearsal_pair_hosts_secrets import PairHostSecrets, prepare as prepare_secrets
from rehearsal_pair_install import InstallTarget, PairInstaller, PHASE_HOSTS, STOP_ALLOWANCE, public_key, read_public

# The standard installer makes these local helpers available.
import lease_host_steps
import lease_install_plan
import rescue_install as rescue


PREWARM = "production-pair-stage-prewarm.json"
MATERIALIZED = "production-pair-stage-materialized.json"
MODES = ("prewarm", "materialize")
SPEC_FIELDS = {"schema", "source", "source_sha256", "revision", "storage_run", "scratch", "secrets_inputs",
               "secrets_inputs_sha256", "credential_file", "run_ca", "run_ca_sha256", "web_archive",
               "cms_archive", "tfc_source", "kexec_archive", "kexec_sha256", "deploy_keys", "app_disk_gb",
               "relay_disk_gb", "nix", "sudo"}
PATH_FIELDS = ("source", "scratch", "secrets_inputs", "credential_file", "run_ca", "web_archive",
               "cms_archive", "tfc_source", "kexec_archive", "nix", "sudo")
STORE = Path("/nix/store")
TOOLS = {"python": "python3", "bash": "bash", "nix": "nix", "nix_store": "nix-store", "ssh": "ssh",
         "ssh_keygen": "ssh-keygen", "sftp": "sftp", "pulumi": "pulumi",
         "pulumi_language_nodejs": "pulumi-language-nodejs", "node": "node", "bun": "bun",
         "restic": "restic", "terrace_secrets": "terrace-secrets", "openssl": "openssl",
         "sops": "sops", "age": "age", "age_keygen": "age-keygen", "ssh_to_age": "ssh-to-age",
         "tailscale": "tailscale", "tailscaled": "tailscaled", "ip": "ip"}
SYSTEM_PATH = Path("/run/current-system/sw/bin")
# The child supervisor combines stdout and stderr. Keep Nix progress and warnings
# out of the JSON channel, without ever exposing private evaluation diagnostics.
QUIET_EXEC = r"""
import os, sys
error = os.open(os.devnull, os.O_WRONLY)
os.dup2(error, 2)
os.close(error)
os.execv(sys.argv[1], sys.argv[1:])
"""


def canonical(value, *, strict=True):
    pair.require(type(value) is str and all(ord(ch) >= 32 for ch in value), "staging path rejected")
    path = Path(value)
    pair.require(path.is_absolute() and path.resolve(strict=strict) == path, "staging path must be canonical")
    return path


def file_sha(path, *, deadline, interrupted):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            if interrupted():
                raise InterruptedError
            pair.require(time.monotonic() < deadline, "file verification exceeded staging deadline")
            digest.update(chunk)
    return digest.hexdigest()


def spec_document(path, expected):
    raw = lease.read_private(path, 65536)
    pair.require(pair.is_digest(expected) and hashlib.sha256(raw).hexdigest() == expected,
                 "stage inputs differ from the reviewed digest")
    spec = lease.parse_json(raw)
    pair.require(type(spec) is dict and set(spec) == SPEC_FIELDS and type(spec["schema"]) is int and spec["schema"] == 1
                 and all(pair.is_digest(spec[key]) for key in ("source_sha256", "secrets_inputs_sha256",
                                                              "run_ca_sha256", "kexec_sha256"))
                 and re.fullmatch(r"[0-9a-f]{40}", spec["revision"])
                 and re.fullmatch(r"[0-9a-f]{32}", spec["storage_run"]), "production stage fields rejected")
    pair.require(type(spec["deploy_keys"]) is list and len(spec["deploy_keys"]) == 2
                 and all(re.fullmatch(r"[A-Za-z0-9._-]+:[A-Za-z0-9+/]{43}=", spec_key)
                         for spec_key in spec["deploy_keys"])
                 and len({item.rsplit(":", 1)[1] for item in spec["deploy_keys"]}) == 2
                 and all(type(spec[f"{role}_disk_gb"]) is int and 10 <= spec[f"{role}_disk_gb"] <= 4000
                         for role in lease.ROLES), "reviewed deploy key or disk scope rejected")
    values = dict(spec)
    for key in PATH_FIELDS:
        if key in ("credential_file", "sudo"):
            # Credential files may be supplied later. The configured sudo wrapper
            # intentionally remains the system privilege entry point, not its referent.
            path = Path(spec[key])
            pair.require(path.is_absolute() and all(ord(ch) >= 32 for ch in str(path))
                         and (key == "sudo" or path.resolve() == path), "private reference path rejected")
        else:
            path = canonical(spec[key])
        values[key] = path
    for tool in ("nix", "sudo"):
        pair.require(values[tool].is_file() and os.access(values[tool], os.X_OK), "approved controller tool unavailable")
    pair.require(values["sudo"] == Path("/run/wrappers/bin/sudo"), "controller sudo wrapper rejected")
    return values


def approved_host_key(path, expected):
    raw = lease.read_private(path, 4096)
    pair.require(pair.is_digest(expected) and hashlib.sha256(raw).hexdigest() == expected
                 and re.fullmatch(rb"ssh-ed25519 [A-Za-z0-9+/]{68}\n", raw), "reviewed SFTP host key rejected")
    return raw.decode("ascii").strip(), public_key(raw)


def nix_literal(value):
    return json.dumps(str(value), ensure_ascii=False).replace("${", "\\${")


def role_expression(source, inputs, role):
    definition = source / "infra" / "nixos" / ("lease-host.nix" if role == "app" else "lease-relay-host.nix")
    return (
        f"let inputs = builtins.fromJSON (builtins.readFile (/. + {nix_literal(inputs)})); "
        f"in (import (/. + {nix_literal(definition)}) (inputs // {{ "
        "runCa = /. + inputs.runCa; "
        + ("webArchive = /. + inputs.webArchive; cmsArchive = /. + inputs.cmsArchive; "
           "tfcSource = inputs.tfcSource; " if role == "app" else "")
        + "})).install"
    )


def tool_expression(source):
    return f"""
let
  platform = builtins.getFlake ("path:" + {nix_literal(source / 'platform')});
  pkgs = import platform.inputs.nixpkgs {{ system = "x86_64-linux"; }};
in pkgs.buildEnv {{
  name = "terrace-pair-controller-tools";
  paths = with pkgs; [
    bash bun coreutils curl findutils gawk gnugrep gnused gnutar gzip iproute2 jq nix nodejs_24 openssh openssl
    python3 restic sops age ssh-to-age tailscale util-linux xz pulumi pulumi.pkgs.pulumi-nodejs
    (callPackage (/. + {nix_literal(source / 'platform/production/package.nix')}) {{}})
  ];
  pathsToLink = [ "/bin" ];
}}
"""


ROOM_LOOKS = 6


class BoundedStage:
    pause = staticmethod(time.sleep)

    def __init__(self, directory, spec, runner, timeout, interrupted):
        self.directory = directory
        self.spec = spec
        self.runner = runner
        self.deadline = time.monotonic() + timeout
        self.interrupted = interrupted
        self.home = directory / "pair-stage-home"
        self.env = {"PATH": "/run/current-system/sw/bin:/run/wrappers/bin", "HOME": str(self.home),
                    "LANG": "C.UTF-8", "TZ": "UTC"}

    def remaining(self, reserve=STOP_ALLOWANCE):
        if self.interrupted():
            raise InterruptedError
        left = self.deadline - time.monotonic() - reserve
        pair.require(left > 0, "controller staging deadline reached")
        return left

    def run(self, argv, timeout, *, label, cwd=None, env=None, **_kwargs):
        outcome = self.runner.run(argv, min(timeout, self.remaining()), label=label,
                                  cwd=cwd or self.directory, env=env or self.env, grace=5,
                                  interrupted=self.interrupted)
        if outcome.reason == "interrupted" or self.interrupted():
            raise InterruptedError
        self.remaining(reserve=0)
        pair.require(outcome.code == 0 and outcome.reason is None and outcome.gone, "controller staging command failed")
        return outcome

    def build(self, expression, out_link):
        pair.require(not os.path.lexists(out_link), "Nix output root already exists")
        # The shared builder's Nix builds hold the memory: ask before every build, for as long as this stage may run.
        # A refusal would use up this staging attempt, so a passing one (75) is asked again for a few minutes.
        for look in range(ROOM_LOOKS):
            for _ in range(60 if look else 0):
                self.remaining()
                self.pause(1)
            room = self.runner.run([str(self.spec["source"] / "platform/heavy-room"), "--once", "8", "daemon",
                                    str(max(1, math.ceil(self.remaining() / 60)))], min(60, self.remaining()),
                                   label="builder room", cwd=self.directory, env=self.env, grace=5,
                                   interrupted=self.interrupted)
            if room.code != 75:
                break
        pair.require(room.code == 0 and room.reason is None,
                     "no room on the builder for this build (platform/heavy-room)")
        args = [sys.executable, "-I", "-B", "-c", QUIET_EXEC, str(self.spec["nix"]), "--extra-experimental-features", "nix-command flakes",
                "--option", "builders", "", "build", "--impure", "--json",
                "--out-link", str(out_link), "--expr", expression]
        result = lease.parse_json(self.run(args, self.remaining(), label="realize reviewed production input").output)
        pair.require(type(result) is list and len(result) == 1 and set(result[0]["outputs"]) == {"out"},
                     "Nix did not realize one exact output")
        output = Path(result[0]["outputs"]["out"])
        pair.require(output.parent == STORE and rescue.STORE.fullmatch(str(output)) and output.exists()
                     and out_link.is_symlink() and out_link.resolve(strict=True) == output,
                     "Nix output differs from its rooted store path")
        return output


def resolved_tools(root):
    pair.require(root.parent == STORE and root.is_dir(), "invalid reviewed tool root")
    result = {}
    for name, binary in TOOLS.items():
        tool = (root / "bin" / binary).resolve(strict=True)
        pair.require(tool.is_relative_to(STORE) and tool.is_file() and os.access(tool, os.X_OK),
                     "reviewed tool is missing from the realized Linux profile")
        # Nixpkgs uses a multicall binary. Executing the canonical tailscaled path
        # in place of its verified tailscale symlink selects the daemon, not the CLI.
        result[name] = str(root / "bin" / binary if name == "tailscale" else tool)
    return result


def role_inputs(runner, role, output_phase, operator, escrow, pin):
    spec = runner.spec
    directory = runner.directory
    run = spec["storage_run"]
    values = {"disk": "/dev/sda", "operatorKeys": [operator], "escrowRecipient": escrow,
              "deployKeys": spec["deploy_keys"], "runCa": str(spec["run_ca"]), "pairStorageRun": run,
              "backupPort": GUEST_PORT, "backupHostKey": pin, "wombRevision": spec["revision"]}
    if role == "app":
        values.update(backupAddress="127.0.0.1", webArchive=str(spec["web_archive"]),
                      cmsArchive=str(spec["cms_archive"]), tfcSource=str(spec["tfc_source"]))
    else:
        values["backupRepository"] = f"sftp:tr-relay-w-{run[:8]}@127.0.0.1:repository/relay"
    path = directory / f"production-pair-stage-{output_phase}-{role}-inputs.json"
    lease.write_private(path, values)
    root = directory / f"pair-stage-{output_phase}-{role}"
    output = runner.build(role_expression(spec["source"], path, role), root)
    verified = lease_install_plan.read_outputs(output, role, STORE)
    pair.require(verified["device"] == values["disk"]
                 and all(Path(verified[field]).exists() for field in lease_install_plan.PLAN_FIELDS),
                 "role installer does not name complete store closures")
    return root


def source_inputs(directory, spec, stage):
    source = spec["source"]
    pair.require(source.is_dir() and not source.is_relative_to(directory) and not directory.is_relative_to(source)
                 and not (source / ".git").exists() and driver.tree_manifest(source) == spec["source_sha256"],
                 "source must be the exact staged Womb archive")
    for name, digest_name in (("run_ca", "run_ca_sha256"), ("kexec_archive", "kexec_sha256")):
        pair.require(spec[name].is_file() and file_sha(spec[name], deadline=stage.deadline, interrupted=stage.interrupted)
                     == spec[digest_name], "reviewed CA or installer archive differs")
    with spec["run_ca"].open("rb") as certificate:
        ca = certificate.read(65537)
    pair.require(0 < len(ca) <= 65536 and ca.count(b"-----BEGIN CERTIFICATE-----") == 1
                 and ca.count(b"-----END CERTIFICATE-----") == 1 and b"PRIVATE KEY" not in ca,
                 "run trust anchor must be a public certificate")
    reviewed_release = lease.parse_json((source / "platform/website-release.json").read_bytes())
    for name in ("web", "cms"):
        path = spec[f"{name}_archive"]
        pair.require(path.is_file() and file_sha(path, deadline=stage.deadline, interrupted=stage.interrupted)
                     == reviewed_release[name], "release archive differs from the current pin")
    pair.require(spec["tfc_source"].is_dir(), "reviewed website identity source unavailable")
    return reviewed_release["revision"]


def reviewed_operator(directory, name, tools, runner, *, generate=False):
    private = directory / name
    public = directory / (name + ".pub")
    if generate and not os.path.lexists(private) and not os.path.lexists(public):
        runner.run([tools["ssh_keygen"], "-q", "-t", "ed25519", "-N", "", "-C", "terrace-pair-installed-operator",
                    "-f", str(private)], 10, label="generate installed operator key")
        # OpenSSH creates the public file mode 0644 on some hosts. Seal the known fresh output.
        fd = os.open(public, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            pair.require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                         and info.st_nlink == 1, "generated installed public key rejected")
            os.fchmod(stream.fileno(), 0o600)
    lease.read_private(private, 4096)
    raw = lease.read_private(public, 4096)
    derived = runner.run([tools["ssh_keygen"], "-y", "-f", str(private)], 10,
                         label="verify staged operator key").output
    fingerprint = public_key(raw)
    pair.require(public_key(derived) == read_public(public) == fingerprint, "controller operator key differs")
    return " ".join(raw.decode("ascii").split()[:2]), fingerprint


def stage(mode, directory, spec_path, approved_spec_sha256, pin_path, approved_pin_sha256,
          runner, *, timeout=1200, interrupted=lambda: False):
    directory = lease.private_directory(Path(directory))
    lease.expected_names(directory.name)
    pair.require(directory.resolve() == directory and mode in MODES and type(timeout) is int and 60 <= timeout <= 3600,
                 "invalid Linux staging mode, duration or run directory")
    spec = spec_document(spec_path, approved_spec_sha256)
    pair.require(spec["storage_run"] != directory.name, "pair and storage runs must be distinct")
    pin, pin_fp = approved_host_key(pin_path, approved_pin_sha256)
    work = BoundedStage(directory, spec, runner, timeout, interrupted)
    release = source_inputs(directory, spec, work)
    receipt = PREWARM if mode == "prewarm" else MATERIALIZED
    pair.require(not any(os.path.lexists(directory / filename) for filename in (
        receipt, receipt + ".started", pair.STARTED, "lease.json", "closed.json",
    )), "refusing to repeat a staging attempt or use an active lease")
    prewarm = None if mode == "prewarm" else pair.private_json(directory, PREWARM)
    if prewarm is not None:
        pair.require(prewarm["run"] == directory.name and prewarm["inputsSha256"] == approved_spec_sha256
                     and prewarm["sourceSha256"] == spec["source_sha256"] and prewarm["websiteRevision"] == release
                     and prewarm["hostKeyFingerprint"] != pin_fp and prewarm["launchable"] is False,
                     "live storage pin or prewarm receipt rejected")
    lease.write_private(directory / (receipt + ".started"), {"run": directory.name,
                        "inputsSha256": approved_spec_sha256, "hostKeySha256": approved_pin_sha256})
    tool_link = directory / "pair-stage-tools"
    if prewarm is None:
        work.home.mkdir(mode=0o700)
        tool_root = work.build(tool_expression(spec["source"]), tool_link)
    else:
        lease.private_directory(work.home)
        tool_root = tool_link.resolve(strict=True)
        pair.require(tool_link.is_symlink() and str(tool_root) == prewarm["toolRoot"], "prewarmed tool root changed")
    tools = resolved_tools(tool_root)
    tool_path = str(tool_root / "bin") + ":" + str(SYSTEM_PATH) + ":/run/wrappers/bin"
    work.env["PATH"] = tool_path
    _stock, stock_fp = reviewed_operator(directory, "operator-ed25519", tools, work)
    operator, operator_fp = reviewed_operator(directory, lease_host_steps.OPERATOR_KEY, tools, work, generate=prewarm is None)
    pair.require(stock_fp != operator_fp, "stock bootstrap and installed operator identities must differ")
    if prewarm is None:
        creator = driver.stage_project(directory, spec["source"], tools["bun"], work)
        lease_install_plan.write_new_bytes(directory / "rehearsal_lease.py", (spec["source"] / "infra/cloud/rehearsal_lease.py").read_bytes())
        sealed = prepare_secrets(directory, spec["scratch"], tools["terrace_secrets"], spec["secrets_inputs"],
                                 spec["secrets_inputs_sha256"], work, interrupted=interrupted, tool_path=tool_path)
    else:
        creator = apply.source_sha(directory / "project/rehearsal-create")
        sealed = prewarm["secretsStageSha256"]
        pair.require(creator == prewarm["creatorSha256"] and operator_fp == prewarm["installedOperatorFingerprint"]
                     and stock_fp == prewarm["stockOperatorFingerprint"] and tools == prewarm["tools"], "reviewed staging prerequisites changed")
    secrets = PairHostSecrets(directory, sealed, transfer=None)
    secret_receipt = pair.private_json(directory, "production-pair-secrets.json")
    host_stages = secrets.stages()
    role_roots = {role: role_inputs(work, role, mode, operator, secret_receipt["escrowRecipient"], pin)
                  for role in lease.ROLES}
    result = {"schema": 1, "run": directory.name, "storageRun": spec["storage_run"], "mode": mode,
              "inputsSha256": approved_spec_sha256, "sourceSha256": spec["source_sha256"],
              "creatorSha256": creator, "websiteRevision": release, "hostKeySha256": approved_pin_sha256,
              "hostKeyFingerprint": pin_fp, "stockOperatorFingerprint": stock_fp, "installedOperatorFingerprint": operator_fp,
              "secretsStageSha256": sealed, "toolRoot": str(tool_root), "tools": tools,
              "launchable": mode == "materialize", "roots": [str(path) for path in (tool_link, *role_roots.values())]}
    if mode == "materialize":
        settings = {"run_directory": str(directory), "source": str(spec["source"]), "python": tools["python"],
                    "credential_file": str(spec["credential_file"]), "manifest_sha256": spec["source_sha256"],
                    "sudo": str(spec["sudo"]), "unit_path": tool_path, "child_path": tool_path,
                    "kexec_archive": str(spec["kexec_archive"]), "kexec_sha256": spec["kexec_sha256"],
                    "ssh": tools["ssh"], "ssh_keygen": tools["ssh_keygen"], "store_dir": str(STORE)}
        targets = {(phase, role): InstallTarget(role_roots[role], host_stages[phase, role].stage,
                                              host_stages[phase, role].public, spec[f"{role}_disk_gb"])
                   for phase, role in PHASE_HOSTS}
        paths = {"run_directory", "source", "credential_file", "kexec_archive", "store_dir"}
        config = driver.Config(**{key: Path(value) if key in paths else value for key, value in settings.items()})
        prepared = PairInstaller(config, targets, runner)
        result.update(config=settings, productionInputsSha256=prepared.production_inputs_sha256(), targets={
            f"{phase}-{role}": {"outputs": str(target.outputs), "host_stage": str(target.host_stage),
                               "host_public": str(target.host_public), "disk_gb": target.disk_gb}
            for (phase, role), target in targets.items()
        })
    pair.require(driver.tree_manifest(spec["source"]) == spec["source_sha256"], "staged source changed during realization")
    work.remaining(reserve=0)
    lease.write_private(directory / receipt, result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=MODES)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--inputs", required=True, type=Path)
    parser.add_argument("--approved-input-sha", required=True)
    parser.add_argument("--host-key", required=True, type=Path)
    parser.add_argument("--approved-host-key-sha", required=True)
    parser.add_argument("--timeout", type=int, default=1200)
    args = parser.parse_args(argv)
    interrupted = False

    def stop(_signal, _frame):
        nonlocal interrupted
        interrupted = True

    previous = {sig: signal.getsignal(sig) for sig in pair.SIGNALS}
    try:
        pair.require(sys.platform == "linux" and os.getuid() != 0, "pair staging requires an unprivileged Linux controller")
        os.umask(0o077)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        for sig in previous:
            signal.signal(sig, stop)
        stage(args.mode, args.directory, args.inputs, args.approved_input_sha, args.host_key,
              args.approved_host_key_sha, driver.Runner(), timeout=args.timeout, interrupted=lambda: interrupted)
    except (Exception, KeyboardInterrupt):
        raise SystemExit("Production pair staging failed. Preserve protected evidence and staged-key paths.") from None
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    receipt = args.directory / (PREWARM if args.mode == "prewarm" else MATERIALIZED)
    print(f"Production pair {args.mode} receipt SHA-256 {hashlib.sha256(lease.read_private(receipt, 65536)).hexdigest()}")


if __name__ == "__main__":
    main()
