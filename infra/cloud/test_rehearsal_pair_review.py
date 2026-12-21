"""Independent saved-plan review with synthetic inventory and real SSH signatures."""

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

import rehearsal_pair_review as review

from test_rehearsal_lease import inventory


pair, lease, apply = review.pair, review.lease, review.apply
PAIR_RUN, STORAGE_RUN = "a" * 32, "b" * 32
VERSION = "1.42.0"
BUILDER, READER = "8.8.4.4/32", "9.9.9.9/32"
COMPUTED = "04da6b54-80e4-46f7-96ec-b56ff0331ba9"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def rendered(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"


class ReviewFixture:
    def __init__(self, work, *, offsite=False, changes=None):
        self.work, self.items, self.offsite = work, inventory(), offsite
        self.baseline = lease.baseline_from(self.items)
        self.operator = self.identity("operator")
        self.signer = work / "approver"
        signer_key = self.identity("approver")
        self.allowed = work / "allowed_signers"
        self.allowed.write_text(f"terrace-pair-approver {signer_key}\n")
        self.run = STORAGE_RUN if offsite else PAIR_RUN
        self.prefix = f"terrace-r-{self.run}"
        expiry = int(time.time()) + 20500
        self.scope = review.Scope(self.operator, (BUILDER, READER) if offsite else (BUILDER,),
                                  "hel1" if offsite else "nbg1", "cpx22" if offsite else "cpx42", "cpx22", VERSION)
        baseline = pair.digest(self.baseline)
        if offsite:
            self.plan = review.storage.StoragePlan(
                self.run, PAIR_RUN, "nbg1", "hel1", "cpx22", BUILDER, READER, baseline,
                digest("creator"), digest("adapter"), self.operator, self.nonce("original", "relay"),
                expiry - 1800, expiry,
            )
        else:
            self.plan = pair.Plan(self.run, digest("creator"), digest("install"), baseline, digest("adapter"),
                                  digest("builder"), digest("storage"), digest("reader"), expiry)
        if changes:
            self.scope = replace(self.scope, **changes)
        self.reviewer = review.PreviewReview(self.plan, self.scope, self.baseline, lambda: deepcopy(self.items))

    def identity(self, name):
        path = self.work / name
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
                       timeout=5, check=True, capture_output=True)
        return " ".join(path.with_suffix(".pub").read_text().split()[:2])

    def nonce(self, phase, role):
        return digest(f"{self.run}-{phase}-{role}")

    def foundation(self):
        return {"phase": "foundation", "run": self.run, "sshCidrs": sorted(self.scope.cidrs),
                "sshPublicKey": self.scope.key}

    def register_foundation(self):
        foundation = self.foundation()
        label = {lease.LABEL: self.run}
        self.items["firewalls"].append({"id": 8, "name": self.prefix + "-firewall", "labels": label,
                                        "applied_to": [], "rules": [{"direction": "in", "protocol": "tcp",
                                        "port": "22", "source_ips": foundation["sshCidrs"], "destination_ips": []}]})
        self.items["ssh_keys"].append({"id": 9, "name": self.prefix + "-key", "labels": label,
                                       "public_key": foundation["sshPublicKey"]})

    def config(self, phase):
        if phase == "foundation":
            return self.foundation()
        roles = ("relay",) if self.offsite else lease.ROLES
        site = "fsn1" if phase == "replacement" else self.scope.location
        values = {"phase": phase, "run": self.run, "image": "debian-13", "location": site,
                  "appType": self.scope.app_type, "relayType": self.scope.relay_type, "firewallId": 8, "sshKeyId": 9,
                  "bootstrapOperatorPublicKey": self.scope.key,
                  "bootstrapProofs": {role: {"nonceSha256": self.nonce(phase, role)} for role in roles}}
        if self.offsite:
            values["probeOnly"] = True
        return values

    def plan_shape(self, phase, config):
        """Model the declared resources and the reported native registration shape."""
        targets = apply.phase_targets(phase, self.run, probe_only=self.offsite and phase == "original")
        prefix = f"urn:pulumi:{phase}::{apply.PROJECT}::"
        provider = prefix + "pulumi:providers:hcloud::default_" + VERSION.replace(".", "_")
        stack = prefix + f"pulumi:pulumi:Stack::{apply.PROJECT}-{phase}"
        plans = {provider: {"steps": ["create"]}, stack: {"steps": ["create"]}}
        for urn, (kind, name) in targets.items():
            resource_type, role = urn.rsplit("::", 2)[1:]
            props = {"name": name, "labels": {lease.LABEL: self.run}}
            declared = {"type": resource_type, "name": role, "custom": True,
                        "inputDiff": {"adds": props}, "provider": provider + "::" + COMPUTED}
            if kind == "firewalls":
                props.update(rules=[{"direction": "in", "protocol": "tcp", "port": "22",
                                     "sourceIps": config["sshCidrs"], "__defaults": []}])
            elif kind == "ssh_keys":
                props.update(publicKey=config["sshPublicKey"])
            elif kind == "primary_ips":
                props.update(location=config["location"], type="ipv4", autoDelete=False, deleteProtection=False)
            else:
                ip_urn = next(candidate for candidate in targets if candidate.endswith(f"::{role}-ip"))
                props.update(location=config["location"], image=config["image"], serverType=config[f"{role}Type"],
                             firewallIds=[config["firewallId"]], sshKeys=[str(config["sshKeyId"])],
                             publicNets=[{"ipv4Enabled": True, "ipv4": COMPUTED, "ipv6Enabled": False, "__defaults": []}],
                             backups=False, deleteProtection=False, rebuildProtection=False,
                             userData={**apply.PULUMI_SECRET_SIGNATURE, "ciphertext": "synthetic-review-ciphertext"})
                declared.update(dependencies=[ip_urn], propertyDependencies={"publicNets": [ip_urn]},
                                additionalSecretOutputs=["userData"])
            plans[urn] = {"steps": ["create"], "goal": declared}
        return {"resourcePlans": plans}

    def request(self, phase, *, config=None, mutate=None):
        config = config or self.config(phase)
        saved = self.plan_shape(phase, config)
        if mutate:
            mutate(saved["resourcePlans"])
        probe = self.offsite and phase == "original"
        targets = apply.phase_targets(phase, self.run, probe_only=probe)
        raw_input, raw_plan = rendered(config), rendered(saved)
        stack = digest("synthetic stack config")
        report = {"creates": sorted(targets), "probeOnly": probe,
                  "roles": [] if phase == "foundation" else ["relay"] if probe else list(lease.ROLES),
                  "sourceSha256": self.plan.creator_sha256, "inputSha256": digest(raw_input), "planSha256": digest(raw_plan),
                  "stackConfigSha256": stack, "providerAndStackCreates": 2}
        return {"phase": phase, "input": raw_input, "saved": raw_plan, "review": rendered(report), "stack": stack}

    def approve(self, phase, **options):
        return self.reviewer.approve(self.request(phase, **options), self.signer, time.monotonic() + 10)

    def verify(self, result, *, namespace=None, different_digest=False):
        phase = result["phase"]
        sig = self.work / "approval.sig"
        sig.write_text(result["signature"])
        if self.offsite:
            message, expected_namespace = review.storage.storage_approval_message, review.storage.NAMESPACE
        else:
            message, expected_namespace = review.writer.approval_message, review.writer.APPROVAL_NAMESPACE
        reviewed_digest = digest("different") if different_digest else result["sha256"]
        return subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-f", str(self.allowed), "-I", "terrace-pair-approver",
             "-n", namespace or expected_namespace, "-s", str(sig)],
            input=message(self.plan, phase, reviewed_digest), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=8, check=False,
        ).returncode


