"""Independent operator-side controls for a synthetic pair. No provider writes from this host."""

from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
import time

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_pair_review as review
import rehearsal_pair_session as session
import rehearsal_pair_storage_lease as storage
import rehearsal_pair_writer as writer
from rehearsal_pair_operations import Placement
from rehearsal_pair_install import public_key
from rehearsal_pair_witness import MacWitness
import rehearsal_production_pair as pair
from rehearsal_production_pair import require


class ReadOnly(lease.Api):
    def request(self, route, **kw):
        require(not kw, "reviewer can only read provider inventory")
        return super().request(route)


def controller_path(warm):
    return warm["toolRoot"] + "/bin:/run/current-system/sw/bin:/run/wrappers/bin"


def driver_config(inputs, warm, directory):
    tools = warm["tools"]
    return dict(
        run_directory=str(directory),
        source=inputs["source"],
        python=tools["python"],
        credential_file=inputs["credential_file"],
        manifest_sha256=inputs["source_sha256"],
        sudo=inputs["sudo"],
        unit_path=controller_path(warm),
        child_path=controller_path(warm),
        ssh_keygen=tools["ssh_keygen"],
    )


def storage_document(inputs, warm, plan, credential_sha, approver):
    cfg = driver_config(inputs, warm, Path(inputs["credential_file"]).parent / plan.run)
    return dict(
        schema=1,
        config=cfg,
        plan=asdict(plan),
        approved_sha256=plan.approval_sha256(),
        approval_public_key=approver,
        credential_sha256=credential_sha,
    )


