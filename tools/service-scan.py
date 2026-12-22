#!/usr/bin/env python3
"""Scan every deployed service closure with Grype and apply the vulnerability gate.

The gate fails on any finding with a listed fix, and on any Critical or High
finding, unless platform/vulnerability-exceptions.json names that service,
advisory and package with an unexpired date.
"""
import argparse
import datetime
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
NIX_FILE = ROOT / "tools/service-closures.nix"
EXCEPTIONS = ROOT / "platform/vulnerability-exceptions.json"
MAX_DAYS = 60
SERIOUS = ("CRITICAL", "HIGH")
# Versionless local wrappers, hooks and model data: no advisory can name them.
UNVERSIONED = {
    "podman": ["podman-helper-binary-wrapper"],
    "frigate": ["coco_91cl_bkgr.txt", "expand-response-params", "ssdlite_mobiledet_coco_qat_postprocess.tflite",
                "ssdlite_mobiledet_coco_qat_postprocess_edgetpu.tflite", "strip.sh"],
}
FIELDS = {"service", "id", "package", "version", "reason", "owner", "expires"}


def load_exceptions(path, today):
    """Return the set of accepted (service, id, package, version) keys."""
    document = json.loads(path.read_text())
    if document.get("schemaVersion") != 1 or not isinstance(document.get("exceptions"), list):
        raise ValueError("unsupported exception file")
    accepted = set()
    for entry in document["exceptions"]:
        if set(entry) != FIELDS or not all(isinstance(v, str) and v.strip() for v in entry.values()):
            raise ValueError("an exception needs exactly: " + ", ".join(sorted(FIELDS)))
        if "*" in "".join(entry[k] for k in ("service", "id", "package", "version")):
            raise ValueError("blanket exceptions are not allowed")
        expires = datetime.date.fromisoformat(entry["expires"])
        if (expires - today).days > MAX_DAYS:
            raise ValueError(f"{entry['id']}: expiry is more than {MAX_DAYS} days away")
        if expires >= today:
            accepted.add((entry["service"], entry["id"], entry["package"], entry["version"]))
    return accepted


def findings(report):
    """Unique (id, package, version) -> {severity, fix} from a Grype report."""
    if report.get("ignoredMatches") not in (None, []):
        raise ValueError("the report has suppressed matches")
    order = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "NEGLIGIBLE", "UNKNOWN")
    unique = {}
    for match in report["matches"]:
        vulnerability, artifact = match["vulnerability"], match["artifact"]
        key = vulnerability["id"], artifact["name"], artifact["version"]
        entry = unique.setdefault(key, {"severity": "UNKNOWN", "fix": []})
        entry["severity"] = min(entry["severity"], vulnerability["severity"].upper(), key=order.index)
        entry["fix"] = sorted(set(entry["fix"]) | set(vulnerability.get("fix", {}).get("versions") or []))
    return unique


def evaluate(service, report, accepted):
    counts = {"total": 0, "serious": 0, "fixable": 0, "excepted": 0}
    failing = []
    for (advisory, package, version), entry in sorted(findings(report).items()):
        serious = entry["severity"] in SERIOUS
        counts["total"] += 1
        counts["serious"] += serious
        counts["fixable"] += bool(entry["fix"])
        if not (serious or entry["fix"]):
            continue
        if (service, advisory, package, version) in accepted:
            counts["excepted"] += 1
        else:
            failing.append({"id": advisory, "package": package, "version": version, **entry})
    return counts, failing


def service_names():
    result = subprocess.run(["nix", "eval", "--impure", "--json", "-f", str(NIX_FILE),
                             "--apply", "builtins.attrNames"], check=True, capture_output=True, text=True)
    return json.loads(result.stdout)


def audit(service, args):
    """Build one root and run the existing offline closure audit on it."""
    # Some roots have several outputs: realise them, then scan the default one.
    subprocess.run(["nix", "build", "--impure", "-f", str(NIX_FILE), service,
                    "--out-link", str(args.output / "roots" / service)], check=True)
    root = subprocess.run(["nix", "eval", "--impure", "--raw", "-f", str(NIX_FILE), service,
                           "--apply", "toString"], check=True, capture_output=True, text=True).stdout
    directory = args.output / service
    code = subprocess.run([sys.executable, "-B", str(ROOT / "tools/closure-sbom-audit.py"),
                           "--tools", str(args.tools), "--closure", root,
                           "--db-archive", str(args.db_archive), "--db-sha256", args.db_sha256,
                           "--output", str(directory),
                           *(f"--unversioned={name}" for name in UNVERSIONED.get(service, ()))],
                          stdout=subprocess.DEVNULL).returncode
    if code not in (0, 1) or not (directory / "summary.json").is_file():
        raise RuntimeError(f"audit of {service} is incomplete")
    return json.loads((directory / "closure.grype.json").read_text())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", type=Path, required=True, help="output of tools/closure-scanner.nix")
    parser.add_argument("--db-archive", type=Path, required=True)
    parser.add_argument("--db-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True, help="new private directory")
    parser.add_argument("services", nargs="*", help="default: every service")
    args = parser.parse_args()
    accepted = load_exceptions(EXCEPTIONS, datetime.date.today())
    names = args.services or service_names()
    args.output = args.output.absolute()
    args.output.mkdir(mode=0o700)
    (args.output / "roots").mkdir()
    summary, failed, incomplete = {}, False, False
    for service in names:
        try:
            counts, failing = evaluate(service, audit(service, args), accepted)
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"{service}: INCOMPLETE ({type(error).__name__})", flush=True)
            incomplete = True
            continue
        summary[service] = {**counts, "failing": failing}
        failed |= bool(failing)
        print(f"{service}: " + " ".join(f"{k}={v}" for k, v in counts.items())
              + f" failing={len(failing)}", flush=True)
    (args.output / "services.json").write_text(json.dumps(summary, indent=2) + "\n")
    return 2 if incomplete else int(failed)


if __name__ == "__main__":
    sys.exit(main())
