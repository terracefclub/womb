"""Linux half of the off-site migration rehearsal: one storage lease, no application hosts.

`prepare` creates local keys, tools and builds and contacts no provider. `execute`
receives the approved lease configuration over a pinned SSH pipe, acquires the
storage host, runs the rehearsal against it, purges it and closes the lease.
"""

import argparse
import os
from pathlib import Path
import resource
import shutil
import signal
import sys
import time

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_pair_review as review
from rehearsal_pair_channel import Supervision, encode, send
from rehearsal_pair_inputs import sha_private
from rehearsal_pair_install import rescue
from rehearsal_pair_live import REVIEW_ARMOR, reviewed_runtime
from rehearsal_pair_run import receive
from rehearsal_pair_session import PairSession
from rehearsal_pair_stage import BoundedStage, SYSTEM_PATH, resolved_tools, reviewed_operator, tool_expression
from rehearsal_pair_storage_lease import StorageLease
import rehearsal_production_pair as pair
from rehearsal_storage_target import RehearsalTarget, exercise

PREPARED = "storage-rehearsal-prepared.json"
SUDO = "/run/wrappers/bin/sudo"
PREPARE_SECONDS = 1800
# Queue for the build lock, the driver build and the bounded driver itself.
REHEARSAL_SECONDS = 4 * 3600


class StorageSession(PairSession):
    """Reuse the paired session's lease, setup and cleanup order for one rehearsal on the builder."""

    def __init__(self, storage, *, review, rehearse, target=None, **clocks):
        super().__init__(storage, storage_review=review, compose=rehearse, synthetic_only=True,
                         sftp_factory=target or (lambda endpoint: RehearsalTarget(endpoint, storage.directory)), **clocks)
        factory = self.sftp_factory

        def remember(endpoint):
            self.target = factory(endpoint)
            return self.target

        self.sftp_factory = remember

    def _workflow(self, _endpoint, _witness):
        def run():
            # The rehearsal owns no provider asset, so every outcome continues to the purge and lease cleanup.
            facts = {"teardownFailures": []}
            try:
                self.compose(self.target, self.monotonic() + REHEARSAL_SECONDS, self._interrupted, facts)
                facts["status"] = "passed"
            except (Exception, KeyboardInterrupt) as error:
                facts.update(status="interrupted" if self.cancelled else "failed", failedSite=pair.failure_site(error))
            return facts

        return run


def prepare(root, source, source_sha256, run, tfc_source, lock, runner, interrupted):
    root = lease.private_directory(root)
    lease.expected_names(run)
    pair.require(root == root.resolve() and source == source.resolve() and source.parent == root
                 and driver.tree_manifest(source) == source_sha256 and not (source / ".git").exists(),
                 "staged source differs from the reviewed archive")
    directory = root / run
    directory.mkdir(mode=0o700)
    nix = str(Path(shutil.which("nix")).resolve())
    stage = BoundedStage(directory, {"nix": nix, "source": source}, runner, PREPARE_SECONDS, interrupted)
    stage.home.mkdir(mode=0o700)
    tool_root = stage.build(tool_expression(source), directory / "storage-tools")
    tools = resolved_tools(tool_root)
    path = f"{tool_root}/bin:{SYSTEM_PATH}:/run/wrappers/bin"
    stage.env["PATH"] = path
    public, _ = reviewed_operator(directory, "operator-ed25519", tools, stage, generate=True)
    nonce = rescue.write_proof_nonce(directory / "original-relay-bootstrap-nonce")
    rescue.write_new_text(directory / "rehearsal_lease.py", (source / "infra/cloud/rehearsal_lease.py").read_text())
    creator = driver.stage_project(directory, source, tools["bun"], stage)
    pair.require(creator == apply.source_sha(directory / "project/rehearsal-create"), "storage creator differs")
    # A cold candidate build must not run while a leased host waits.
    pair.require(runner.run([str(source / "platform/nix-migration-prewarm"), str(root / "roots"), str(tfc_source)],
                            6 * 3600, label="prewarm", cwd=str(root), env=rehearsal_environment(path, lock),
                            interrupted=interrupted, stdout_only=True).code == 0, "candidate prewarm failed")
    pair.require(driver.tree_manifest(source) == source_sha256, "staged source changed during preparation")
    result = {"run": run, "storageKey": public, "nonceSha256": nonce, "creatorSha256": creator, "sourceSha256": source_sha256,
              "toolRoot": str(tool_root), "tools": {name: tools[name] for name in ("python", "ssh_keygen")},
              "source": str(source), "credentialFile": str(root / "provider-token"), "sudo": SUDO,
              "tfcSource": str(tfc_source), "lock": str(lock)}
    lease.write_private(root / PREPARED, result)
    return result


