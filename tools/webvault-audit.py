"""Scan the npm packages built into the Vaultwarden web vault. Used by tools/service-scan.py.

The web vault is static JavaScript without a runtime closure, so the inventory is
the pinned source's package-lock.json: every entry that is not dev-only, plus the
dev-only packages whose code the bundle contains. See docs/service-inventory.md for
what this over- and under-counts.
"""
import json
from pathlib import Path
import runpy
import tempfile
import urllib.parse

AUDIT = runpy.run_path(str(Path(__file__).resolve().parent / "closure-sbom-audit.py"))
require = AUDIT["require"]
# Listed as dev dependencies, yet found in the source maps of the built bundle:
# the webpack runtime and the Node module stand-ins that webpack.base.js names.
SHIPPED_DEV = ("path-browserify", "process", "url", "webpack")


def inventory(lock):
    """The (name, version) pairs to scan, from an npm lockfile."""
    require(lock["lockfileVersion"] == 3)
    packages = lock["packages"]
    pairs = set()
    for path, package in packages.items():
        # Workspaces and the links to them are the vault's own source.
        if "node_modules/" not in path or package.get("link"):
            continue
        # devOptional also covers optional dependencies of what ships, so it stays.
        if package.get("dev"):
            continue
        pairs.add((package.get("name") or path.rsplit("node_modules/", 1)[1], package["version"]))
    require(pairs)
    for name in SHIPPED_DEV:
        pairs.add((name, packages["node_modules/" + name]["version"]))
    require(all(isinstance(part, str) and part.strip() for pair in pairs for part in pair))
    return sorted(pairs)


def sbom(pairs):
    components = [{"type": "library", "bom-ref": f"{name}@{version}", "name": name, "version": version,
                   "purl": f"pkg:npm/{urllib.parse.quote(name)}@{urllib.parse.quote(version)}"}
                  for name, version in pairs]
    return {"bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1, "components": components}


def audit(source, store_path, args, directory):
    """Scan source's lockfile with the pinned Grype and database; write the receipts.

    store_path is the web vault that this source builds, so that evidence can match them."""
    lock, lock_sha256 = AUDIT["read_json"](source / "package-lock.json")
    pairs = inventory(lock)
    directory.mkdir(mode=0o700)
    (directory / "webvault.cdx.json").write_text(json.dumps(sbom(pairs), indent=2) + "\n")
    with tempfile.TemporaryDirectory(prefix=".scan-", dir=directory) as private:
        work = Path(private)
        tools = args.tools.resolve(strict=True)
        env = AUDIT["scanner_environment"](tools, work)
        AUDIT["import_database"](args, tools, env, work)
        report = work / "grype.json"
        AUDIT["run"]([tools / "bin/grype", "sbom:" + str(directory / "webvault.cdx.json"), "-o", "json"],
                     env, work, report, timeout=300)
        report.rename(directory / "grype.json")
    (directory / "summary.json").write_text(json.dumps(
        {"lockSha256": lock_sha256, "storePath": store_path, "packages": len(pairs), "databaseArchiveSha256": args.db_sha256},
        indent=2) + "\n")
    return directory


def findings(directory):
    """What the gate judges: the findings of one completed scan, and what was scanned."""
    summary, _ = AUDIT["read_json"](directory / "summary.json")
    report, _ = AUDIT["read_json"](directory / "grype.json")
    subject = {"closureRootId": summary["lockSha256"],
               "databaseArchiveSha256": summary["databaseArchiveSha256"], "storePath": summary["storePath"]}
    return {"closure": AUDIT["finding_index"](report)}, subject
