#!/usr/bin/env python3
"""Run the migration rehearsal with its backups on one disposable Hetzner storage host.

Without --owner-approved-lease this only prepares the builder: it reads no
credential and contacts no provider. With it, one CPX22 server, one IPv4 address,
one firewall and one SSH key exist in Helsinki until the run closes its lease.
"""

import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time

import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_pair_channel as channel
import rehearsal_pair_review as review
import rehearsal_pair_storage_lease as storage
from rehearsal_pair_launch import (PAIR_LIFETIME, PAIR_LOCATION, PROVIDER_VERSION, STORAGE_LIFETIME, STORAGE_LOCATION,
                                   STORAGE_TYPE)
from rehearsal_pair_observer import ReadOnly, storage_document
from rehearsal_pair_remote import converse
from rehearsal_pair_writer import approval_key
import rehearsal_production_pair as pair

EVENTS = channel.EVENTS[:2]  # The two storage reviews. No application pair follows.
PYTHON = "nix --extra-experimental-features 'nix-command flakes' shell --builders '' --inputs-from path:{}/platform nixpkgs#python3 --command python3 -B"
REMOTE = re.compile(r"/[A-Za-z0-9/_.-]+")


def ssh(args, command, *, data=None, seconds=60, capture=True):
    result = subprocess.run([*ssh_argv(args), command], input=data, stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.DEVNULL if capture else None, timeout=seconds, check=False)
    pair.require(result.returncode == 0, "builder command failed")
    return result.stdout


def ssh_argv(args):
    return ["ssh", "-T", "-F", "/dev/null", "-oBatchMode=yes", "-oIdentitiesOnly=yes", "-oStrictHostKeyChecking=yes",
            "-oUpdateHostKeys=no", "-oClearAllForwardings=yes", "-oServerAliveInterval=15", "-oServerAliveCountMax=3",
            "-oConnectTimeout=10", "-oUserKnownHostsFile=" + str(args.known_hosts), "-i", str(args.identity), "--", args.builder]


def stage(args, workspace, run):
    """Send the reviewed commit, then create keys, tools and builds on the builder."""
    archive = workspace / "source.tar"
    with archive.open("xb") as output:
        subprocess.run(["git", "archive", "--format=tar", args.revision], stdout=output, check=True, timeout=60,
                       cwd=Path(__file__).resolve().parents[2])
    with tempfile.TemporaryDirectory(dir=workspace) as copy:
        subprocess.run(["tar", "-x", "-f", str(archive), "-C", copy], check=True, timeout=60)
        source_sha = driver.tree_manifest(copy)
    root = f"{args.root}/{run}"
    source = root + "/source"
    ssh(args, "set -eu; umask 077; " + shlex.join(["mkdir", "-m", "0700", root, source]) + "; "
        + shlex.join(["tar", "--no-same-permissions", "-x", "-C", source]), data=archive.read_bytes(), seconds=300)
    print("Preparing the builder. A cold candidate build can take hours.", flush=True)
    output = ssh(args, PYTHON.format(shlex.quote(source)) + " " + shlex.join([
        source + "/infra/cloud/rehearsal_storage_session.py", "prepare", root, source_sha, "--run", run,
        "--tfc-source", args.tfc_source, "--lock", args.lock]), seconds=8 * 3600)
    value = lease.parse_json(output)
    prepared = value["prepared"]
    pair.require(prepared["run"] == run and prepared["sourceSha256"] == source_sha and pair.is_digest(value["sha256"])
                 and prepared["source"] == source and prepared["credentialFile"] == root + "/provider-token",
                 "builder prepared another scope")
    return root, prepared, value["sha256"]


def storage_plan(prepared, baseline, cidr, now):
    """The storage lease contract names a pair window. Here it bounds the rehearsal, and no pair exists."""
    plan = storage.StoragePlan(
        run=prepared["run"], pair_run=secrets.token_hex(16), pair_location=PAIR_LOCATION, location=STORAGE_LOCATION,
        server_type=STORAGE_TYPE, builder_cidr=cidr, reader_cidr=cidr, baseline_sha256=pair.digest(baseline),
        creator_sha256=prepared["creatorSha256"], adapter_sha256=prepared["sourceSha256"],
        operator_public_key=approval_key(prepared["storageKey"]), nonce_sha256=prepared["nonceSha256"],
        pair_expires_at=now + PAIR_LIFETIME, expires_at=now + STORAGE_LIFETIME)
    plan.check()
    plan.check_window(now, starting=True)
    return plan


def reviewer(plan, baseline, inventory, key):
    checks = review.PreviewReview(plan, review.Scope(plan.operator_public_key, (plan.builder_cidr,), plan.location,
                                                     plan.server_type, plan.server_type, PROVIDER_VERSION), baseline, inventory)

    def dispatch(event, body, deadline):
        pair.require(event == "storage-" + body["phase"], "review callback differs")
        return checks.approve(body, key, deadline)

    return dispatch


def closed(final):
    """The builder deleted the host and read the initial inventory back."""
    return final["storageDeleted"] is True and final["initialBaselineVerified"] is True and not final["teardownFailures"]


