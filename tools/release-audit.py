"""Audit a pinned website release and both Bun dependency graphs. Python 3.12+."""

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PARTS = ("web", "cms")
EXPECTED = {
    "web": {("node-pkg", "Node.js"): {"jose", "openid-client"}},
    "cms": {("node-pkg", "Node.js"): {"payload", "next"}},
    "source": {("bun", "web/bun.lock"): {"@sveltejs/kit", "svelte"},
               ("bun", "cms/bun.lock"): {"payload", "next"}},
}
LEVELS = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def pinned_scanner():
    nix = subprocess.run(["nix", "eval", "--offline", "--impure", "--raw", "--file",
                          ROOT / "tools/release-scanner.nix", "outPath"],
                         timeout=45, check=True, capture_output=True, text=True)
    scanner = (Path(nix.stdout) / "bin/trivy").resolve(strict=True)
    require(scanner.is_relative_to("/nix/store") and scanner.is_file(), "missing pinned scanner")
    return scanner


def database(cache, now):
    db = cache / "db"
    meta = json.loads((db / "metadata.json").read_bytes())
    updated = datetime.fromisoformat(meta["UpdatedAt"])
    require(meta["Version"] == 2 and timedelta() <= now - updated <= timedelta(hours=48),
            "database is stale, future-dated or unsupported")
    return {"updated": updated.isoformat(), "sha256": digest(db / "trivy.db")}


def unpack(archive, dest, part, pin):
    with archive.open("rb") as f:
        require(hashlib.file_digest(f, "sha256").hexdigest() == pin[part],
                "archive does not match pin")
        f.seek(0)
        with tarfile.open(fileobj=f, mode="r:gz") as tar:
            for item in tar:
                path = Path(item.name)
                require(not path.is_absolute() and ".." not in path.parts
                        and (item.isdir() or item.isfile()), "unsafe archive member")
                if item.isfile():
                    output = dest / path
                    output.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(item) as src, output.open("xb") as out:
                        shutil.copyfileobj(src, out)
                    # Trivy discovers embedded Go tools via the executable bit.
                    if item.mode & 0o111:
                        output.chmod(0o700)
    release = dest / "release.json"
    info = json.loads(release.read_bytes())
    runtime = info["runtime"]
    require(info["schemaVersion"] == 1 and info["revision"] == pin["revision"]
            and info["component"] == part and runtime["node"] == pin["node"]
            and (runtime["platform"], runtime["arch"], runtime["libc"]) == ("linux", "x64", "glibc"),
            "unexpected release manifest")
    files = {p.relative_to(dest).as_posix(): digest(p) for p in dest.rglob("*")
             if p.is_file() and p != release}
    require("bin/start" in files and files == info["files"], "packaged files do not match manifest")


def sources(repo, revision, dest):
    require(re.fullmatch("[0-9a-f]{40}", revision), "invalid revision")
    for part in PARTS:
        (dest / part).mkdir(parents=True)
        for name in ("bun.lock", "package.json"):
            blob = revision + ":" + part + "/" + name
            data = subprocess.run(["git", "--no-replace-objects", "-C", repo, "cat-file", "blob", blob],
                                  check=True, timeout=30, capture_output=True,
                                  env={"PATH": os.environ["PATH"], "GIT_NO_LAZY_FETCH": "1",
                                       "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_NOSYSTEM": "1"}).stdout
            (dest / part / name).write_bytes(data)


def verify_coverage(part, target, report):
    results = report["Results"]
    if part == "source":
        for name in PARTS:
            pkg = json.loads((target / name / "package.json").read_bytes())
            deps = set(pkg.get("dependencies", {})) | set(pkg.get("devDependencies", {}))
            scanned = {p["Name"] for r in results if r["Type"] == "bun"
                       and r["Target"] == name + "/bun.lock" for p in r.get("Packages", [])}
            require(deps and deps <= scanned, "missing direct Bun dependencies")
        return

    packages = {(p["Name"], p["Version"]) for r in results if r["Type"] == "node-pkg"
                for p in r.get("Packages", [])}
    go = {r["Target"] for r in results if r["Type"] == "gobinary"
          and any(p["Name"] == "stdlib" and p.get("Version") for p in r.get("Packages", []))}
    for path in target.rglob("*"):
        if not path.is_file():
            continue
        if path.name == "package.json" and "node_modules" in path.relative_to(target).parts:
            pkg = json.loads(path.read_bytes())
            if pkg.get("name") and pkg.get("version"):
                require((pkg["name"], pkg["version"]) in packages, "missing Node package")
        if path.stat().st_mode & 0o111 and b"\xff Go buildinf:" in path.read_bytes():
            require(path.relative_to(target).as_posix() in go, "missing Go executable")