class MacOperator:
    def __init__(
        self,
        local,
        inputs,
        warm,
        plan,
        placement,
        baseline,
        *,
        resolver,
        pair_key,
        approver,
        reader_keys,
        passwords,
        credential_sha,
        version,
    ):
        self.local = lease.private_directory(local)
        self.inputs = inputs
        self.warm = warm
        self.storage = plan
        self.placement = placement
        self.baseline = baseline
        self.api = resolver
        self.credential = credential_sha
        self.approver = approver
        self.key = local / "approver"
        self.readers = reader_keys
        self.passwords = passwords
        self.version = version
        self.pair_key = writer.approval_key(pair_key)
        require(
            plan.pair_location == placement.location
            and plan.builder_cidr == placement.source
            and warm["sourceSha256"] == inputs["source_sha256"] == plan.adapter_sha256
            and warm["run"] == plan.pair_run
            and warm["storageRun"] == plan.run
            and warm["creatorSha256"] == plan.creator_sha256
            and warm["launchable"] is False,
            "prewarm source, lease or placement rejected",
        )
        self.storage_review = review.PreviewReview(
            plan,
            review.Scope(
                plan.operator_public_key,
                (plan.builder_cidr, plan.reader_cidr),
                plan.location,
                plan.server_type,
                plan.server_type,
                version,
            ),
            baseline,
            resolver.inventory,
        )

    def _offsite(self, body):
        plan = self.storage
        inventory = self.api.inventory()
        owned, collision = lease.select_owned(plan.run, self.baseline, inventory, "final")
        require(
            not collision
            and apply.without_owned(inventory, owned) == self.baseline
            and all(len(owned[k]) == 1 for k in lease.DELETION_ORDER),
            "offsite inventory differs from approval",
        )
        apply.verify_foundation(owned, self.storage_review.accepted["foundation"], attached=True)
        apply.verify_cohort(owned, inventory, self.storage_review.accepted["original"], apply.ids_by_kind(owned))
        (server,) = owned["servers"]
        (address,) = owned["primary_ips"]
        require(
            (server["id"], address["id"], address["ip"]) == (body["server_id"], body["ip_id"], body["host"]),
            "wrong storage identities",
        )
        pin = body["pin"].encode("ascii")
        public = pin.removeprefix((body["host"] + " ").encode())
        require(
            public != pin
            and public_key(public) == body["materialized"]["hostKeyFingerprint"]
            and review.sha(public) == body["materialized"]["hostKeySha256"],
            "unbound storage identity",
        )
        endpoint = SimpleNamespace(
            run=plan.run, server_id=server["id"], ip_id=address["id"], location=plan.location
        )
        witness = SimpleNamespace(
            host_key_sha256=review.sha(pin),
            paths=tuple(f"/srv/terrace-pair/{plan.run}/repository/{r}" for r in lease.ROLES),
        )
        scope = session.storage_scope(plan, endpoint, witness)
        base = lease.baseline_from(inventory)
        require(
            scope == body["storage_scope"] and pair.digest(base) == body["baseline_sha256"],
            "storage or pair baseline changed",
        )
        return pin, scope, base

    def _prepare(self, body):
        offsite = self.storage
        warm = self.warm
        m = body["materialized"]
        require(
            m["launchable"] is True
            and m["mode"] == "materialize"
            and m["hostKeyFingerprint"] != warm["hostKeyFingerprint"]
            and all(
                m[k] == warm[k]
                for k in (
                    "schema",
                    "run",
                    "storageRun",
                    "creatorSha256",
                    "sourceSha256",
                    "inputsSha256",
                    "stockOperatorFingerprint",
                    "installedOperatorFingerprint",
                    "secretsStageSha256",
                    "toolRoot",
                    "tools",
                    "websiteRevision",
                )
            ),
            "materialization differs from offline stage",
        )
        base = Path(self.inputs["credential_file"]).parent / offsite.pair_run
        cfg = driver_config(self.inputs, warm, base)
        cfg.update(
            kexec_archive=self.inputs["kexec_archive"],
            kexec_sha256=self.inputs["kexec_sha256"],
            ssh=warm["tools"]["ssh"],
            store_dir="/nix/store",
        )
        targets = {}
        for phase in lease.PHASES:
            for role in lease.ROLES:
                name = f"{phase}-{role}"
                targets[name] = {
                    "outputs": str(base / f"pair-stage-materialize-{role}"),
                    "host_stage": str(Path(self.inputs["scratch"]) / base.name / name),
                    "host_public": str(
                        base / f"production-pair-{phase}-secrets" / "hosts" / role / "ssh_host_ed25519_key.pub"
                    ),
                    "disk_gb": self.inputs[role + "_disk_gb"],
                }
        require(m["config"] == cfg and m["targets"] == targets, "unreviewed install paths or capacities")
        pin, scope, baseline = self._offsite(body)
        builder_scope = pair.digest(
            {"builder": self.pair_key, "source": offsite.adapter_sha256, "run": offsite.pair_run}
        )
        readers = {
            k: writer.approval_key(v.with_suffix(".pub").read_text().strip()) for k, v in self.readers.items()
        }
        reader_scope = pair.digest({"reader": self.approver, "keys": readers, "run": offsite.pair_run})
        plan = pair.Plan(
            offsite.pair_run,
            offsite.creator_sha256,
            m["productionInputsSha256"],
            pair.digest(baseline),
            offsite.adapter_sha256,
            builder_scope,
            scope,
            reader_scope,
            offsite.pair_expires_at,
        )
        directory = self.local / plan.run
        directory.mkdir(mode=0o700)
        plan.check(directory, plan.approval_sha256(), time.time())
        lease.write_private(directory / pair.STARTED, {"run": plan.run, "approvedSha256": plan.approval_sha256()})
        placement = self.placement
        self.pair_review = review.PreviewReview(
            plan,
            review.Scope(
                self.pair_key,
                (placement.source,),
                placement.location,
                placement.app_type,
                placement.relay_type,
                self.version,
            ),
            baseline,
            self.api.inventory,
        )
        self.witness = MacWitness(
            directory, offsite.run, body["host"], pin, self.readers, self.passwords, body["digests"], plan
        )
        self.digests = body["digests"]
        return dict(
            schema=1,
            plan=asdict(plan),
            approved_sha256=plan.approval_sha256(),
            credential_sha256=self.credential,
            config=cfg,
            targets=targets,
            approval_public_key=self.approver,
            pulumi_binary=m["tools"]["pulumi"],
        )

    def dispatch(self, event, body, deadline):
        if event == "prepare-pair":
            return self._prepare(body)
        if event == "inspect":
            require(
                body == {"digests": self.digests} and self.witness.inspect(deadline) == self.digests,
                "observer did not confirm repository configurations",
            )
            return {"verified": True}
        if event.startswith("check-before-"):
            return self.witness.readback(event, body, deadline)
        side, phase = event.split("-", 1)
        require(side in ("storage", "pair") and phase == body["phase"], "review callback differs")
        reviewer = self.storage_review if side == "storage" else self.pair_review
        return reviewer.approve(body, self.key, deadline)
