"""Independent validation of the exact offsite and pair create-only Pulumi previews."""

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import subprocess
import time

import rehearsal_apply as apply
import rehearsal_lease as lease
import rehearsal_pair_storage_lease as storage
import rehearsal_pair_writer as writer
import rehearsal_production_pair as pair
from rehearsal_production_transition import replacement_location
from rehearsal_production_pair import require


def sha(data):
    return hashlib.sha256(data).hexdigest()


def preview(directory, phase, expected):
    require(phase in apply.PHASES, "unknown preview phase")
    raw = lease.read_private(directory / phase / "review.json", 65536)
    require(sha(raw) == expected, "preview receipt changed")
    return {
        "phase": phase,
        "review": raw.decode(),
        "input": lease.read_private(directory / f"{phase}-input.json", 4096).decode(),
        "saved": lease.read_private(directory / phase / "plan.json", apply.PULUMI_OUTPUT_LIMIT).decode(),
        "stack": apply.optional_sha(directory / "project/rehearsal-create" / f"Pulumi.{phase}.yaml"),
    }


def sign(key, namespace, message, deadline):
    timeout = min(deadline - time.monotonic(), 8)
    require(timeout > 0 and len(message) <= 65536, "review signing deadline or size exceeded")
    lease.read_private(key, 16384)
    result = subprocess.run(
        ["ssh-keygen", "-Y", "sign", "-n", namespace, "-f", str(key)],
        input=message,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        env={"PATH": os.environ["PATH"], "HOME": str(key.parent)},
        check=False,
    )
    require(
        result.returncode == 0 and result.stdout.startswith(b"-----BEGIN SSH SIGNATURE-----"),
        "could not sign approved review",
    )
    return result.stdout.decode("ascii")


@dataclass(frozen=True)
class Scope:
    key: str
    cidrs: tuple[str, ...]
    location: str
    app_type: str
    relay_type: str
    provider_version: str


