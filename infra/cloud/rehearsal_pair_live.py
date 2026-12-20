"""Connect the Linux operator to an authenticated independent rehearsal controller."""

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import resource
import sys
import time

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_pair_review as review
import rehearsal_pair_stage as stage
import rehearsal_pair_witness as witness
from rehearsal_pair_inputs import load_prepared_inputs, sha_private
from rehearsal_pair_install import rescue
from rehearsal_pair_operator import PairOperator, PreparedPair, RoleMaterial
from rehearsal_pair_reader import MAX_EXPECTED
from rehearsal_pair_storage_lease import StorageLease
from rehearsal_pair_writer import PairWriter, approval_key
import rehearsal_production_pair as pair


EXCHANGE_RESERVE = 45
MAX_MATERIALIZE = 1200
REVIEW_ARMOR = re.compile(r"-----BEGIN SSH SIGNATURE-----\n(?:[A-Za-z0-9+/=]+\n)+-----END SSH SIGNATURE-----\n")


@contextmanager
def reviewed_runtime(path):
    """Use the fixed reviewed executable search path and suppress credential core dumps."""
    previous_path = os.environ.get("PATH")
    soft, hard = resource.getrlimit(resource.RLIMIT_CORE)
    resource.setrlimit(resource.RLIMIT_CORE, (0, hard))
    os.environ["PATH"] = path
    try:
        yield
    finally:
        if previous_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = previous_path
        resource.setrlimit(resource.RLIMIT_CORE, (soft, hard))


