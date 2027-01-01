#!/usr/bin/env python3
"""Scan pinned lock files that no closure scan reads, and apply the release gate.

A target is a lock file in this checkout, the website lock files at the pinned
release revisions, or a lock inside a patched source tree that Nix only has to
unpack. Nothing is compiled. Each target is judged like a service closure, against
platform/lock-exceptions/<target>.json when that file exists. A lock names more
than what ships (development and optional dependencies), so it over-counts.
See docs/service-inventory.md.
"""
import argparse
import datetime
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys
import tempfile
import tomllib
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
AUDIT = runpy.run_path(str(ROOT / "tools/closure-sbom-audit.py"))
GATE = runpy.run_path(str(ROOT / "tools/closure-release-gate.py"))
require = AUDIT["require"]
EXCEPTIONS = ROOT / "platform/lock-exceptions"
LOCAL = {"infra-cloud": "infra/cloud/bun.lock", "womb-tooling": "bun.lock", "womb-python": "uv.lock"}
SCRIPT_LOCKS = "windmill/**/*.lock"
WEBSITE = "https://raw.githubusercontent.com/terracefclub/tfc-website/{}/{}/bun.lock"
RELEASES = {"": "platform/website-release.json", "-prod": "platform/website-release-prod.json"}
# The patched sources a recipe builds from, and the lock files in them.
SOURCES = {"windmill": ("platform/windmill/source", {"frontend": "frontend/package-lock.json",
                                                    "backend": "backend/Cargo.lock"})}


def bun(text):
    """bun.lock is JSON with trailing commas; each package starts with name@version."""
    lock = json.loads(re.sub(r",(\s*[}\]])", r"\1", text))
    pairs = set()
    for entry in lock["packages"].values():
        name, _, version = entry[0].rpartition("@")
        require(name and version)
        if not version.startswith(("workspace:", "file:", "link:")):
            pairs.add(("npm", name, version))
    return pairs


def npm(text):
    pairs = set()
    for path, package in json.loads(text)["packages"].items():
        # Development entries too: a bundler ships some of them, such as @sveltejs/kit.
        if "node_modules/" in path and not package.get("link"):
            pairs.add(("npm", package.get("name") or path.rsplit("node_modules/", 1)[1], package["version"]))
    return pairs


def cargo(text):
    # Every crate: the patches turn some third-party ones into vendored path crates.
    return {("cargo", item["name"], item["version"]) for item in tomllib.loads(text)["package"]}


def uv(text):
    # The project itself is the editable or virtual entry.
    return {("pypi", item["name"], item["version"]) for item in tomllib.loads(text)["package"]
            if "version" in item and not {"virtual", "editable"} & item.get("source", {}).keys()}


def scripts(text):
    """Windmill's script locks: pip requirements, or only a header when a script needs nothing."""
    pairs = set()
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            name, separator, version = line.partition("==")
            require(separator)
            pairs.add(("pypi", name, version.split(";")[0].strip()))
    return pairs


def parse(name, text):
    parser = {"bun.lock": bun, "package-lock.json": npm, "Cargo.lock": cargo, "uv.lock": uv}.get(Path(name).name, scripts)
    pairs = parser(text)
    require(pairs and all(part.strip() for pair in pairs for part in pair))
    return sorted(pairs)