def accept(final, plan, reviews):
    pair.require(final["storageRun"] == plan.run and final["run"] == plan.pair_run, "result belongs to another run")
    pair.require(final["status"] == "passed" and reviews == len(EVENTS) and closed(final)
                 and final["filePurgeVerified"] is True and final["pair"]["steps"] > 0 and final["pair"]["snapshotsReadBack"] >= 2,
                 "off-site rehearsal did not pass; inspect the private result before any retry")
    return final["pair"]["steps"]


def launch(args, workspace, root, prepared, digest):
    token = lease.read_private(args.credential_file, 4096).strip()
    key = workspace / "approver"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "terrace-storage-approver", "-f", str(key)],
                   check=True, timeout=10)
    api = ReadOnly(token.decode("ascii"))
    baseline = lease.baseline_from(api.inventory())
    plan = storage_plan(prepared, baseline, args.builder_cidr, int(time.time()))
    inputs = {"source": prepared["source"], "source_sha256": prepared["sourceSha256"],
              "credential_file": prepared["credentialFile"], "sudo": prepared["sudo"]}
    document = storage_document(inputs, prepared, plan, hashlib.sha256(token).hexdigest(),
                                approval_key(key.with_suffix(".pub").read_text().strip()))
    observer = channel.Observer(plan.run, key, reviewer(plan, baseline, api.inventory, key))
    command = shlex.join(["env", "PATH=" + prepared["toolRoot"] + "/bin:/run/current-system/sw/bin:/run/wrappers/bin",
                          prepared["tools"]["python"], "-B", "-u", prepared["source"] + "/infra/cloud/rehearsal_storage_session.py",
                          "execute", root, digest])
    dropped = False
    try:
        ssh(args, "set -eu; umask 077; set -C; cat >" + shlex.quote(prepared["credentialFile"]), data=token + b"\n")
        final = converse([*ssh_argv(args), command], {"storage": document, "prepared": digest}, observer, plan.expires_at,
                         workspace / "builder-errors.log", note=lambda event: print("Reviewed and signed " + event, flush=True))
        lease.write_private(workspace / "result.json", final)
        # Only a closed lease with a verified baseline may drop its credential, whatever the rehearsal did.
        if closed(final) and lease.baseline_from(api.inventory()) == baseline:
            ssh(args, shlex.join(["rm", "-f", prepared["credentialFile"]]))
            dropped = True
    finally:
        if not dropped:
            print("The builder still holds the provider token, because its expiry cleanup may need it: "
                  + prepared["credentialFile"] + ". Remove it once the provider inventory equals its baseline.", file=sys.stderr)
    steps = accept(final, plan, observer.index)
    pair.require(dropped, "provider inventory differs from its baseline")
    print(f"Off-site rehearsal passed: {steps} steps, {final['pair']['snapshotsReadBack']} snapshots read back. "
          "The storage host is deleted and the provider inventory equals its baseline.")


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--builder", required=True, help="user@address of the Linux builder")
    parser.add_argument("--identity", type=Path, required=True, help="SSH key file for the builder, used in place")
    parser.add_argument("--known-hosts", type=Path, required=True, help="file that pins the builder's host key")
    parser.add_argument("--root", required=True, help="existing private directory on the builder, outside any checkout")
    parser.add_argument("--tfc-source", required=True, help="reviewed TFC checkout on the builder")
    parser.add_argument("--lock", required=True, help="the builder's shared build lock")
    parser.add_argument("--revision", required=True, help="full Womb commit to run")
    parser.add_argument("--workspace", type=Path, required=True, help="new private local directory for the result")
    parser.add_argument("--builder-cidr", help="the builder's public IPv4 address as a /32")
    parser.add_argument("--credential-file", type=Path, help="mode 0600 file with the provider token")
    parser.add_argument("--owner-approved-lease", action="store_true", help="the owner approved this one lease")
    args = parser.parse_args(argv)
    pair.require(re.fullmatch(r"[0-9a-f]{40}", args.revision) and args.builder and not args.builder.startswith("-")
                 and all(REMOTE.fullmatch(value) and ".." not in value for value in (args.root, args.tfc_source, args.lock)),
                 "revision or builder path rejected")
    if args.owner_approved_lease:
        pair.require(args.builder_cidr and args.credential_file, "a lease needs --builder-cidr and --credential-file")
        network = ipaddress.IPv4Network(args.builder_cidr)
        pair.require(network.prefixlen == 32 and network.is_global, "the builder address must be a public /32")
    return args


def main(argv=None):
    os.umask(0o077)
    args = arguments(argv)
    now = time.time()
    end = now + STORAGE_LIFETIME + driver.TIMER_CLEANUP_SECONDS
    if args.owner_approved_lease:
        conflicts = driver.window_conflicts(driver.utc(now), driver.utc(end))
        pair.require(not conflicts, "the lease would overlap " + "; ".join(conflicts))
    args.workspace.mkdir(mode=0o700)
    workspace = lease.private_directory(args.workspace.resolve())
    run = secrets.token_hex(16)
    root, prepared, digest = stage(args, workspace, run)
    print(f"Prepared {root} for commit {args.revision}.")
    if not args.owner_approved_lease:
        print("No lease was requested. No credential was read and no provider was contacted.")
        return
    launch(args, workspace, root, prepared, digest)


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        detail = str(error) if isinstance(error, pair.Refused) else type(error).__name__
        print("Off-site launch stopped: " + detail + ". " + json.dumps(pair.failure_site(error)), file=sys.stderr)
        raise SystemExit(1)
