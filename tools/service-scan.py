#!/usr/bin/env python3
"""Scan every deployed service closure with Grype and apply the release gate.

Each closure audit is judged by tools/closure-release-gate.py against that
service's file in platform/vulnerability-exceptions/: every Critical or High
finding needs its own unexpired exception, and an entry that no longer matches
anything fails too. Lower severities are reported in the audit and do not block.

With --base, services that fail are scanned again in that checkout with the same
tools and database, and the run fails only for what the change introduced. What
blocks the base as well is left to the scan of trunk (docs/service-inventory.md).
"""
import argparse
import collections
import datetime
import json
from pathlib import Path
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
NIX_FILE = ROOT / "tools/service-closures.nix"
BEFORE_REWRITE = ("--arg", "beforeRewrite", "true")
EXCEPTIONS = ROOT / "platform/vulnerability-exceptions"
GATE = runpy.run_path(str(ROOT / "tools/closure-release-gate.py"))
# Versionless local wrappers, hooks and model data: no advisory can name them.
UNVERSIONED = {
    "podman": ["podman-helper-binary-wrapper"],
    "frigate": ["coco_91cl_bkgr.txt", "expand-response-params", "ssdlite_mobiledet_coco_qat_postprocess.tflite",
                "ssdlite_mobiledet_coco_qat_postprocess_edgetpu.tflite", "strip.sh"],
}


def evaluate(service, directory, today, exceptions=EXCEPTIONS):
    """Judge one completed closure audit with that service's exception file."""
    return GATE["judge"](directory, exceptions / f"{service}.json", today, closure_only=True)


def describe(service, verdict):
    scope = verdict["scopes"]["closure"]
    lines = [f"{service}: " + ("pass" if verdict["passed"] else "BLOCKED")
             + f" critical={scope['findings']['CRITICAL']} high={scope['findings']['HIGH']}"
             + f" excepted={scope['excepted']} unexcepted={scope['unexceptedCount']} stale={len(verdict['stale'])}"]
    for label, rows in (("unexcepted", scope["unexcepted"]), ("expired", scope["expired"]),
                        ("stale", verdict["stale"])):
        lines += [f"  {label}: {row['advisory']} {row['package']} {row['version']}" for row in rows]
    return "\n".join(lines)


def blockers(verdict):
    """What blocks one service, counted so two scans compare, and how many rows are unlisted."""
    scope = verdict["scopes"]["closure"]
    rows = scope["unexcepted"] + scope["expired"]
    # A finding is counted without its version: another version of a package that
    # the advisory already blocks is not new, one more blocked version of it is.
    # An exception that stops matching its version is new.
    keys = collections.Counter(("finding", row["advisory"], row["packageType"], row["package"], "") for row in rows)
    keys.update(("stale exception", row["advisory"], "", row["package"], row["version"]) for row in verdict["stale"])
    return keys, scope["unexceptedCount"] - len(rows)


def introduced(head, base):
    """Per service, what blocks head and not base. A service that base lacks introduces all it has."""
    result = {}
    for service, verdict in head.items():
        if verdict["passed"]:
            continue
        keys, unlisted = blockers(verdict)
        before, unlisted_before = blockers(base[service]) if service in base else (collections.Counter(), 0)
        new = sorted(keys - before)
        # Unlisted rows cannot be matched, so they pass only for an unchanged closure.
        if unlisted and (unlisted > unlisted_before
                         or verdict["subject"]["closureRootId"] != base[service]["subject"]["closureRootId"]):
            new.append(("finding", "unlisted", "", "unlisted", ""))
        if new:
            result[service] = new
    return result


def scan_base(base, services, args):
    """Run base's own scan of these services with the head's tools and database."""
    script = base / "tools/service-scan.py"
    present = [name for name in services if name in runpy.run_path(str(script))["service_names"]()]
    if not present:
        return {}
    output = args.output / "base"
    code = subprocess.run([sys.executable, "-B", str(script), "--tools", str(args.tools),
                           "--db-archive", str(args.db_archive), "--db-sha256", args.db_sha256,
                           "--output", str(output), *present], stdout=subprocess.DEVNULL).returncode
    if code not in (0, 1):
        raise RuntimeError("the scan of the base is incomplete")
    summary = json.loads((output / "services.json").read_text())
    if set(summary) != set(present):
        raise RuntimeError("the scan of the base is incomplete")
    return summary