def rehearsal_environment(path, lock):
    # The rehearsal calls sudo by name, and only the wrapper is setuid. The controller path lists it last.
    return {"PATH": str(Path(SUDO).parent) + ":" + path, "HOME": str(Path.home()), "USER": os.environ["USER"], "LANG": "C.UTF-8", "TZ": "UTC",
            "BUILD_LOCK": str(lock), "PYTHONDONTWRITEBYTECODE": "1"}


def execute(root, digest, request, *, runner=None, rehearse=None):
    root = lease.private_directory(root)
    pair.require(sha_private(root / PREPARED) == digest, "prepared inputs differ from their reviewed digest")
    prepared = pair.private_json(root, PREPARED)
    pair.require(type(request) is dict and set(request) == {"storage", "prepared"} and request["prepared"] == digest
                 and request["storage"]["plan"]["run"] == prepared["run"]
                 and request["storage"]["config"]["source"] == prepared["source"]
                 and request["storage"]["config"]["credential_file"] == prepared["credentialFile"]
                 and request["storage"]["plan"]["operator_public_key"] == prepared["storageKey"],
                 "controller request rejected")
    settings = root / "storage-settings"
    settings.mkdir(mode=0o700)
    path = settings / "config.json"
    lease.write_private(path, request["storage"])
    storage = StorageLease(path, sha_private(path), runner or driver.Runner())
    guests = root / "guests"
    guests.mkdir(mode=0o700)
    command = [str(Path(prepared["source"]) / "platform/nix-migration-rehearsal"), "--output", str(guests),
               "--tfcSource", prepared["tfcSource"]]

    def against(target, deadline, interrupted, facts):
        exercise(target, command, root, deadline, interrupted, facts,
                 environment=rehearsal_environment(storage.cfg.child_path, prepared["lock"]))

    with reviewed_runtime(storage.cfg.child_path), Supervision(storage.cfg, storage.approver) as exchange:
        def signed_review(phase, sha, deadline):
            reply = exchange("storage-" + phase, review.preview(storage.directory, phase, sha), deadline, session._interrupted)
            pair.require(set(reply) == {"phase", "run", "sha256", "signature"}
                         and (reply["phase"], reply["run"], reply["sha256"]) == (phase, storage.plan.run, sha)
                         and type(reply["signature"]) is str and len(reply["signature"]) <= 4096
                         and REVIEW_ARMOR.fullmatch(reply["signature"]), "independent review rejected")
            rescue.write_new_text(settings / f"{phase}-approval.sig", reply["signature"])

        session = StorageSession(storage, review=signed_review, rehearse=rehearse or against)
        return session.run()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "execute"])
    parser.add_argument("root", type=Path)
    parser.add_argument("digest", help="source tree digest for prepare, prepared receipt digest for execute")
    parser.add_argument("--run")
    parser.add_argument("--tfc-source", type=Path)
    parser.add_argument("--lock", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    pair.require(sys.platform == "linux" and os.getuid() != 0, "requires the unprivileged Linux builder")
    if args.action == "prepare":
        stopped = []
        for sig in pair.SIGNALS:
            signal.signal(sig, lambda *_: stopped.append(True))
        pair.require(args.run and args.tfc_source and args.tfc_source.is_absolute() and args.lock and args.lock.is_absolute(),
                     "preparation arguments rejected")
        result = prepare(args.root, args.root / "source", args.digest, args.run, args.tfc_source.resolve(strict=True), args.lock,
                         driver.Runner(), lambda: bool(stopped))
        send(1, encode({"prepared": result, "sha256": sha_private(args.root / PREPARED)}), time.monotonic() + 10)
        return
    signal.alarm(40)
    request = receive()
    signal.alarm(0)
    send(1, encode({"final": execute(args.root, args.digest, request)}), time.monotonic() + 10)


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:
        # Locations only. Messages and values can be private.
        print("Storage rehearsal stopped at " + str(pair.failure_site(error)), file=sys.stderr)
        raise SystemExit(1)
