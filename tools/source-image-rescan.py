#!/usr/bin/env python3
"""Judge a source image against today's advisories from the SBOMs of its last build.

Reads the audit directory that tools/source-image-scan-ci left, scans its closure
and archive SBOMs with the given Grype database and applies the release gate with
the image's current exception file. Nothing is built. Writes services.json with
one verdict per scope, as the trunk issue lists them.
"""
import argparse
import datetime
import json
from pathlib import Path
import runpy
import sys
import tempfile

ROOT = Path(__file__).resolve().parent.parent
AUDIT = runpy.run_path(str(ROOT / "tools/closure-sbom-audit.py"))
GATE = runpy.run_path(str(ROOT / "tools/closure-release-gate.py"))
require = AUDIT["require"]
EXCEPTIONS = {"documenso": "platform/documenso/source/exceptions.json",
              "windmill": "platform/windmill/source/vulnerability-exceptions.json"}
SBOMS = {"closure": "closure.cdx.json", "archive": "archive.syft.json"}


def index(path):
    report, _ = AUDIT["read_json"](path)
    return AUDIT["finding_index"](report, archive=report["source"]["type"] == "image")


def per_scope(image, verdict):
    """The gate's two scopes as two verdicts with the shape of a service's."""
    result = {}
    for scope, rows in verdict["scopes"].items():
        stale = [row for row in verdict["stale"] if row["scope"] == scope]
        result[f"{image}-image-{scope}"] = {
            **verdict, "stale": stale, "scopes": {"closure": rows},
            "passed": not stale and not rows["unexceptedCount"]}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", choices=EXCEPTIONS)
    parser.add_argument("--tools", type=Path, required=True, help="output of tools/closure-scanner.nix")
    parser.add_argument("--db-archive", type=Path, required=True)
    parser.add_argument("--db-sha256", required=True)
    parser.add_argument("--audit", type=Path, required=True, help="audit directory of the image's last build")
    parser.add_argument("--output", type=Path, required=True, help="new private directory")
    parser.add_argument("--same-as-audit", action="store_true",
                        help="the database is the audit's: fail unless the SBOMs give its findings, and do not judge")
    args = parser.parse_args()
    args.output = args.output.absolute()
    args.output.mkdir(mode=0o700)
    audit = args.audit.absolute()
    indexed = {}
    with tempfile.TemporaryDirectory(prefix=".scan-", dir=args.output) as private:
        work = Path(private)
        tools = args.tools.resolve(strict=True)
        env = AUDIT["scanner_environment"](tools, work)
        AUDIT["import_database"](args, tools, env, work)
        for scope, name in SBOMS.items():
            report = args.output / f"{scope}.grype.json"
            AUDIT["run"]([tools / "bin/grype", "sbom:" + str(audit / name), "-o", "json"],
                         env, work, report, timeout=600)
            indexed[scope] = index(report)
    if args.same_as_audit:
        differs = False
        for scope in SBOMS:
            before = index(audit / f"{scope}.grype.json")
            for label, keys in (("only in the image", before.keys() - indexed[scope].keys()),
                                ("only in its SBOM", indexed[scope].keys() - before.keys())):
                for row in AUDIT["public_keys"](keys):
                    print(f"{scope}: {label}: {row['advisory']} {row['package']} {row['version']}")
                differs |= bool(keys)
        return 2 if differs else 0
    fixes, _ = AUDIT["read_json"](audit / "patched.json")
    summary, _ = AUDIT["read_json"](audit / "summary.json")
    verdict = GATE["judge_index"](
        indexed, {"closureRootId": summary["closure"]["rootId"], "databaseArchiveSha256": args.db_sha256},
        ROOT / EXCEPTIONS[args.image], datetime.datetime.now(datetime.timezone.utc).date(),
        GATE["proven_patched"](audit, fixes))
    verdicts = per_scope(args.image, verdict)
    (args.output / "services.json").write_text(json.dumps(verdicts, indent=2) + "\n")
    for name, item in verdicts.items():
        rows = item["scopes"]["closure"]
        print(f"{name}: {'pass' if item['passed'] else 'BLOCKED'} excepted={rows['excepted']}"
              f" unexcepted={rows['unexceptedCount']} stale={len(item['stale'])}")
        for row in rows["unexcepted"]:
            print(f"  unexcepted: {row['advisory']} {row['package']} {row['version']}")
    return int(not all(item["passed"] for item in verdicts.values()))


if __name__ == "__main__":
    # 1 means the gate or the comparison refused; anything that broke must differ from it.
    try:
        sys.exit(main())
    except Exception as error:
        print(f"Image rescan incomplete ({type(error).__name__}).", file=sys.stderr)
        sys.exit(2)
