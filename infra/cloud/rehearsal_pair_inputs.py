#!/usr/bin/env python3
"""Prepare private synthetic inputs for the independently reviewed pair and storage stages."""

import argparse
from dataclasses import asdict, dataclass, fields
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import sys
import tempfile
import time

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_lease_driver as driver
from rehearsal_pair_hosts_secrets import private_stdin
from rehearsal_pair_install import rescue
from rehearsal_pair_writer import approval_key, tool
import rehearsal_production_pair as pair


RECEIPT = "production-pair-inputs-prepared.json"
MATERIAL = "pair-input-material"
PREPARE_SECONDS = 150
APP_NAMES = ("web.terrace.invalid", "cms.terrace.invalid", "identity.terrace.invalid")
RELAY_NAMES = ("relay.terrace.invalid",)
INPUT_KEYS = {
    "source", "source_sha256", "revision", "scratch", "credential_file", "web_archive", "cms_archive",
    "tfc_source", "kexec_archive", "kexec_sha256", "app_disk_gb", "relay_disk_gb", "nix", "sudo", "storage_run",
}
EXISTING_PATHS = ("source", "scratch", "web_archive", "cms_archive", "tfc_source", "kexec_archive", "nix")


@dataclass(frozen=True)
class RoleInputs:
    writer_identity: Path
    writer_public: Path
    password_file: Path
    certificate: Path
    tls_private_key: Path


@dataclass(frozen=True)
class PreparedInputs:
    pair_directory: Path
    storage_directory: Path
    stage_spec: Path
    stage_spec_sha256: str
    secrets_inputs: Path
    secrets_inputs_sha256: str
    run_ca: Path
    run_ca_sha256: str
    prewarm_host_key: Path
    prewarm_host_key_sha256: str
    storage_nonce_sha256: str
    pair_bootstrap_public: Path
    storage_bootstrap_public: Path
    deploy_private_keys: tuple
    role_inputs: dict


def canonical(value, *, strict=True):
    pair.require(type(value) is str and value and all(ord(char) >= 32 for char in value),
                 "preparation path rejected")
    path = Path(value)
    pair.require(path.is_absolute() and path == path.resolve(strict=strict), "canonical preparation path required")
    return path


def validate_spec(root, specs):
    pair.require(type(specs) is dict and set(specs) == INPUT_KEYS, "unexpected stage input fields")
    pair.require(pair.is_digest(specs["source_sha256"]) and pair.is_digest(specs["kexec_sha256"])
                 and re.fullmatch(r"[0-9a-f]{40}", specs["revision"])
                 and all(type(specs[f"{role}_disk_gb"]) is int and 10 <= specs[f"{role}_disk_gb"] <= 4000
                         for role in lease.ROLES), "stage input pins or disk sizes rejected")
    lease.expected_names(specs["storage_run"])
    values = {name: canonical(specs[name]) for name in EXISTING_PATHS}
    pair.require(values["source"].is_dir() and not (values["source"] / ".git").exists()
                 and values["tfc_source"].is_dir()
                 and all(values[name].is_file() for name in ("web_archive", "cms_archive", "kexec_archive"))
                 and all(not root.is_relative_to(values[name]) and not values[name].is_relative_to(root)
                         for name in ("source", "scratch")),
                 "staged source and scratch must be outside the private run")
    lease.private_directory(values["scratch"])
    canonical(specs["credential_file"], strict=False)
    pair.require(specs["sudo"] == "/run/wrappers/bin/sudo", "fixed Linux sudo wrapper required")
    tool(specs["nix"])
    pair.require(driver.tree_manifest(values["source"]) == specs["source_sha256"], "staged source digest changed")
    return values


def sha_private(path, limit=65536):
    return hashlib.sha256(lease.read_private(path, limit)).hexdigest()


