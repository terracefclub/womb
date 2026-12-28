#!/usr/bin/env python3
"""Judge a completed closure audit against reviewed, expiring per-advisory exceptions.

The audit receipts stay raw. This reads them, checks their integrity with the audit
tool and reports whether every Critical or High finding has its own unexpired
exception. An entry that matches nothing, is expired or lasts too long fails the gate.
Image audits need both the closure and the archive scan; --closure-only judges a
closure that ships without an image, such as a NixOS service.
"""
import argparse
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
import runpy
import sys

audit = runpy.run_path(str(Path(__file__).resolve().parent / "closure-sbom-audit.py"))
require = audit["require"]
MAX_DAYS = 60
SCOPES = ("closure", "archive")
BLOCKING = ("CRITICAL", "HIGH")
ADVISORY = re.compile(r"CVE-[0-9]{4}-[0-9]{4,12}|GHSA(?:-[a-z0-9]{4}){3}|RUSTSEC-[0-9]{4}-[0-9]{4}")
FIELDS = {"advisory", "packageType", "package", "version", "severity", "scopes", "reason", "evidence", "expires"}


def text(value, minimum=1):
    require(isinstance(value, str) and value == value.strip() and len(value) >= minimum)
    return value


def load_exceptions(path, today):
    document, digest = audit["read_json"](path)
    require(isinstance(document, dict) and set(document) == {"schemaVersion", "exceptions"})
    require(type(document["schemaVersion"]) is int and document["schemaVersion"] == 1)
    require(isinstance(document["exceptions"], list))
    accepted = {}
    for entry in document["exceptions"]:
        require(isinstance(entry, dict) and set(entry) == FIELDS)
        require(ADVISORY.fullmatch(text(entry["advisory"])))
        key = tuple(text(entry[field]) for field in ("advisory", "packageType", "package", "version"))
        severity = entry["severity"]
        require(severity in BLOCKING)
        scopes = entry["scopes"]
        require(isinstance(scopes, list) and scopes and len(set(scopes)) == len(scopes)
                and all(scope in SCOPES for scope in scopes))
        text(entry["reason"], 40)
        require(isinstance(entry["evidence"], list) and entry["evidence"])
        for item in entry["evidence"]:
            text(item, 8)
        expires = date.fromisoformat(text(entry["expires"]))
        require(expires <= today + timedelta(days=MAX_DAYS))
        for scope in scopes:
            require((scope, key) not in accepted)
            accepted[scope, key] = expires, severity
    return accepted, digest


def proven_patched(directory, fixes):
    """Closure findings that this audit's own store paths show to be fixed.

    A fix names a package, its version, the advisories and the patched store paths.
    It applies when the rewritten closure holds that version only as those paths.
    """
    summary, _ = audit["read_json"](directory / "summary.json")
    if "rewrite" not in summary["closure"]:
        return set()
    # audited_findings has already replayed the rewrite against these records.
    records, _ = audit["read_json"](directory / "closure.rewritten.paths.json")
    proven = set()
    for fix in fixes:
        name = f"{text(fix['package'])}-{text(fix['version'])}"
        held = {path for path in records
                if Path(path).name[33:] == name or Path(path).name[33:].startswith(name + "-")}
        if held and held <= set(fix["paths"]):
            proven |= {(advisory, "nix", fix["package"], fix["version"]) for advisory in fix["advisories"]}
    return proven


def judge_index(indexed, subject, exceptions, today, patched=frozenset()):
    """Judge findings by scope, as finding_index returns them, against one exception file."""
    accepted, digest = load_exceptions(exceptions, today)
    public = audit["public_keys"]
    result, used = {}, set()
    for scope, findings in indexed.items():
        unexcepted, excepted, expired, fixed = [], [], [], []
        for key, (severity, _) in findings.items():
            if severity not in BLOCKING:
                continue
            # Only a closure's store paths are evidence, never an image archive's.
            if scope == "closure" and key in patched:
                fixed.append(key)
                continue
            expires, reviewed = accepted.get((scope, key), (None, None))
            if expires is None:
                unexcepted.append(key)
                continue
            used.add((scope, key))
            # A finding rated worse than what was reviewed needs a new review.
            if reviewed != "CRITICAL" and severity == "CRITICAL":
                unexcepted.append(key)
                continue
            (excepted if today < expires else expired).append(key)
        result[scope] = {
            **audit["finding_totals"](findings.values()),
            "excepted": len(excepted),
            "patched": public(fixed),
            "expired": public(expired),
            "unexceptedCount": len(unexcepted) + len(expired),
            "unexcepted": public(unexcepted),
        }
    stale = [{"scope": scope, "advisory": key[0], "package": key[2], "version": key[3]}
             for scope, key in sorted(accepted.keys() - used)]
    passed = not stale and not any(row["unexceptedCount"] for row in result.values())
    return {"passed": passed, "subject": subject, "evaluated": today.isoformat(), "exceptionsSha256": digest,
            "stale": stale, "scopes": result}


def judge(directory, exceptions, today, closure_only=False, fixes=()):
    _, indexed, _ = audit["audited_findings"](directory)
    require(set(indexed) == ({"closure"} if closure_only else set(SCOPES)))
    summary, _ = audit["read_json"](directory / "summary.json")
    subject = {"closureRootId": summary["closure"]["rootId"],
               "databaseArchiveSha256": summary["databaseArchiveSha256"]}
    if not closure_only:
        subject["archiveSha256"] = summary["archive"]["archiveSha256"]
    return judge_index(indexed, subject, exceptions, today, proven_patched(directory, fixes))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--exceptions", type=Path, required=True)
    parser.add_argument("--closure-only", action="store_true", help="the audit has no image archive")
    parser.add_argument("--patched", type=Path, help="patched builds whose store paths prove their advisories fixed")
    args = parser.parse_args(argv)
    try:
        fixes = audit["read_json"](args.patched)[0] if args.patched else []
        verdict = judge(args.audit, args.exceptions, datetime.now(timezone.utc).date(), args.closure_only, fixes)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        print("Release gate incomplete; check the audit receipts and the exception file.", file=sys.stderr)
        return 2
    print(json.dumps(verdict, indent=2))
    return int(not verdict["passed"])


if __name__ == "__main__":
    sys.exit(main())