def sbom(pairs):
    components = []
    for kind, name, version in pairs:
        purl = f"pkg:{kind}/{urllib.parse.quote(name)}@{urllib.parse.quote(version)}"
        components.append({"type": "library", "bom-ref": purl, "name": name, "version": version, "purl": purl})
    return {"bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1, "components": components}


def fetch(url):
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read(32 * 1024 * 1024).decode()


def patched_source(recipe):
    return Path(subprocess.run(["nix", "build", "--impure", "--no-link", "--print-out-paths", "-f",
                                str(ROOT / recipe), "src"], check=True, capture_output=True,
                               text=True).stdout.strip())


def targets():
    """Every target by name, each a function that gives its lock file's name and text."""
    result = {name: (lambda path=path: (path, (ROOT / path).read_text())) for name, path in LOCAL.items()}
    # What the workspace's own scripts install when they run.
    result["windmill-scripts"] = lambda: (SCRIPT_LOCKS, "\n".join(
        path.read_text() for path in sorted((ROOT / "windmill").rglob("*.lock"))))
    seen = set()
    for suffix, release in RELEASES.items():
        revision = json.loads((ROOT / release).read_text())["revision"]
        require(re.fullmatch(r"[0-9a-f]{40}", revision))
        if revision not in seen:
            seen.add(revision)
            for part in ("web", "cms"):
                result[f"website-{part}{suffix}"] = (
                    lambda url=WEBSITE.format(revision, part): ("bun.lock", fetch(url)))
    for source, (recipe, locks) in SOURCES.items():
        for part, path in locks.items():
            result[f"{source}-{part}-lock"] = (
                lambda recipe=recipe, path=path: (path, (patched_source(recipe) / path).read_text()))
    return result


def scan(name, load, args, today):
    lock_name, text = load()
    pairs = parse(lock_name, text)
    directory = args.output / name
    directory.mkdir(mode=0o700)
    (directory / "lock.cdx.json").write_text(json.dumps(sbom(pairs), indent=2) + "\n")
    with tempfile.TemporaryDirectory(prefix=".scan-", dir=directory) as private:
        work = Path(private)
        tools = args.tools.resolve(strict=True)
        env = AUDIT["scanner_environment"](tools, work)
        AUDIT["import_database"](args, tools, env, work)
        report = work / "grype.json"
        AUDIT["run"]([tools / "bin/grype", "sbom:" + str(directory / "lock.cdx.json"), "-o", "json"],
                     env, work, report, timeout=600)
        report.rename(directory / "grype.json")
    raw, _ = AUDIT["read_json"](directory / "grype.json")
    exceptions = EXCEPTIONS / f"{name}.json"
    if not exceptions.exists():
        exceptions = args.output / "no-exceptions.json"
        exceptions.write_text('{"schemaVersion": 1, "exceptions": []}\n')
    return GATE["judge_index"]({"closure": AUDIT["finding_index"](raw)}, {"lock": lock_name, "packages": len(pairs)},
                               exceptions, today)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tools", type=Path, required=True, help="output of tools/closure-scanner.nix")
    parser.add_argument("--db-archive", type=Path, required=True)
    parser.add_argument("--db-sha256", required=True)
    parser.add_argument("--output", type=Path, required=True, help="new private directory")
    parser.add_argument("targets", nargs="*", help="default: every target")
    args = parser.parse_args()
    every = targets()
    # The production website has its own targets only while its revision differs.
    orphans = sorted({path.stem for path in EXCEPTIONS.glob("*.json")}
                     - set(every) - {"website-web-prod", "website-cms-prod"})
    if orphans:
        print("exception files without a lock target: " + " ".join(orphans))
        return 2
    today = datetime.datetime.now(datetime.timezone.utc).date()
    args.output = args.output.absolute()
    args.output.mkdir(mode=0o700)
    args.db_dir = args.output / ".scan-db"
    summary, incomplete = {}, False
    for name in args.targets or every:
        try:
            verdict = scan(name, every[name], args, today)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as error:
            print(f"{name}: INCOMPLETE ({type(error).__name__})", flush=True)
            incomplete = True
            continue
        summary[name] = verdict
        result = verdict["scopes"]["closure"]
        print(f"{name}: {'pass' if verdict['passed'] else 'BLOCKED'} packages={verdict['subject']['packages']}"
              f" unexcepted={result['unexceptedCount']} stale={len(verdict['stale'])}", flush=True)
        for row in result["unexcepted"]:
            print(f"  unexcepted: {row['advisory']} {row['package']} {row['version']}")
        for row in verdict["stale"]:
            print(f"  stale: {row['advisory']} {row['package']} {row['version']}")
    (args.output / "services.json").write_text(json.dumps(summary, indent=2) + "\n")
    return 2 if incomplete else int(not all(verdict["passed"] for verdict in summary.values()))


if __name__ == "__main__":
    sys.exit(main())