def summarize(part, report):
    require(report["SchemaVersion"] == 2 and report["Trivy"]["Version"] == "0.77.0",
            "unsupported scanner or report version")
    found, packages = {}, set()
    missing = set(EXPECTED[part])
    for result in report["Results"]:
        key = result["Type"], result["Target"]
        rows = result.get("Packages", [])
        names = set()
        for row in rows:
            name, version = row["Name"], row.get("Version", "")
            require(name and (version or key[0] == "gobinary"), "invalid package")
            packages.add((key[0], name, version))
            names.add(name)
        if key in missing and EXPECTED[part][key] <= names:
            missing.remove(key)
        for vuln in result.get("Vulnerabilities", []):
            ident = vuln["VulnerabilityID"], vuln["PkgName"], vuln["InstalledVersion"]
            level = vuln["Severity"]
            require(all(ident) and level in LEVELS, "invalid finding")
            prior, fixed = found.get(ident, (level, False))
            found[ident] = (min(prior, level, key=LEVELS.index), fixed or bool(vuln.get("FixedVersion")))
    require(not missing, "incomplete package coverage")
    counts = {level: sum(sev == level for sev, _ in found.values()) for level in LEVELS}
    return {"packages": len(packages), "findings": counts,
            "fixable": sum(fixed for _, fixed in found.values()),
            "blocked": bool(counts["HIGH"] + counts["CRITICAL"])}


def scan(scanner, work, cache, part, output):
    mode = ["fs", "--include-dev-deps"] if part == "source" else ["rootfs"]
    cmd = [scanner, *mode, "--cache-dir", cache, "--skip-db-update", "--skip-java-db-update",
           "--skip-version-check", "--disable-telemetry", "--offline-scan", "--no-progress",
           "--scanners", "vuln", "--list-all-pkgs", "--format", "json", "--output", output, part]
    subprocess.run(cmd, cwd=work, timeout=180, check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env={"HOME": str(work), "PATH": os.defpath})
    report = json.loads(output.read_bytes())
    summary = summarize(part, report)
    verify_coverage(part, work / part, report)
    sbom = output.with_suffix(".cdx.json")
    subprocess.run([scanner, "convert", "--format", "cyclonedx", "--output", sbom, output],
                   cwd=work, timeout=90, check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env={"HOME": str(work), "PATH": os.defpath})
    inventory = json.loads(sbom.read_bytes())
    require(inventory["bomFormat"] == "CycloneDX" and inventory["components"], "empty SBOM")
    summary.update(reportSha256=digest(output), sbomSha256=digest(sbom))
    return summary


def audit(args):
    pin = json.loads((ROOT / "platform/website-release.json").read_bytes())
    scanner = pinned_scanner()
    require(not args.output.is_symlink(), "linked output")
    out = args.output.resolve()
    require(not out.is_relative_to(ROOT) and not out.is_relative_to(args.tfc_source.resolve()),
            "choose a private output outside both repositories")
    out.mkdir(mode=0o700)
    cache = args.cache.resolve(strict=True)
    meta = database(cache, datetime.now(timezone.utc))
    summary = {"revision": pin["revision"], "archives": {k: pin[k] for k in PARTS},
               "database": meta, "scanner": digest(scanner), "results": {}}
    with tempfile.TemporaryDirectory(dir=out) as temp:
        work = Path(temp)
        local = work / "cache"
        (local / "db").mkdir(parents=True)
        for name in ("metadata.json", "trivy.db"):
            shutil.copyfile(cache / "db" / name, local / "db" / name)
        require(meta == database(local, datetime.now(timezone.utc)), "database changed while copying")
        sources(args.tfc_source, pin["revision"], work / "source")
        for part in PARTS:
            unpack(getattr(args, part), work / part, part, pin)
        for part in EXPECTED:
            summary["results"][part] = scan(scanner, work, local, part, out / (part + ".json"))
        require(meta == database(local, datetime.now(timezone.utc)), "database changed during scan")
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary["results"], sort_keys=True))
    return int(any(item["blocked"] for item in summary["results"].values()))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("web", "cms", "tfc-source", "cache", "output"):
        parser.add_argument("--" + flag, type=Path, required=True)
    args = parser.parse_args()
    try:
        return audit(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError,
            subprocess.SubprocessError, tarfile.TarError):
        print("Audit incomplete. Check release inputs, database freshness, scanner and coverage.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
