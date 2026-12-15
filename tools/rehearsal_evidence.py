#!/usr/bin/env python3
"""Summarize recorded all-services rehearsal evidence without opening payloads or logs."""

import argparse
import json
import math
import os
import re
import stat
import sys

SCOPE = "terrace-disposable-synthetic"
LIMIT = 65536
TRUE_CHECKS = (
    "automation", "relayControlPlane", "documensoNativeCreate",
    "documensoNativeSignedEnvelope", "windmillIndividualSsoAndWorkerExecution",
    "windmillOriginalRosterContract", "vaultwardenNativeEncryptionAndAttachments",
    "vaultwardenSyntheticMasterPasswordsOnlyOnRetainedDevice", "vaultwardenEncryptedFileCapture",
    "sourceBootstrapIdentityAndGlobalRolesPreserved", "restoreOperatingUserLoginDenied",
    "managedAppBootstrapRoleAssumptionDenied", "restoredWindmillDatabaseRoleIsolation",
    "restoredDatabaseConnectionLimits", "freshK3sRuntimeRetainedPVCReadWrite",
    "windmillFreshContainersDataAndWorkerExecution", "windmillRestoredOriginalRosterContract",
    "windmillRestoredIdentityIndependentAdminRecovery", "vaultwardenFreshEncryptedVaultAndAttachments",
    "vaultwardenRestoredIdentityIndependentAdminRecovery", "documensoFreshContainer",
    "documensoRestoredPdfAndEncrypted2FA", "documensoRestoredSignedEnvelopeAndCertificate",
    "documensoRestoredSigningRequestCompleteAndSinkOff", "documensoRestoredIdentityIndependentRecovery",
    "restoredAutomation", "restoredRelayControlPlane",
)
TIMINGS = (
    "scenarioTotal", "bootstrapApplication", "secondBootstrapApplication", "bootstrapAutomation",
    "secondBootstrapAutomation", "bootstrapRelay", "secondBootstrapRelay", "bootstrapTailnetPeers",
    "secondBootstrapTailnetPeers", "simultaneousOriginalApplications", "simultaneousRestoredApplications",
    "websiteLifecycleOriginal", "websiteLifecycleRestored", "backup-gateway", "backup-automation",
    "backup-relay", "fullEncryptedCheck", "restore-application", "restore-automation",
    "restore-relay", "recoveredBootstrapApplication", "recoveredBootstrapAutomation",
    "documensoCreate", "documensoSyntheticSign", "documensoFreshVerify", "documensoFreshRecoveryAccess",
    "windmillCreate", "windmillFreshRestore", "vaultwardenCreate", "vaultwardenFreshRestore",
    "restoredTailnetAccess", "tailnetFunctionalAccess", "documensoSyntheticSmtp", "finalQuiesceWriters",
)
NATIVE = ("website", "documents", "workflow", "vault")
CONTAINERS = ("terrace-documenso", "terrace-windmill-server", "terrace-windmill-worker")
UNITS = ("keycloak", "terrace-cms", "terrace-web", "postgresql", "k3s", "terrace-documenso", "vaultwarden")