class Preparation:
    def __init__(self, directory, runner, openssl, ssh_keygen, nix, interrupted):
        self.directory = directory
        self.runner = runner
        self.openssl = openssl
        self.ssh_keygen = ssh_keygen
        self.nix = nix
        self.interrupted = interrupted
        self.deadline = time.monotonic() + PREPARE_SECONDS
        self.env = {"PATH": os.pathsep.join(dict.fromkeys(
            str(Path(item).parent) for item in (openssl, ssh_keygen, nix, sys.executable)
        )), "HOME": str(directory), "LANG": "C.UTF-8", "TZ": "UTC"}

    def run(self, *argv):
        if self.interrupted():
            raise InterruptedError
        remaining = self.deadline - time.monotonic() - 25
        pair.require(remaining > 0, "pair inputs preparation deadline reached")
        result = self.runner.run([str(item) for item in argv], min(15, remaining), label="prepare synthetic pair inputs",
                                 cwd=self.directory, env=self.env, grace=5, interrupted=self.interrupted)
        if result.reason == "interrupted" or self.interrupted():
            raise InterruptedError
        pair.require(result.code == 0 and result.reason is None and result.gone,
                     "bounded input generation command failed")
        return result.output

    def ssh_key(self, path, purpose):
        self.run(self.ssh_keygen, "-q", "-t", "ed25519", "-N", "", "-C", "terrace-" + purpose, "-f", path)
        path.chmod(0o600)
        public = path.with_name(path.name + ".pub")
        public.chmod(0o600)
        lease.read_private(path, 16384)
        approval_key(lease.read_private(public, 4096).decode("ascii").strip())
        return public

    def deploy_key(self, run, label):
        name = f"terrace-pair-{run}-{label}"
        prefix = [self.nix, "--extra-experimental-features", "nix-command", "key"]
        value = self.run(*prefix, "generate-secret", "--key-name", name)
        pair.require(re.fullmatch(re.escape(name).encode() + rb":[A-Za-z0-9+/]{86}==\n?", value),
                     "native Nix deploy signing key shape rejected")
        path = self.directory / f"deploy-{label}.key"
        rescue.write_new_text(path, value.decode("ascii").rstrip("\n") + "\n")
        public = self.run(*private_stdin([*prefix, "convert-secret-to-public"], path, sha_private(path)))
        result = public.decode("ascii").strip()
        pair.require(re.fullmatch(re.escape(name) + r":[A-Za-z0-9+/]{43}=", result),
                     "native Nix deploy public key shape rejected")
        return path, result

    def certificates(self, run, scratch):
        ca = self.directory / "run-ca.pem"
        ca_key = scratch / "ca.key"
        self.run(self.openssl, "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-out", ca_key)
        self.run(self.openssl, "req", "-new", "-x509", "-sha256", "-days", "7", "-key", ca_key, "-out", ca,
                 "-subj", "/CN=Terrace disposable " + run,
                 "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
                 "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        ca.chmod(0o600)
        leaves = {}
        for role, names in (("app", APP_NAMES), ("relay", RELAY_NAMES)):
            key = self.directory / f"{role}.tls.key"
            cert = self.directory / f"{role}.cert.pem"
            csr = scratch / f"{role}.csr"
            profile = scratch / f"{role}.ext"
            rescue.write_new_text(profile, "basicConstraints=critical,CA:FALSE\n"
                                  "keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
                                  "subjectAltName=" + ",".join("DNS:" + name for name in names) + "\n")
            self.run(self.openssl, "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-out", key)
            self.run(self.openssl, "req", "-new", "-sha256", "-key", key, "-out", csr, "-subj", "/CN=" + names[0])
            self.run(self.openssl, "x509", "-req", "-sha256", "-in", csr, "-CA", ca, "-CAkey", ca_key,
                     "-set_serial", "0x" + secrets.token_hex(16), "-days", "7", "-extfile", profile, "-out", cert)
            for path in (key, cert):
                path.chmod(0o600)
                lease.read_private(path, 65536)
            self.run(self.openssl, "verify", "-CAfile", ca, "-purpose", "sslserver", cert)
            description = self.run(self.openssl, "x509", "-noout", "-text", "-in", cert).decode("ascii")
            san = re.findall(r"X509v3 Subject Alternative Name:[^\n]*\n[ \t]+([^\n]+)", description)
            pair.require(len(san) == 1 and san[0].strip().split(", ") == [f"DNS:{name}" for name in names],
                         "issued certificate SANs differ from the disposable role scope")
            leaves[role] = cert, key
        return ca, leaves


def prepare_inputs(root, pair_run, specs, runner, *, openssl=None, ssh_keygen=None, interrupted=lambda: False):
    root = lease.private_directory(Path(root))
    pair.require(root == root.resolve(), "private pair input root must be canonical")
    lease.expected_names(pair_run)
    paths = validate_spec(root, specs)
    storage_run = specs["storage_run"]
    pair.require(pair_run != storage_run, "pair and storage must have separate run IDs")
    pair_directory = root / pair_run
    storage_directory = root / storage_run
    material = root / MATERIAL
    pair.require(not any(os.path.lexists(entry) for entry in (pair_directory, storage_directory,
                                                              material, root / RECEIPT)),
                 "pair input preparation requires fresh run directories")
    password_files = {role: root / f"{role}.password" for role in lease.ROLES}
    passwords = [lease.read_private(path, 65) for path in password_files.values()]
    pair.require(all(re.fullmatch(rb"[0-9a-f]{64}\n", password) for password in passwords)
                 and len(set(passwords)) == len(lease.ROLES), "role Restic passwords are malformed or reused")
    del passwords
    openssl = tool(str(openssl or shutil.which("openssl")))
    ssh_keygen = tool(str(ssh_keygen or shutil.which("ssh-keygen")))
    if interrupted():
        raise InterruptedError
    for path in (pair_directory, storage_directory, material):
        path.mkdir(mode=0o700)
    prep = Preparation(material, runner, openssl, ssh_keygen, str(paths["nix"]), interrupted)
    bootstrap = prep.ssh_key(pair_directory / "operator-ed25519", "pair-stock")
    prep.ssh_key(pair_directory / "host-operator-ed25519", "pair-installed")
    storage_bootstrap = prep.ssh_key(storage_directory / "operator-ed25519", "storage-stock")
    nonce_sha = rescue.write_proof_nonce(storage_directory / "original-relay-bootstrap-nonce")
    cleanup = paths["source"] / "infra/cloud/rehearsal_lease.py"
    pair.require(cleanup.is_file() and cleanup == cleanup.resolve() and 0 < cleanup.stat().st_size <= 65536,
                 "staged expiry cleanup script required")
    rescue.write_new_text(storage_directory / cleanup.name, cleanup.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix=".prepare-", dir=material) as scratch:
        scratch = Path(scratch)
        ca, leaves = prep.certificates(pair_run, scratch)
        fixture = prep.ssh_key(scratch / "fixture-storage-ed25519", "prewarm-fixture")
        fixture_public = approval_key(lease.read_private(fixture, 4096).decode("ascii").strip())
        prewarm = material / "prewarm-storage-host.pub"
        rescue.write_new_text(prewarm, fixture_public + "\n")
    role_inputs = {}
    for role, (cert, key) in leaves.items():
        writer = material / f"{role}-writer-ed25519"
        public = prep.ssh_key(writer, role + "-storage-writer")
        role_inputs[role] = RoleInputs(writer, public, password_files[role], cert, key)
    deployment = [prep.deploy_key(pair_run, label) for label in ("primary", "spare")]
    pair.require(len({public for _, public in deployment}) == 2, "native Nix signing keys coincide")

    secret_spec = material / "secrets-inputs.json"
    lease.write_private(secret_spec, {"schema": 1, "roles": {
        role: {"tls/certificate": str(row.certificate), "tls/key": str(row.tls_private_key),
               "backup/primary/repository-password": str(row.password_file),
               "backup/primary/sftp-key": str(row.writer_identity)} for role, row in role_inputs.items()
    }})
    if interrupted():
        raise InterruptedError
    stage = material / "stage-spec.json"
    secrets_sha = sha_private(secret_spec)
    ca_sha = sha_private(ca)
    lease.write_private(stage, {**specs, "schema": 1, "secrets_inputs": str(secret_spec),
                                "secrets_inputs_sha256": secrets_sha, "run_ca": str(ca), "run_ca_sha256": ca_sha,
                                "deploy_keys": [public for _, public in deployment]})
    prepared = PreparedInputs(pair_directory, storage_directory, stage, sha_private(stage), secret_spec, secrets_sha,
                              ca, ca_sha, prewarm, sha_private(prewarm), nonce_sha, bootstrap, storage_bootstrap,
                              tuple(path for path, _ in deployment), role_inputs)
    document = json.loads(json.dumps(asdict(prepared), default=str))
    lease.write_private(root / RECEIPT, document)
    return prepared


def load_prepared_inputs(root, approved_sha256):
    """Load the exact protected preparation receipt after the independent digest handoff."""
    root = lease.private_directory(Path(root))
    pair.require(root == root.resolve(), "private prepared input root must be canonical")
    raw = lease.read_private(root / RECEIPT, 65536)
    pair.require(pair.is_digest(approved_sha256) and hashlib.sha256(raw).hexdigest() == approved_sha256,
                 "prepared input receipt differs from its reviewed digest")
    values = lease.parse_json(raw)
    pair.require(type(values) is dict and set(values) == {entry.name for entry in fields(PreparedInputs)},
                 "prepared input receipt fields rejected")

    def within_root(value):
        path = canonical(value)
        pair.require(path != root and path.is_relative_to(root), "prepared input escaped its owner workspace")
        return path

    for name in ("pair_directory", "storage_directory", "stage_spec", "secrets_inputs", "run_ca", "prewarm_host_key",
                 "pair_bootstrap_public", "storage_bootstrap_public"):
        values[name] = within_root(values[name])
    values["deploy_private_keys"] = tuple(within_root(path) for path in values["deploy_private_keys"])
    rows = values["role_inputs"]
    pair.require(type(rows) is dict and set(rows) == set(lease.ROLES), "prepared input role scope rejected")
    values["role_inputs"] = {
        role: RoleInputs(**{name: within_root(path) for name, path in row.items()})
        for role, row in rows.items()
    }
    prepared = PreparedInputs(**values)
    for name in ("stage_spec", "secrets_inputs", "run_ca", "prewarm_host_key"):
        pair.require(sha_private(getattr(prepared, name)) == getattr(prepared, name + "_sha256"),
                     "protected prepared artifact changed")
    return prepared


class CreatorRunner:
    def __init__(self, runner, interrupted):
        self.runner = runner
        self.interrupted = interrupted

    def run(self, argv, timeout, **kwargs):
        if self.interrupted():
            raise InterruptedError
        outcome = self.runner.run(argv, timeout, interrupted=self.interrupted, **kwargs)
        if outcome.reason == "interrupted" or self.interrupted():
            raise InterruptedError
        pair.require(outcome.gone and outcome.reason is None, "storage creator child did not settle")
        return outcome


def stage_storage_project(prepared, bun, runner, *, interrupted=lambda: False):
    """Stage the storage creator with the tool from the reviewed prewarm profile."""
    pair.require(type(prepared) is PreparedInputs and sha_private(prepared.stage_spec) == prepared.stage_spec_sha256,
                 "storage creator staging setup drift")
    stage = pair.private_json(prepared.stage_spec.parent, prepared.stage_spec.name)
    directory = prepared.storage_directory
    source = Path(stage["source"])
    pair.require(directory.name == stage["storage_run"] and lease.private_directory(directory) == directory.resolve()
                 and not os.path.lexists(directory / "lease.json")
                 and driver.tree_manifest(source) == stage["source_sha256"], "storage creator stage scope rejected")
    expected = apply.fingerprint_source(lambda path: (source / "infra/cloud" / path).read_bytes())
    actual = driver.stage_project(directory, source, tool(str(bun)), CreatorRunner(runner, interrupted))
    pair.require(actual == expected, "storage creator differs from the reviewed source")
    return actual


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error=False)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--pair-run")
    parser.add_argument("--specs", type=Path)
    parser.add_argument("--specs-sha256")
    parser.add_argument("--stage-storage", action="store_true")
    parser.add_argument("--bun")
    parser.add_argument("--prepared-sha256")
    parser.add_argument("--openssl")
    parser.add_argument("--ssh-keygen")
    os.umask(0o077)
    stopped = False

    def stop(_signal, _frame):
        nonlocal stopped
        stopped = True

    try:
        args, extra = parser.parse_known_args(argv)
        pair.require(not extra and sys.platform == "linux" and os.getuid() != 0, "builder input preparation rejected")
        for sig in pair.SIGNALS:
            signal.signal(sig, stop)
        if args.stage_storage:
            pair.require(args.bun and args.prepared_sha256
                         and not any((args.pair_run, args.specs, args.specs_sha256, args.openssl, args.ssh_keygen)),
                         "storage creator staging arguments rejected")
            prepared = load_prepared_inputs(args.root, args.prepared_sha256)
            stage_storage_project(prepared, args.bun, driver.Runner(), interrupted=lambda: stopped)
            return 0
        pair.require(args.pair_run and args.specs and args.specs_sha256 and not any((args.bun, args.prepared_sha256)),
                     "input preparation arguments rejected")
        raw = lease.read_private(canonical(str(args.specs)), 65536)
        pair.require(pair.is_digest(args.specs_sha256) and hashlib.sha256(raw).hexdigest() == args.specs_sha256,
                     "externally supplied stage references differ from approval")
        prepare_inputs(args.root, args.pair_run, lease.parse_json(raw), driver.Runner(), openssl=args.openssl,
                       ssh_keygen=args.ssh_keygen, interrupted=lambda: stopped)
    except (Exception, KeyboardInterrupt):
        print("Pair input preparation failed. Inspect only the protected run paths.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
