#!/usr/bin/env python3
"""Dispatch the exact independently approved preview and apply in bounded Linux units."""

import argparse
import base64
from dataclasses import asdict, fields
import hashlib
import hmac
import json
import math
from pathlib import Path
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

import rehearsal_lease as lease
import rehearsal_lease_driver as driver
import rehearsal_pair_guard as guard
from rehearsal_pair_install import InstallTarget, PairInstaller
import rehearsal_production_pair as pair
from rehearsal_production_provider import ProductionProvider
from rehearsal_production_transition import Authority, ED25519_WIRE_PREFIX, protected
import rehearsal_provider_transport as transport


PHASES = ("foundation", *lease.PHASES)
ACTIONS = ("preview", "apply")
APPROVAL_NAMESPACE = "terrace-production-pair-v1"
APPROVER = "terrace-pair-approver"
CONFIG_KEYS = {
    "schema", "plan", "approved_sha256", "credential_sha256", "config",
    "pulumi_binary", "approval_public_key", "targets",
}
DRIVER_KEYS = {
    "run_directory", "source", "python", "credential_file", "manifest_sha256", "sudo",
    "unit_path", "child_path", "kexec_archive", "kexec_sha256", "ssh", "ssh_keygen", "store_dir",
}
PATH_FIELDS = ("run_directory", "source", "credential_file", "kexec_archive", "store_dir")
TOOL_FIELDS = ("python", "sudo", "ssh", "ssh_keygen")
TARGET_KEYS = {"outputs", "host_stage", "host_public", "disk_gb"}
# The transport also checks the actual writer clock immediately before dispatch.
PRELAUNCH_ALLOWANCE = (transport.WRITER_SECONDS - transport.JOURNAL_SECONDS - transport.MIN_UPDATE_SECONDS
                       - transport.PULUMI_STOP_ALLOWANCE - transport.AFTER_UPDATE)
WRITER_RECEIPT_LIMIT = 32 * 1024 * 1024


def require(condition, reason):
    pair.require(condition, reason)


def exact_keys(value, expected):
    require(type(value) is dict and set(value) == expected, "writer input fields rejected")


def absolute(value):
    require(type(value) is str and Path(value).is_absolute() and "\x00" not in value,
            "absolute writer input path required")
    return Path(value)


def tool(value):
    path = absolute(value)
    require(path.is_file() and os.access(path, os.X_OK), "reviewed writer executable unavailable")
    return str(path)


def tool_path(value):
    require(type(value) is str and all(absolute(entry).is_dir() for entry in value.split(os.pathsep)),
            "reviewed writer search path unavailable")