def unique_keys(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError()
    return data


def private_receipt(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > LIMIT:
            raise ValueError()
        with os.fdopen(os.dup(fd), "rb") as stream:
            data = stream.read(LIMIT + 1)
        if len(data) > LIMIT:
            raise ValueError()
        return json.loads(data, object_pairs_hook=unique_keys)
    finally:
        os.close(fd)


def number(value):
    if type(value) is int:
        return 0 <= value <= 2**63 - 1
    return type(value) is float and math.isfinite(value) and value >= 0


def positive_int(value):
    return type(value) is int and 0 < value <= 2**63 - 1


def mapping(value):
    return value if isinstance(value, dict) else {}


def protocol(value):
    value = mapping(value)
    native = mapping(value.get("nativeApplications"))
    return (positive_int(value.get("protocolAssertions")) and value.get("browserSwitch") is True
            and all(native.get(key) is True for key in NATIVE))


def lifecycle(value):
    value = mapping(value)
    counts, steps = mapping(value.get("checks")), mapping(value.get("stepSeconds"))
    return bool(counts and steps and all(positive_int(n) for n in counts.values())
                and all(number(n) for n in steps.values()))


def guests(value, flag, expected):
    if not isinstance(value, list) or len(value) != expected:
        return set()
    names = {"gateway", "automation", "relay"}
    if expected == 4:
        names.add("client")
    if {mapping(row).get("name") for row in value if isinstance(mapping(row).get("name"), str)} != names:
        return set()
    identities = set()
    for row in value:
        row = mapping(row)
        pid, start = row.get("pid"), row.get("start")
        if not positive_int(pid) or not isinstance(start, str) or not re.fullmatch(r"[0-9]+", start) or row.get(flag) is not True:
            return set()
        identities.add((pid, start))
    return identities if len(identities) == expected else set()


def contains_false(value):
    if isinstance(value, dict):
        return any(contains_false(item) for item in value.values())
    if isinstance(value, list):
        return any(contains_false(item) for item in value)
    return value is False


def summarize(receipt):
    receipt = mapping(receipt)
    scenario = mapping(receipt.get("scenario"))
    checks = mapping(scenario.get("checks"))
    timings = mapping(scenario.get("timings"))
    containment = mapping(receipt.get("containment"))
    run_id = receipt.get("runId")
    missing = []

    def require(name, condition):
        if not condition:
            missing.append(name)

    require("receipt schema and scope", positive_int(receipt.get("schema")) and receipt["schema"] == 1
            and receipt.get("scope") == SCOPE and positive_int(scenario.get("schema"))
            and scenario.get("schema") == 1 and scenario.get("scope") == SCOPE)
    require("completed run", receipt.get("complete") is True)
    require("compute off", receipt.get("computeOff") is True and checks.get("allGuestsStopped") is True)
    original = guests(scenario.get("originalGuests"), "absentBeforeRestore", 3)
    final = guests(scenario.get("finalGuests"), "absentAfterShutdown", 4)
    identities = original | final
    require("guest absence witnesses", len(original) == 3 and len(final) == 4 and len(identities) == 7)
    observed = containment.get("observedGuestPids")
    require("containment witness", isinstance(run_id, str) and re.fullmatch(r"[a-f0-9]{32}", run_id) is not None
            and containment.get("unit") == "terrace-rehearsal-" + run_id + ".service"
            and isinstance(observed, list) and all(positive_int(pid) for pid in observed)
            and bool(identities) and {pid for pid, _ in identities} <= set(observed))
    require("driver duration", number(containment.get("driverSeconds")) and containment["driverSeconds"] > 0)
    require("recorded check failure", not contains_false(checks))
    for name in TRUE_CHECKS:
        require("check: " + name, checks.get(name) is True)
    tailnet = ("nativeSensorRead", "deniedPeer", "deniedOtherPeerSsh", "deniedPathAndWrite", "deniedBackendPortAndLAN")
    for name in ("tailnetPrivateAccess", "restoredTailnetIdentitiesAndPrivateAccess"):
        item = mapping(checks.get(name))
        require("tailnet: " + name, all(item.get(key) is True for key in tailnet))
    execution = mapping(scenario.get("execution"))
    for key, required in (
        ("nativeSystemd", ("web", "cms", "keycloak", "postgresql", "vaultwarden", "headscale", "home-assistant", "frigate", "go2rtc")),
        ("managedPodman", ("documenso", "windmill-server", "windmill-worker")),
        ("k3sWorkloads", ("synthetic persistent-volume probe",)),
    ):
        values = execution.get(key)
        require("execution: " + key, isinstance(values, list) and all(isinstance(v, str) for v in values)
                and set(required) <= set(values))
    require("execution: guest count", execution.get("testGuestCount") == 4)
    for name in ("application", "simultaneousRestoredApplications", "restoredApplication"):
        require("protocol: " + name, protocol(checks.get(name)))
    require("restored protocol consistency", checks.get("restoredApplication") ==
            checks.get("simultaneousRestoredApplications"))
    for name in ("websiteLifecycleOriginal", "websiteLifecycleRestored"):
        require("lifecycle: " + name, lifecycle(checks.get(name)))
    for name in TIMINGS:
        require("timing: " + name, number(timings.get(name)) and timings[name] > 0)
    require("scenario duration", number(timings.get("scenarioTotal")) and timings["scenarioTotal"] > 0
            and number(containment.get("driverSeconds")) and containment["driverSeconds"] >= timings["scenarioTotal"])

    artifacts = mapping(scenario.get("artifacts"))
    for name in ("encrypted-repository.tar", "recovery-escrow.tar"):
        item = mapping(artifacts.get(name))
        require("artifact receipt: " + name, positive_int(item.get("bytes")) and isinstance(item.get("sha256"), str)
                and re.fullmatch(r"[a-f0-9]{64}", item["sha256"]) is not None)

    limits = mapping(scenario.get("postgresConnectionLimits"))
    roles = mapping(limits.get("roles"))
    expected_roles = ("keycloak", "terrace_cms", "terrace_documenso", "terrace_windmill", "terrace_vaultwarden")
    maximum, reserved, headroom = (limits.get(key) for key in ("configuredMaximum", "superuserReserved", "nonAppHeadroom"))
    valid_limits = (all(positive_int(roles.get(key)) for key in expected_roles) and set(roles) == set(expected_roles)
                    and positive_int(maximum) and maximum == 64 and positive_int(reserved) and reserved >= 3 and positive_int(headroom)
                    and headroom == maximum - reserved - sum(roles.values()) and headroom >= 10)
    require("postgres capacity", valid_limits)
    capacity = {"configuredMaximum": maximum, "superuserReserved": reserved, "nonAppHeadroom": headroom} if valid_limits else None

    samples = mapping(scenario.get("postgresConnectionSamples"))
    sample_summary = {}
    for phase in ("original", "restored"):
        item = mapping(samples.get(phase))
        valid = (positive_int(item.get("samples")) and item["samples"] >= 2
                 and positive_int(item.get("sampledPeakClients")) and positive_int(item.get("configuredMaximum"))
                 and item["sampledPeakClients"] <= item["configuredMaximum"] == 64
                 and type(item.get("elapsedMs")) is int and 100 <= item["elapsedMs"] <= 355000)
        require("postgres samples: " + phase, valid)
        if valid:
            sample_summary[phase] = {key: item[key] for key in ("samples", "sampledPeakClients", "configuredMaximum", "elapsedMs")}

    peaks = mapping(scenario.get("peakBytes"))
    peak_summary = {}
    for unit in UNITS:
        valid = positive_int(peaks.get(unit))
        require("memory: " + unit, valid)
        if valid:
            peak_summary[unit] = peaks[unit]
    other_peaks = {}
    for group, names in (("automationPeakBytes", ("home-assistant", "frigate", "go2rtc", "nginx")),
                         ("relayPeakBytes", ("headscale", "nginx"))):
        values = mapping(scenario.get(group))
        other_peaks[group] = {}
        for name in names:
            valid = positive_int(values.get(name))
            require("memory: " + group + "/" + name, valid)
            if valid:
                other_peaks[group][name] = values[name]
    container_summary = {}
    for group in ("containerMemory", "restoredContainerMemory"):
        container_summary[group] = {}
        for name in CONTAINERS:
            item = mapping(mapping(scenario.get(group)).get(name))
            valid = positive_int(item.get("peakBytes")) and positive_int(item.get("maximumBytes"))
            require("container memory: " + group + "/" + name, valid)
            if valid:
                container_summary[group][name] = {key: item[key] for key in ("peakBytes", "maximumBytes")}

    purge = receipt.get("syntheticStatePurged")
    require("purge state recorded", type(purge) is bool)
    groups = {
        "backup": ("timing: backup-", "timing: fullEncryptedCheck", "artifact receipt:", "check: vaultwardenEncryptedFileCapture"),
        "restore": ("timing: restore-", "timing: recoveredBootstrap", "check: restored", "check: freshK3s",
                    "check: windmillFresh", "check: vaultwardenFresh", "check: documensoFresh",
                    "check: documensoRestored", "check: windmillRestored", "check: vaultwardenRestored",
                    "check: sourceBootstrap", "check: restoreOperating", "check: managedApp",
                    "timing: documensoFresh", "timing: windmillFresh", "timing: vaultwardenFresh", "timing: restoredTailnetAccess"),
        "functional": ("check:", "protocol:", "lifecycle:", "tailnet:", "execution:", "recorded check failure", "restored protocol"),
        "teardown": ("completed run", "compute off", "guest absence witnesses", "containment witness", "purge state recorded"),
    }
    coverage = {group: "missing-or-invalid" if any(item.startswith(prefixes) for item in missing) else "recorded"
                for group, prefixes in groups.items()}
    return {
        "status": "incomplete" if missing else "evidence-complete",
        "coverage": coverage,
        "missing": missing,
        "syntheticStatePurged": purge if type(purge) is bool else None,
        "driverSeconds": containment.get("driverSeconds") if number(containment.get("driverSeconds")) else None,
        "seconds": {name: timings[name] for name in TIMINGS if number(timings.get(name))},
        "protocolAssertions": {name: mapping(checks.get(name))["protocolAssertions"]
                               for name in ("application", "simultaneousRestoredApplications") if protocol(checks.get(name))},
        "postgresCapacity": capacity,
        "postgresSamples": sample_summary,
        "gatewayPeakBytes": peak_summary,
        **other_peaks,
        **container_summary,
        "guestAbsenceWitnessCount": len(identities),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipts", nargs="+", help="owner-only receipt.json files")
    args = parser.parse_args()
    reports = []
    for index, path in enumerate(args.receipts, 1):
        try:
            report = summarize(private_receipt(path))
        except (OSError, ValueError, TypeError, RecursionError):
            report = {"status": "unreadable-or-invalid", "missing": ["private schema-1 receipt"]}
        reports.append({"receiptNumber": index, **report})
    print(json.dumps(reports, indent=2, allow_nan=False))
    return 0 if all(r["status"] == "evidence-complete" for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