class Live:
    def __init__(self, root, prepared_digest, storage_path, storage_digest, placement, reader_keys, exchange):
        self.root = Path(root)
        self.prepared = load_prepared_inputs(self.root, prepared_digest)
        self.spec = stage.spec_document(self.prepared.stage_spec, self.prepared.stage_spec_sha256)
        self.runner = driver.Runner()
        self.storage = StorageLease(storage_path, storage_digest, self.runner)
        self.placement = placement
        pair.require(callable(exchange) and type(reader_keys) is dict and set(reader_keys) == set(lease.ROLES),
                     "independent rehearsal controller or reader keys missing")
        validated = {role: approval_key(reader_keys[role].decode("ascii").strip()) for role in lease.ROLES
                     if type(reader_keys[role]) is bytes and 0 < len(reader_keys[role]) <= 4096}
        pair.require(set(validated) == set(lease.ROLES) and len(set(validated.values())) == len(lease.ROLES),
                     "independent app and relay reader keys must be distinct Ed25519 identities")
        self.reader_keys = {role: value.encode("ascii") for role, value in validated.items()}
        self.exchange = exchange
        self.prewarm = self._check_prewarm()
        self.pair_settings = self.root / "pair-settings"
        pair.require(self.pair_settings != self.storage.path.parent and not os.path.lexists(self.pair_settings),
                     "paired writer settings must be a fresh private sibling")
        self.pair_writer = None

    def _check_prewarm(self):
        directory = self.prepared.pair_directory
        receipt = pair.private_json(directory, stage.PREWARM)
        storage = self.storage
        plan = storage.plan
        tool_root = Path(receipt["toolRoot"])
        tool_link = directory / "pair-stage-tools"
        expected_path = str(tool_root / "bin") + ":" + str(stage.SYSTEM_PATH) + ":/run/wrappers/bin"
        pair.require(receipt["schema"] == 1 and receipt["mode"] == "prewarm" and receipt["launchable"] is False
                     and receipt["inputsSha256"] == self.prepared.stage_spec_sha256
                     and receipt["hostKeySha256"] == self.prepared.prewarm_host_key_sha256
                     and receipt["sourceSha256"] == self.spec["source_sha256"] == plan.adapter_sha256
                     and receipt["run"] == directory.name == plan.pair_run
                     and receipt["storageRun"] == self.spec["storage_run"] == plan.run
                     and storage.directory == self.prepared.storage_directory
                     and storage.cfg.source == self.spec["source"] and storage.cfg.child_path == expected_path
                     and tool_link.is_symlink() and tool_link.resolve(strict=True) == tool_root
                     and receipt["tools"] == stage.resolved_tools(tool_root)
                     and Path(storage.pulumi).resolve() == Path(receipt["tools"]["pulumi"]).resolve(),
                     "prewarm, reviewed tools or storage plan differ from prepared inputs")
        creator = receipt["creatorSha256"]
        pair.require(creator == plan.creator_sha256 and all(
            apply.source_sha(path / "project/rehearsal-create") == creator
            for path in (directory, storage.directory)
        ), "prewarmed pair or staged storage creator differs from its review")
        expected_stock = approval_key(lease.read_private(
            self.prepared.storage_bootstrap_public, 4096).decode("ascii").strip())
        pair.require(approval_key(plan.operator_public_key) == expected_stock
                     and self.prepared.storage_nonce_sha256 == plan.nonce_sha256,
                     "storage stock bootstrap key or nonce differs from the approved plan")
        return receipt

    def _exchange(self, event, body, deadline, interrupted):
        if interrupted():
            raise InterruptedError
        pair.require(time.monotonic() < deadline, "independent exchange deadline reached")
        reply = self.exchange(event, body, deadline, interrupted)
        if interrupted():
            raise InterruptedError
        pair.require(type(reply) is dict and time.monotonic() < deadline, "independent exchange response rejected")
        return reply

    def _review(self, event, directory, settings, run, phase, sha, deadline, interrupted):
        request = review.preview(directory, phase, sha)
        reply = self._exchange(event, request, deadline, interrupted)
        pair.require(set(reply) == {"phase", "run", "sha256", "signature"}
                     and reply["phase"] == phase and reply["run"] == run and reply["sha256"] == sha
                     and type(reply["signature"]) is str and 0 < len(reply["signature"]) <= 4096
                     and REVIEW_ARMOR.fullmatch(reply["signature"]),
                     "independent review signature scope or format rejected")
        rescue.write_new_text(settings / f"{phase}-approval.sig", reply["signature"])

    def _storage_review(self, phase, sha, deadline):
        storage = self.storage
        self._review("storage-" + phase, storage.directory, storage.path.parent,
                     storage.plan.run, phase, sha, deadline, self.operator.session._interrupted)

    def _pair_review(self, call, phase, sha):
        pair.require(self.pair_writer is not None and call.plan == self.pair_writer.plan
                     and call.directory == self.prepared.pair_directory,
                     "Linux review request outside the approved paired workflow")
        self._review("pair-" + phase, call.directory, self.pair_settings, call.plan.run,
                     phase, sha, call.deadline, call.interrupted)
        return True

    def _materialize(self, context):
        endpoint = context.endpoint
        raw = lease.read_private(endpoint.known_hosts, 4096)
        text = raw.decode("ascii")
        match = re.fullmatch(re.escape(endpoint.host) + r" (ssh-ed25519 [A-Za-z0-9+/]{68})\n", text)
        pair.require(match is not None and hashlib.sha256(raw).hexdigest() == context.witness.host_key_sha256,
                     "live storage pin differs from the verified stock endpoint")
        public = approval_key(match[1]) + "\n"
        path = self.prepared.stage_spec.parent / "live-storage-host.pub"
        rescue.write_new_text(path, public)
        pin_sha = sha_private(path)
        remaining = min(MAX_MATERIALIZE, int(context.deadline - time.monotonic()) - EXCHANGE_RESERVE)
        pair.require(remaining >= 60 and not context.interrupted(), "materialization deadline or approval reserve reached")
        prepared = self.prepared
        result = stage.stage("materialize", prepared.pair_directory, prepared.stage_spec, prepared.stage_spec_sha256,
                             path, pin_sha, self.runner, timeout=remaining, interrupted=context.interrupted)
        receipt = pair.private_json(prepared.pair_directory, stage.MATERIALIZED)
        pair.require(result == receipt and receipt["launchable"] is True and receipt["mode"] == "materialize"
                     and receipt["run"] == self.storage.plan.pair_run and receipt["storageRun"] == endpoint.run
                     and receipt["hostKeySha256"] == pin_sha and receipt["inputsSha256"] == prepared.stage_spec_sha256
                     and receipt["tools"] == self.prewarm["tools"]
                     and receipt["sourceSha256"] == self.prewarm["sourceSha256"]
                     and receipt["creatorSha256"] == self.prewarm["creatorSha256"],
                     "materialized Linux stage differs from prewarm or the approved storage pin")
        return receipt, text

    def _prepare_pair(self, context, digests):
        materialized, pin = self._materialize(context)
        endpoint = context.endpoint
        request = {"materialized": materialized, "host": endpoint.host, "pin": pin, "server_id": endpoint.server_id,
                   "ip_id": endpoint.ip_id, "digests": digests, "storage_scope": context.storage_scope,
                   "baseline_sha256": context.baseline_sha256}
        document = self._exchange("prepare-pair", request, context.deadline, context.interrupted)
        plan = pair.Plan(**document["plan"])
        pair.require(document["config"] == materialized["config"] and document["targets"] == materialized["targets"]
                     and document["pulumi_binary"] == materialized["tools"]["pulumi"]
                     and document["credential_sha256"] == self.storage.credential_sha256
                     and document["approved_sha256"] == plan.approval_sha256()
                     and plan.run == self.storage.plan.pair_run and plan.expires_at == self.storage.plan.pair_expires_at
                     and plan.baseline_sha256 == context.baseline_sha256 and plan.storage_scope == context.storage_scope
                     and plan.adapter_sha256 == materialized["sourceSha256"]
                     and plan.creator_sha256 == materialized["creatorSha256"]
                     and plan.production_inputs_sha256 == materialized["productionInputsSha256"],
                     "independent writer configuration differs from verified composition")
        plan.check(self.prepared.pair_directory, document["approved_sha256"], time.time())
        self.pair_settings.mkdir(mode=0o700)
        path = self.pair_settings / "config.json"
        lease.write_private(path, document)
        self.pair_writer = PairWriter(path, sha_private(path), self.runner)
        tools = materialized["tools"]
        return PreparedPair(self.pair_writer, materialized["secretsStageSha256"],
                            self.prepared.run_ca, self.prepared.run_ca_sha256, tools["tailscale"], tools["tailscaled"])

    def _inspect_reader(self, call, _context, digests):
        pair.require(self.pair_writer is not None and call.plan == self.pair_writer.plan
                     and call.step == "preflight", "independent reader preflight scope rejected")
        reply = self._exchange("inspect", {"digests": digests}, call.deadline, call.interrupted)
        return set(reply) == {"verified"} and reply["verified"] is True

    def _readback(self, call, snapshots, producer_manifests):
        pair.require(self.pair_writer is not None and call.plan == self.pair_writer.plan
                     and call.directory == self.prepared.pair_directory
                     and call.step in ("check-before-retire", "check-before-restore"),
                     "independent readback request outside the approved pair")
        detached = {role: lease.read_private(path, MAX_EXPECTED)
                    for role, path in zip(lease.ROLES, producer_manifests, strict=True)}
        request = witness.make_request(call, snapshots, detached)
        response = self._exchange(call.step, request, call.deadline, call.interrupted)
        return witness.verify_response(call, snapshots, request, response)

    def run(self):
        pair.require(sys.platform == "linux" and os.getuid() != 0, "live pair operator requires unprivileged Linux")
        roles = []
        for role in lease.ROLES:
            row = self.prepared.role_inputs[role]
            writer_public = lease.read_private(row.writer_public, 4096)
            roles.append(RoleMaterial(role, row.writer_identity, writer_public, self.reader_keys[role], row.password_file))
        with reviewed_runtime(self.storage.cfg.child_path):
            self.operator = PairOperator(self.storage, placement=self.placement, roles=tuple(roles),
                                         restic=self.prewarm["tools"]["restic"], storage_review=self._storage_review,
                                         prepare_pair=self._prepare_pair, pair_review=self._pair_review,
                                         inspect_reader=self._inspect_reader, readback=self._readback)
            return self.operator.run()