def approval_message(plan, phase, review_sha256):
    """Exact bytes for independent review and signing; the runtime never signs."""
    require(type(plan) is pair.Plan and phase in PHASES and pair.is_digest(review_sha256),
            "writer approval scope rejected")
    return (json.dumps({"schema": 1, "run": plan.run, "phase": phase, "action": "apply",
                        "planSha256": plan.approval_sha256(), "reviewSha256": review_sha256},
                       sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")


def approval_key(value):
    match = (re.fullmatch(r"ssh-ed25519 ([A-Za-z0-9+/]{68})(?: [ -~]{1,120})?", value)
             if type(value) is str else None)
    require(match is not None and base64.b64decode(match[1]).startswith(ED25519_WIRE_PREFIX),
            "independent approval key rejected")
    return "ssh-ed25519 " + match[1]


def verify_signature(cfg, public_key, signature_path, namespace, message, deadline):
    approved = lease.read_private(signature_path, 4096)
    with tempfile.TemporaryDirectory(dir=cfg.run_directory, prefix=".verify-approval-") as tmp:
        allowed_signers, signature = Path(tmp, "allowed-signers"), Path(tmp, "approval.sig")
        allowed_signers.write_text(f"{APPROVER} {public_key}\n", encoding="ascii")
        signature.write_bytes(approved)
        remaining = min(5, deadline - time.monotonic())
        require(remaining > 0, "writer signature verification deadline reached")
        result = subprocess.run(
            [cfg.ssh_keygen, "-Y", "verify", "-f", str(allowed_signers), "-I", APPROVER,
             "-n", namespace, "-s", str(signature)],
            input=message, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=cfg.child_env(), timeout=remaining, check=False,
        )
        require(result.returncode == 0, "independent writer approval signature rejected")


class PairWriter:
    """Parent dispatcher and child configuration from one independently pinned file."""

    def __init__(self, config_path, config_sha256, runner):
        self.config_path = absolute(str(config_path))
        self.config_sha256 = config_sha256
        settings_dir = lease.private_directory(self.config_path.parent)
        require(self.config_path == self.config_path.resolve(), "writer configuration path must be canonical")
        document = self._settings()
        exact_keys(document, CONFIG_KEYS)
        require(type(document["schema"]) is int and document["schema"] == 1,
                "writer configuration schema rejected")
        exact_keys(document["plan"], {field.name for field in fields(pair.Plan)})
        self.plan = pair.Plan(**document["plan"])
        lease.expected_names(self.plan.run)
        require(type(self.plan.expires_at) is int and all(
            pair.is_digest(value) for key, value in asdict(self.plan).items() if key.endswith(("sha256", "scope"))
        ) and len({self.plan.builder_scope, self.plan.storage_scope, self.plan.reader_scope}) == 3,
                "writer plan inputs rejected")
        self.approved_sha256 = document["approved_sha256"]
        self.credential_sha256 = document["credential_sha256"]
        require(self.approved_sha256 == self.plan.approval_sha256() and pair.is_digest(self.credential_sha256),
                "independent plan approval or credential binding rejected")
        self.approval_public_key = approval_key(document["approval_public_key"])
        self.pulumi_binary = tool(document["pulumi_binary"])
        exact_keys(document["config"], DRIVER_KEYS)
        values = document["config"].copy()
        for key in TOOL_FIELDS:
            values[key] = tool(values[key])
        for key in PATH_FIELDS:
            values[key] = absolute(values[key])
        for key in ("unit_path", "child_path"):
            tool_path(values[key])
        self.config = driver.Config(**values)
        cfg = self.config
        require(lease.private_directory(cfg.run_directory) == cfg.run_directory.resolve()
                and cfg.run == self.plan.run and settings_dir.parent == cfg.run_directory.parent
                and settings_dir != cfg.run_directory, "writer settings must be in a private sibling of the run")
        require(cfg.source == cfg.source.resolve(strict=True) and cfg.source.is_dir()
                and not cfg.source.is_relative_to(cfg.run_directory)
                and not cfg.run_directory.is_relative_to(cfg.source)
                and cfg.manifest_sha256 == self.plan.adapter_sha256
                and pair.is_digest(cfg.kexec_sha256), "writer source or install review rejected")
        targets = document["targets"]
        exact_keys(targets, {f"{phase}-{role}" for phase in lease.PHASES for role in lease.ROLES})
        install_targets = {}
        for phase in lease.PHASES:
            for role in lease.ROLES:
                row = targets[f"{phase}-{role}"]
                exact_keys(row, TARGET_KEYS)
                install_targets[phase, role] = InstallTarget(
                    absolute(row["outputs"]), absolute(row["host_stage"]),
                    absolute(row["host_public"]), row["disk_gb"],
                )
        self.runner = runner
        self.guard = guard.PairGuard(cfg, runner, self.plan, self.credential_sha256)
        self.installer = PairInstaller(cfg, install_targets, runner)

    def _settings(self):
        raw = lease.read_private(self.config_path, 65536)
        require(pair.is_digest(self.config_sha256) and hmac.compare_digest(
            hashlib.sha256(raw).hexdigest(), self.config_sha256), "writer configuration pin rejected")
        return lease.parse_json(raw)

    def _current_inputs(self):
        self._settings()
        return self.installer.production_inputs_sha256()

    def transport(self, deadline, cancelled):
        return transport.ProviderTransport(
            self.config.run_directory, self.config.credential_file, self.credential_sha256,
            pulumi_binary=self.pulumi_binary, tool_path=self.config.unit_path, deadline=deadline,
            cancelled=cancelled, runner=self.runner,
        )

    def authority(self, expiry_ready, inventory):
        return Authority(self.plan, self.approved_sha256, self.config.manifest_sha256,
                         self.credential_sha256, self._current_inputs, expiry_ready, inventory)

    def _call_scope(self, call, step):
        require(type(call) is pair.Call and call.plan == self.plan and call.directory == self.config.run_directory
                and call.step == step and call.timeout_seconds == pair.BOUNDS[step]
                and math.isfinite(call.deadline) and call.deadline <= call.monotonic() + call.timeout_seconds,
                "writer call scope rejected")
        if call.interrupted():
            raise InterruptedError
        require(call.monotonic() < call.deadline, "writer call deadline reached")

    def preflight_inventory(self, call):
        """Observe a fresh inventory within the transport's maximum prelaunch allowance."""
        self._call_scope(call, "preflight")
        cutoff = min(call.deadline, call.monotonic() + PRELAUNCH_ALLOWANCE)
        inventory = self.transport(cutoff, call.interrupted).inventory()
        require(call.monotonic() < cutoff and pair.digest(lease.baseline_from(inventory)) == self.plan.baseline_sha256,
                "provider preflight latency or inventory rejected")
        return inventory

    def _verified_approval(self, phase, review_sha256, deadline):
        message = approval_message(self.plan, phase, review_sha256)
        _, current = protected(self.config.run_directory, f"{phase}/review.json")
        require(current == review_sha256, "writer preview bytes differ from the requested approval")
        verify_signature(self.config, self.approval_public_key,
                         self.config_path.parent / f"{phase}-approval.sig",
                         APPROVAL_NAMESPACE, message, deadline)

    def _receipt(self, phase, action):
        return self.config.run_directory / f"production-pair-{phase}-{action}-writer.json"

    def _dispatch(self, call, phase, action, review_sha256=None):
        require(phase in PHASES and action in ACTIONS, "writer phase or action rejected")
        self._call_scope(call, "create-replacement" if phase == "replacement" else "create-original")
        directory = self.config.run_directory
        receipt = self._receipt(phase, action)
        require(not os.path.lexists(receipt), "writer result already exists")
        require(self._current_inputs() == self.plan.production_inputs_sha256, "writer install inputs changed")
        cutoff = min(call.deadline - transport.PULUMI_STOP_ALLOWANCE,
                     call.monotonic() + transport.WRITER_SECONDS + 10)
        if action == "apply":
            self._verified_approval(phase, review_sha256, cutoff)
        argv = self.config.py("infra", "cloud", "rehearsal_pair_writer.py") + [
            str(self.config_path), self.config_sha256, phase, action, repr(cutoff),
        ]
        if action == "apply":
            argv.append(review_sha256)
        remaining = cutoff - call.monotonic()
        require(remaining > 0, "writer dispatch deadline reached")
        result = self.runner.run(guard.bounded_writer_unit(self.config, phase, action, argv), remaining,
                                 label=call.step, cwd=directory, env=self.config.child_env(),
                                 grace=5, interrupted=call.interrupted)
        if result.reason == "interrupted" or call.interrupted():
            raise InterruptedError
        require(result.code == 0 and result.reason is None and result.gone and call.monotonic() <= cutoff,
                "bounded writer outcome is uncertain")
        observed = pair.private_json(directory, receipt.name, WRITER_RECEIPT_LIMIT)
        exact_keys(observed, {"run", "phase", "action", "configSha256", "reviewSha256", "result"})
        require(observed == self._envelope(phase, action, observed["reviewSha256"], observed["result"]),
                "writer result scope rejected")
        _, current = protected(directory, f"{phase}/review.json")
        require(current == observed["reviewSha256"], "writer result differs from its exact preview")
        if action == "preview":
            require(observed["result"] is None, "unexpected writer preview result")
            return current
        require(current == review_sha256, "writer result differs from its approved preview")
        if phase == "foundation":
            created = pair.private_json(directory, "foundation-created.json", 4096)
            require(observed["result"] == created, "writer foundation result differs from created identities")
            return created
        row = observed["result"]
        exact_keys(row, {"hosts", "inventory"})
        cohort = pair.Cohort(tuple(pair.Host(**host) for host in row["hosts"]), row["inventory"])
        manifest = pair.private_json(directory, "lease.json", 4 * 1024 * 1024)
        pair.checked_hosts(call, phase, cohort, manifest["baseline"])
        return cohort

    def _envelope(self, phase, action, review_sha256, result):
        return {"run": self.plan.run, "phase": phase, "action": action, "configSha256": self.config_sha256,
                "reviewSha256": review_sha256, "result": result}

    def preview(self, call, phase):
        return self._dispatch(call, phase, "preview")

    def apply(self, call, phase, observed_review_sha256):
        return self._dispatch(call, phase, "apply", observed_review_sha256)

    def _child(self, phase, action, deadline, review_sha256, cancelled):
        require(phase in PHASES and action in ACTIONS and math.isfinite(deadline) and time.monotonic() < deadline,
                "writer invocation rejected")
        guard.verify_writer_identity(self.plan.run, phase, action, user=self.config.user)
        receipt = self._receipt(phase, action)
        require(not os.path.lexists(receipt), "writer result already exists")
        if action == "apply":
            self._verified_approval(phase, review_sha256, deadline)
        else:
            require(review_sha256 is None, "preview does not accept an approval")
        api = self.transport(deadline, cancelled)

        def expiry():
            return self.guard.writer_expiry_ready(authority, phase, action)

        authority = self.authority(expiry, api.inventory)
        provider = ProductionProvider(authority, api)
        if action == "preview":
            review_sha256 = getattr(provider, f"preview_{phase}")(self.config.run_directory, cancelled=cancelled)
            require(pair.is_digest(review_sha256), "provider review digest rejected")
            result = None
        else:
            result = getattr(provider, f"create_{phase}")(self.config.run_directory, review_sha256, cancelled=cancelled)
            if type(result) is pair.Cohort:
                result = asdict(result)
        if cancelled():
            raise InterruptedError
        require(time.monotonic() < deadline, "writer result deadline reached")
        lease.write_private(receipt, self._envelope(phase, action, review_sha256, result))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, exit_on_error=False)
    parser.add_argument("config_path")
    parser.add_argument("config_sha256")
    parser.add_argument("phase", choices=PHASES)
    parser.add_argument("action", choices=ACTIONS)
    parser.add_argument("deadline", type=float)
    parser.add_argument("review_sha256", nargs="?")
    os.umask(0o077)
    interrupted = False

    def stop(_signal, _frame):
        nonlocal interrupted
        interrupted = True

    args = None
    try:
        args, extra = parser.parse_known_args(argv)
        require(not extra and sys.platform == "linux", "writer arguments or operating system rejected")
        for sig in pair.SIGNALS:
            signal.signal(sig, stop)
        writer = PairWriter(args.config_path, args.config_sha256, driver.Runner())
        writer._child(args.phase, args.action, args.deadline, args.review_sha256, lambda: interrupted)
    except (Exception, KeyboardInterrupt) as exc:
        if args is not None:
            try:
                directory = lease.private_directory(Path(args.config_path).parent)
                lease.write_private(directory / f"{args.phase}-{args.action}-failure.json", pair.failure_site(exc))
            except (OSError, ValueError):
                pass
        print("Production pair writer failed. Inspect protected evidence and retain expiry.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