def service_names():
    result = subprocess.run(["nix", "eval", "--impure", "--json", "--expr",
                             f"builtins.attrNames (import {NIX_FILE} {{}})"], check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


def root_path(service, *options):
    return subprocess.run(["nix", "eval", "--impure", "--raw", "-f", str(NIX_FILE), *options, service,
                           "--apply", "toString"], check=True, capture_output=True, text=True).stdout


def renamed():
    """Store names that platform/security-fixes changes."""
    expression = (f"let p = builtins.getFlake (toString {ROOT}/platform); in (import {ROOT}/platform/security-fixes "
                  "{ pkgs = p.inputs.nixpkgs.legacyPackages.x86_64-linux; }).renamed")
    result = subprocess.run(["nix", "eval", "--impure", "--json", "--expr", expression],
                            check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


def audit(service, args):
    """Build one root and run the existing offline closure audit on it."""
    # Some roots have several outputs: realise them, then scan the default one.
    subprocess.run(["nix", "build", "--impure", "-f", str(NIX_FILE), service,
                    "--out-link", str(args.output / "roots" / service)], check=True)
    root = root_path(service)
    rewrite = []
    before = root_path(service, *BEFORE_REWRITE)
    if before != root:
        subprocess.run(["nix", "build", "--impure", "-f", str(NIX_FILE), *BEFORE_REWRITE, service,
                        "--out-link", str(args.output / "roots" / f"{service}-before")], check=True)
        rewrite = ["--before-rewrite-root", before]
        for names in renamed():
            rewrite += ["--renamed", names["old"], names["new"]]
    directory = args.output / service
    code = subprocess.run([sys.executable, "-B", str(ROOT / "tools/closure-sbom-audit.py"),
                           "--tools", str(args.tools), "--closure", root,
                           "--db-archive", str(args.db_archive), "--db-sha256", args.db_sha256,
                           "--output", str(directory), *rewrite,
                           *(f"--unversioned={name}" for name in UNVERSIONED.get(service, ()))],
                          stdout=subprocess.DEVNULL).returncode
    if code not in (0, 1) or not (directory / "summary.json").is_file():
        raise RuntimeError(f"audit of {service} is incomplete")
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", type=Path, required=True, help="output of tools/closure-scanner.nix")
    parser.add_argument("--db-archive", type=Path, required=True)
    parser.add_argument("--db-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True, help="new private directory")
    parser.add_argument("--base", type=Path, help="checkout to compare with; fail only for what is new")
    parser.add_argument("services", nargs="*", help="default: every service")
    args = parser.parse_args()
    every = service_names()
    orphans = sorted({path.stem for path in EXCEPTIONS.glob("*.json")} - set(every))
    if orphans:
        print("exception files without a service: " + " ".join(orphans))
        return 2
    names = args.services or every
    today = datetime.datetime.now(datetime.timezone.utc).date()
    args.output = args.output.absolute()
    args.output.mkdir(mode=0o700)
    (args.output / "roots").mkdir()
    summary, failed, incomplete = {}, False, False
    for service in names:
        try:
            verdict = evaluate(service, audit(service, args), today)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                subprocess.SubprocessError) as error:
            print(f"{service}: INCOMPLETE ({type(error).__name__})", flush=True)
            incomplete = True
            continue
        summary[service] = verdict
        failed |= not verdict["passed"]
        print(describe(service, verdict), flush=True)
    (args.output / "services.json").write_text(json.dumps(summary, indent=2) + "\n")
    if incomplete:
        return 2
    if not failed or not args.base:
        return int(failed)
    try:
        before = scan_base(args.base.absolute(), [name for name in summary if not summary[name]["passed"]], args)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"base: INCOMPLETE ({type(error).__name__})", flush=True)
        return 2
    new = introduced(summary, before)
    for service, rows in new.items():
        for kind, advisory, _, package, version in rows:
            print(f"new in this change: {service}: {kind} {advisory} {package} {version}".rstrip())
    if not new:
        print("::warning::Blocking findings remain that the base has too; see the trunk scan.")
    return int(bool(new))


if __name__ == "__main__":
    sys.exit(main())