def goal(plans, name):
    return next(row["goal"] for urn, row in plans.items() if urn.endswith("::" + name))


def adds(plans, name):
    return goal(plans, name)["inputDiff"]["adds"]


@unittest.skipUnless(shutil.which("ssh-keygen"), "requires local OpenSSH detached signing")
class PairReviewTest(unittest.TestCase):
    def fixture(self, **options):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        return ReviewFixture(Path(work.name).resolve(), **options)

    def test_real_independent_pair_signatures_and_sequence(self):
        f = self.fixture()
        with self.assertRaises(lease.Rejected):
            f.approve("original")
        foundation = f.approve("foundation")
        self.assertEqual(f.verify(foundation), 0)
        self.assertNotEqual(f.verify(foundation, different_digest=True), 0)
        with self.assertRaises(lease.Rejected):
            f.approve("foundation")
        f.register_foundation()
        for phase in ("original", "replacement"):
            result = f.approve(phase)
            self.assertEqual(result["sha256"], digest(f.request(phase)["review"]))
            self.assertEqual(f.verify(result), 0)
        self.assertEqual(len(f.reviewer.nonces), 4)

    def test_replacement_cannot_reuse_original_site_or_move_to_storage_site(self):
        f = self.fixture()
        f.approve("foundation")
        f.register_foundation()
        f.approve("original")
        for site in ("nbg1", "hel1"):
            with self.subTest(site=site), self.assertRaises(lease.Rejected):
                f.approve("replacement", config=dict(f.config("replacement"), location=site))
        self.assertEqual(f.verify(f.approve("replacement")), 0)

    def test_offsite_approval_has_its_own_plan_namespace_and_relay_only(self):
        f = self.fixture(offsite=True)
        self.assertEqual(f.verify(f.approve("foundation")), 0)
        f.register_foundation()
        result = f.approve("original")
        self.assertEqual(f.verify(result), 0)
        self.assertNotEqual(f.verify(result, namespace=review.writer.APPROVAL_NAMESPACE), 0)

    def test_private_preview_reads_exact_review_input_saved_plan_and_stack_config(self):
        f = self.fixture()
        request = f.request("foundation")
        phase = f.work / "foundation"
        phase.mkdir()
        project = f.work / "project/rehearsal-create"
        project.mkdir(parents=True)
        stack = "synthetic public stack settings\n"
        request["stack"] = digest(stack)
        report = json.loads(request["review"])
        report["stackConfigSha256"] = request["stack"]
        request["review"] = rendered(report)
        for path, value in ((phase / "review.json", request["review"]), (phase / "plan.json", request["saved"]),
                            (f.work / "foundation-input.json", request["input"]),
                            (project / "Pulumi.foundation.yaml", stack)):
            path.write_text(value)
            path.chmod(0o600)
        observed = review.preview(f.work, "foundation", digest(request["review"]))
        self.assertEqual(observed, request)
        self.assertEqual(f.verify(f.reviewer.approve(observed, f.signer, time.monotonic() + 10)), 0)
        (phase / "review.json").write_text(request["review"] + " ")
        with self.assertRaises(lease.Rejected):
            review.preview(f.work, "foundation", digest(request["review"]))

    def test_firewall_key_and_unexpected_registrations_are_refused(self):
        changes = {
            "wide-firewall": lambda rows: adds(rows, "firewall")["rules"][0].update(sourceIps=["0.0.0.0/0"]),
            "public-destination": lambda rows: adds(rows, "firewall")["rules"][0].update(destinationIps=["0.0.0.0/0"]),
            "wrong-port": lambda rows: adds(rows, "firewall")["rules"][0].update(port="443"),
            "attach-existing": lambda rows: adds(rows, "firewall").update(applyTos=[{"server": 1}]),
            "changed-key": lambda rows: adds(rows, "key").update(publicKey="synthetic wrong operator"),
            "replace-registration": lambda rows: next(iter(rows.values())).update(steps=["replace"]),
            "extra-registration": lambda rows: rows.update({"urn:unowned": {"steps": ["create"]}}),
        }
        for name, change in changes.items():
            with self.subTest(name=name):
                f = self.fixture()
                with self.assertRaises(lease.Rejected):
                    f.approve("foundation", mutate=change)
                self.assertEqual(f.reviewer.accepted, {})

    def test_server_identity_placement_protection_and_attachments_are_refused(self):
        f = self.fixture()
        f.approve("foundation")
        f.register_foundation()
        changes = {
            "type": lambda rows: adds(rows, "app").update(serverType="cpx52"),
            "image": lambda rows: adds(rows, "relay").update(image="unreviewed"),
            "host-location": lambda rows: adds(rows, "app").update(location="hel1"),
            "unrelated-firewall": lambda rows: adds(rows, "app").update(firewallIds=[1]),
            "extra-ssh-key": lambda rows: adds(rows, "app").update(sshKeys=["9", "3"]),
            "ipv6": lambda rows: adds(rows, "relay")["publicNets"][0].update(ipv6Enabled=True),
            "preexisting-attachment": lambda rows: adds(rows, "app-ip").update(assigneeId=1),
            "auto-delete": lambda rows: adds(rows, "relay-ip").update(autoDelete=True),
            "host-import": lambda rows: goal(rows, "app").update(importId="1"),
            "backup": lambda rows: adds(rows, "app").update(backups=True),
        }
        for name, change in changes.items():
            with self.subTest(name=name), self.assertRaises(lease.Rejected):
                f.approve("original", mutate=change)
        self.assertEqual(list(f.reviewer.accepted), ["foundation"])

    def test_live_foundation_and_bootstrap_nonces_remain_bound(self):
        f = self.fixture()
        f.approve("foundation")
        f.register_foundation()
        f.items["firewalls"][-1]["rules"][0]["port"] = "443"
        with self.assertRaises(lease.Rejected):
            f.approve("original")
        f.items["firewalls"][-1]["rules"][0]["port"] = "22"
        f.approve("original")
        proposed = f.config("replacement")
        proposed["bootstrapProofs"]["app"]["nonceSha256"] = f.nonce("original", "app")
        with self.assertRaises(lease.Rejected):
            f.approve("replacement", config=proposed)
        self.assertEqual(list(f.reviewer.accepted), ["foundation", "original"])

    def test_ipv4_dependency_existing_id_and_alias_registration_are_refused(self):
        f = self.fixture()
        f.approve("foundation")
        f.register_foundation()
        changes = {
            "existing-ip": lambda rows: adds(rows, "app")["publicNets"][0].update(ipv4=2),
            "goal-alias": lambda rows: goal(rows, "relay").update(aliases=["urn:synthetic-unrelated"]),
            "ip-property-dependency": lambda rows: goal(rows, "app")["propertyDependencies"].update(
                publicNets=[next(urn for urn in rows if urn.endswith("::relay-ip"))]),
            "registration-name": lambda rows: goal(rows, "app").update(name="synthetic-unrelated"),
        }
        for name, change in changes.items():
            with self.subTest(name=name), self.assertRaises(lease.Rejected):
                f.approve("original", mutate=change)

    def test_offsite_scope_cannot_override_independently_approved_route_or_location(self):
        for changes in ({"cidrs": ("0.0.0.0/0",)}, {"location": "fsn1"}, {"relay_type": "cpx42"}):
            with self.subTest(changes=changes), self.assertRaises(lease.Rejected):
                f = self.fixture(offsite=True, changes=changes)
                f.approve("foundation")
                f.register_foundation()
                f.approve("original")


if __name__ == "__main__":
    unittest.main()