class PreviewReview:
    """One-use, sequenced review with a fresh provider foundation observation."""

    def __init__(self, plan, scope, baseline, inventory):
        self.storage = type(plan) is storage.StoragePlan
        require(self.storage or type(plan) is pair.Plan, "unrecognized approval plan")
        require(plan.baseline_sha256 == pair.digest(baseline), "independent baseline differs")
        if self.storage:
            plan.check()
            require(
                writer.approval_key(scope.key) == writer.approval_key(plan.operator_public_key)
                and sorted(set(scope.cidrs)) == sorted({plan.builder_cidr, plan.reader_cidr})
                and scope.location == plan.location
                and scope.app_type == scope.relay_type == plan.server_type,
                "offsite scope differs from the approved storage plan",
            )
        self.phases = storage.PHASES if self.storage else writer.PHASES
        self.plan = plan
        self.scope = scope
        self.baseline = baseline
        self.inventory = inventory
        self.accepted = {}
        self.nonces = set()

    def _foundation(self):
        return {
            "run": self.plan.run,
            "phase": "foundation",
            "sshCidrs": sorted(set(self.scope.cidrs)),
            "sshPublicKey": writer.approval_key(self.scope.key),
        }

    def _check_input(self, phase, config):
        require(type(config) is dict, "missing phase input")
        items = self.inventory()
        owned, collisions = lease.select_owned(self.plan.run, self.baseline, items, "final")
        require(
            not collisions and apply.without_owned(items, owned) == self.baseline, "unexpected inventory drift"
        )
        if phase == "foundation":
            require(not any(owned.values()) and config == self._foundation(), "unexpected foundation request")
            return set()
        require(
            not owned["servers"]
            and not owned["primary_ips"]
            and len(owned["firewalls"]) == len(owned["ssh_keys"]) == 1,
            "unexpected deployment identities",
        )
        apply.verify_foundation(owned, self._foundation())
        site = replacement_location(self.scope.location) if phase == "replacement" else self.scope.location
        expected = {
            "run": self.plan.run,
            "phase": phase,
            "image": "debian-13",
            "location": site,
            "appType": self.scope.app_type,
            "relayType": self.scope.relay_type,
            "firewallId": lease.positive_id(owned["firewalls"][0]["id"]),
            "sshKeyId": lease.positive_id(owned["ssh_keys"][0]["id"]),
            "bootstrapOperatorPublicKey": self._foundation()["sshPublicKey"],
        }
        if self.storage:
            expected["probeOnly"] = True
        proofs = config["bootstrapProofs"]
        roles = ("relay",) if self.storage else lease.ROLES
        require(
            set(proofs) == set(roles)
            and config == dict(expected, bootstrapProofs=proofs)
            and all(set(p) == {"nonceSha256"} and pair.is_digest(p["nonceSha256"]) for p in proofs.values()),
            "server placement, SSH identity or bootstrap proof changed",
        )
        nonces = {p["nonceSha256"] for p in proofs.values()}
        require(len(nonces) == len(roles) and self.nonces.isdisjoint(nonces), "reused proof nonce")
        if self.storage:
            require(nonces == {self.plan.nonce_sha256}, "offsite proof differs from preflight")
        if phase == "replacement":
            require(
                config == dict(self.accepted["original"], phase=phase, location=site, bootstrapProofs=proofs),
                "replacement differs from the original pair",
            )
        return nonces

    def _resources(self, saved, phase, config, probe):
        targets = apply.phase_targets(phase, self.plan.run, probe_only=probe)
        servers = []
        for urn, (kind, name) in targets.items():
            row = saved["resourcePlans"][urn]
            goal = row["goal"]
            adds = goal["inputDiff"]["adds"]
            logical = urn.rsplit("::", 1)[1]
            require(
                goal.get("name") == logical
                and goal.get("type") == apply.RESOURCE_TYPES[logical][1]
                and goal.get("custom") is True
                and set(goal["inputDiff"]) == {"adds"}
                and not goal.get("aliases")
                and not goal.get("deletedWith")
                and not goal.get("replaceWith")
                and not goal.get("importID"),
                "changed resource registration",
            )
            fields = {
                "firewalls": {"rules"},
                "ssh_keys": {"publicKey"},
                "primary_ips": {"location", "autoDelete", "type", "deleteProtection"},
                "servers": {
                    "serverType",
                    "image",
                    "firewallIds",
                    "publicNets",
                    "sshKeys",
                    "userData",
                    "backups",
                    "deleteProtection",
                    "rebuildProtection",
                    "location",
                },
            }
            require(set(adds) == {"name", "labels"} | fields[kind], "unexpected saved resource fields")
            require(
                adds["name"] == name
                and adds["labels"] == {lease.LABEL: self.plan.run}
                and not goal.get("protect")
                and not goal.get("retainOnDelete")
                and not goal.get("importId"),
                "wrong target, lifecycle or ownership",
            )
            if kind == "firewalls":
                (rule,) = adds["rules"]
                require(
                    rule["direction"] == "in"
                    and rule["protocol"] == "tcp"
                    and str(rule["port"]) == "22"
                    and sorted(rule["sourceIps"]) == config["sshCidrs"]
                    and not rule.get("destinationIps")
                    and not adds.get("applyTos"),
                    "unexpected ingress or attachment",
                )
            elif kind == "ssh_keys":
                require(adds["publicKey"] == config["sshPublicKey"], "SSH public key changed")
            elif kind == "primary_ips":
                require(
                    adds["location"] == config["location"]
                    and adds["type"] == "ipv4"
                    and adds["autoDelete"] is False
                    and adds["deleteProtection"] is False
                    and not adds.get("assigneeId"),
                    "primary address scope changed",
                )
            else:
                servers.append(urn)
                (net,) = adds["publicNets"]
                role = logical
                primary = next(u for u in targets if u.endswith("::" + role + "-ip"))
                # Pulumi serializes an unknown numeric ID using this marker in saved previews.
                require(
                    net.get("ipv4") == "04da6b54-80e4-46f7-96ec-b56ff0331ba9"
                    and set(net) <= {"ipv4", "ipv4Enabled", "ipv6Enabled", "__defaults"}
                    and not net.get("__defaults")
                    and goal.get("dependencies") == [primary]
                    and goal.get("propertyDependencies", {}).get("publicNets") == [primary],
                    "server must use the new same-role primary address",
                )
                require(
                    adds["location"] == config["location"]
                    and adds["serverType"] == config[role + "Type"]
                    and adds["image"] == config["image"]
                    and adds["firewallIds"] == [config["firewallId"]]
                    and adds["sshKeys"] == [str(config["sshKeyId"])]
                    and net["ipv4Enabled"] is True
                    and net["ipv6Enabled"] is False
                    and all(adds[k] is False for k in ("backups", "deleteProtection", "rebuildProtection"))
                    and not any(adds.get(k) for k in ("networks", "volumes", "placementGroupId")),
                    "server or network scope changed",
                )
        apply.check_secret_plan(saved, servers)
        return sorted(targets)

    def approve(self, request, key, deadline):
        phase = request["phase"]
        require(
            len(self.accepted) < len(self.phases) and phase == self.phases[len(self.accepted)],
            "replayed or out of sequence review",
        )
        require(time.time() < self.plan.expires_at, "expired authority")
        probe = self.storage and phase == "original"
        data, raw, saved = (request[k].encode() for k in ("input", "review", "saved"))
        require(
            len(data) <= 4096 and len(raw) <= 65536 and len(saved) <= apply.PULUMI_OUTPUT_LIMIT,
            "preview size limit exceeded",
        )
        apply.reject_plaintext(saved, (b"PRIVATE KEY-----",))
        config, report, plan = map(lease.parse_json, (data, raw, saved))
        apply.validate_saved_plan(plan, phase, self.plan.run, self.scope.provider_version, probe_only=probe)
        targets = self._resources(plan, phase, config, probe)
        roles = [] if phase == "foundation" else ["relay"] if probe else list(lease.ROLES)
        require(
            report
            == {
                "creates": targets,
                "probeOnly": probe,
                "roles": roles,
                "sourceSha256": self.plan.creator_sha256,
                "inputSha256": sha(data),
                "planSha256": sha(saved),
                "stackConfigSha256": request["stack"],
                "providerAndStackCreates": report["providerAndStackCreates"],
            }
            and report["providerAndStackCreates"] in (1, 2)
            and (request["stack"] is None or pair.is_digest(request["stack"])),
            "preview binding rejected",
        )
        nonces = self._check_input(phase, config)
        if self.storage:
            namespace, message = storage.NAMESPACE, storage.storage_approval_message
        else:
            namespace, message = writer.APPROVAL_NAMESPACE, writer.approval_message
        signature = sign(key, namespace, message(self.plan, phase, sha(raw)), deadline)
        self.accepted[phase] = config
        self.nonces.update(nonces)
        return {"phase": phase, "run": self.plan.run, "sha256": sha(raw), "signature": signature}
