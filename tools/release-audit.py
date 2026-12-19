"""Audit the pinned website and source graphs or service image archives. Python 3.12+."""

import argparse
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
PARTS = ("web", "cms")
EXPECTED = {
    "web": {("node-pkg", "Node.js"): {"jose", "openid-client"}},
    "cms": {("node-pkg", "Node.js"): {"payload", "next"}},
    "source": {("bun", "web/bun.lock"): {"@sveltejs/kit", "svelte"},
               ("bun", "cms/bun.lock"): {"payload", "next"}},
}
IMAGES = {"documenso": ("documenso/image.json", "sha256"),
          "windmill": ("windmill/release.json", "archiveHash")}
LEVELS = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
WINDMILL_FILES = ("backend/Cargo.lock", "backend/Cargo.toml",
                  "frontend/package-lock.json", "frontend/package.json")
WINDMILL_FILE_LIMIT = 64 * 1024 * 1024


def bounded_file(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit, "invalid input file")
        data = f.read(limit + 1)
        require(len(data) == info.st_size, "input changed")
        return data


def windmill_sources(source, manifest, manifest_hash, version, revision, candidate, dest):
    require(re.fullmatch(r"[0-9a-f]{64}", manifest_hash) and
            re.fullmatch(r"[0-9a-f]{40}", revision) and
            re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", version), "invalid source binding")
    pin = json.loads((ROOT / "platform/windmill/release.json").read_bytes())
    require(candidate or version == "v" + pin["version"], "source version differs from pin")
    raw = bounded_file(manifest, 1024 * 1024)
    require(hashlib.sha256(raw).hexdigest() == manifest_hash, "manifest digest mismatch")
    entry = json.loads(raw)[version]
    require(entry["commit"] == revision, "revision mismatch")
    hashes = {}
    for name in WINDMILL_FILES:
        record = entry["files"][name]
        path = source / name
        require(not any(p.is_symlink() for p in (source, path.parent, path)), "linked source")
        data = bounded_file(path, WINDMILL_FILE_LIMIT)
        sha = hashlib.sha256(data).hexdigest()
        blob = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        require(type(record["bytes"]) is int and record["bytes"] == len(data)
                and record["sha256"] == sha and record["gitBlob"] == blob, "source blob mismatch")
        output = dest / name
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(data)
        hashes[name] = sha
    return {"version": version, "revision": revision, "binding": "candidate" if candidate else "pinned-version",
            "manifestSha256": manifest_hash, "files": hashes}


def windmill_coverage(target, report):
    cargo = tomllib.loads((target / "backend/Cargo.lock").read_text())["package"]
    require(isinstance(cargo, list) and cargo, "invalid Cargo lock")
    require(all(isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"]
                and isinstance(p.get("version"), str) and p["version"]
                and ("source" not in p or isinstance(p["source"], str) and p["source"]) for p in cargo),
            "invalid Cargo package")
    cargo_pairs = {(p["name"], p["version"]) for p in cargo}
    # Trivy reports Cargo identities by name and version without the source.
    require(len(cargo_pairs) == len(cargo), "ambiguous Cargo package source")
    cargo_names = {name for name, _ in cargo_pairs}
    for package in cargo:
        deps = package.get("dependencies", [])
        require(isinstance(deps, list), "invalid Cargo dependencies")
        for dep in deps:
            require(isinstance(dep, str), "invalid Cargo dependency")
            parts = dep.split()
            require(parts and parts[0] in cargo_names and
                    (len(parts) == 1 or (parts[0], parts[1]) in cargo_pairs),
                    "incomplete Cargo lock graph")
    tomllib.loads((target / "backend/Cargo.toml").read_text())
    npm = json.loads((target / "frontend/package-lock.json").read_bytes())
    json.loads((target / "frontend/package.json").read_bytes())
    require(npm["lockfileVersion"] in (2, 3) and isinstance(npm["packages"], dict), "unsupported npm lock")
    expected_cargo = {(p["name"], p["version"]) for p in cargo if p.get("source")}
    expected_npm = set()
    for path, package in npm["packages"].items():
        if not path or package.get("link"):
            continue
        require("node_modules/" in path and package.get("version"), "unsupported npm package")
        name = package.get("name") or path.rsplit("node_modules/", 1)[1]
        expected_npm.add((name, package["version"]))
    require(expected_cargo and expected_npm, "empty source lock")
    coverage = {}
    for kind, filename, expected in (("cargo", "backend/Cargo.lock", expected_cargo),
                                     ("npm", "frontend/package-lock.json", expected_npm)):
        rows = [r for r in report["Results"] if r["Type"] == kind
                and r["Target"] in (filename, "windmill-source/" + filename)]
        actual = {(p["Name"], p["Version"]) for r in rows for p in r.get("Packages", [])}
        omitted = sorted(expected - actual)
        coverage[kind] = {"expected": len(expected), "covered": len(expected & actual),
                          "omitted": [{"name": n, "version": v} for n, v in omitted]}
    return coverage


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


def image_input(part, archive, work):
    relative, key = IMAGES[part]
    pin = json.loads((ROOT / "platform" / relative).read_bytes())
    expected = base64.b64decode(pin[key].removeprefix("sha256-"), validate=True)
    require(pin[key].startswith("sha256-") and len(expected) == 32, "invalid archive pin")
    private = work / (part + ".tar")
    fd = os.open(archive, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= 10 * 2**30,
                "expected a regular service archive up to 10 GiB")
        require(shutil.disk_usage(work).free >= info.st_size + 2**30, "insufficient scratch space")
        remaining = info.st_size
        with private.open("xb") as dest:
            while remaining:
                block = source.read(min(remaining, 1024 * 1024))
                require(block, "truncated service archive")
                dest.write(block)
                remaining -= len(block)
            require(not source.read(1), "growing service archive")
    require(digest(private) == expected.hex(), "service image archive does not match pin")
    return {"tag": pin["imageName"] + ":" + pin["version"], "sha256": expected.hex(),
            "digest": pin["imageDigest"]}


def verify_image(part, report, tag):
    meta = report["Metadata"]
    config = meta["ImageConfig"]
    require(report["ArtifactType"] == "container_image" and meta["RepoTags"] == [tag]
            and (config["os"], config["architecture"]) == ("linux", "amd64")
            and re.fullmatch(r"sha256:[0-9a-f]{64}", meta["ImageID"])
            and meta["DiffIDs"] and meta["DiffIDs"] == config["rootfs"]["diff_ids"]
            and len(meta["Layers"]) == len(meta["DiffIDs"]), "unexpected image or layers")
    results = report["Results"]
    require(any(r["Class"] == "os-pkgs" and r["Type"] == meta["OS"]["Family"]
                and r.get("Packages") for r in results), "missing OS coverage")
    names = {p["Name"] for r in results if r["Type"] == "node-pkg" for p in r.get("Packages", [])}
    if part == "documenso":
        paths = {(p["Name"], p.get("FilePath")) for r in results if r["Type"] == "node-pkg"
                 for p in r.get("Packages", [])}
        for name in ("signing", "auth"):
            require(("@documenso/" + name, "app/packages/" + name + "/package.json") in paths,
                    "missing document service coverage")
    else:
        require({"windmill-cli", "windmill-client"} <= names, "missing workflow tools coverage")
        # Rust metadata for other utilities in this image cannot stand in for the server.
        return any(r["Type"] == "rustbinary" and Path(r["Target"]).name == "windmill"
                   and r.get("Packages") for r in results)
    return True


def check_report_version(report):
    require(report["SchemaVersion"] == 2 and report["Trivy"]["Version"] == "0.77.0",
            "unsupported scanner or report version")


def summarize(part, report):
    check_report_version(report)
    found, packages = {}, set()
    classes = {"os-pkgs": "os", "lang-pkgs": "language"}
    missing = set(EXPECTED.get(part, {}))
    require(part in EXPECTED or part in IMAGES or part == "windmill-source", "unexpected scope")
    for result in report["Results"]:
        key = result["Type"], result["Target"]
        rows = result.get("Packages", [])
        names = set()
        for row in rows:
            name, version = row["Name"], row.get("Version", "")
            require(name and (version or key[0] in ("gobinary", "rustbinary")), "invalid package")
            packages.add((key[0], name, version))
            names.add(name)
        if key in missing and EXPECTED[part][key] <= names:
            missing.remove(key)
        for vuln in result.get("Vulnerabilities", []):
            ident = vuln["VulnerabilityID"], vuln["PkgName"], vuln["InstalledVersion"]
            level = vuln["Severity"]
            require(all(isinstance(v, str) and v.strip() for v in ident) and level in LEVELS,
                    "invalid finding")
            fix = vuln.get("FixedVersion", "")
            require(isinstance(fix, str), "invalid fix version")
            family = classes.get(result.get("Class"), "unknown")
            prior, fixed, origin = found.get(ident, (level, False, family))
            found[ident] = (min(prior, level, key=LEVELS.index), fixed or bool(fix.strip()),
                            family if family == origin else "mixed")
    require(not missing, "incomplete package coverage")
    counts = dict.fromkeys(LEVELS, 0)
    triage = {}
    for severity, fixed, family in found.values():
        counts[severity] += 1
        group = triage.setdefault(family, {"total": 0, "fixable": 0, "highOrCritical": 0,
                                           "fixableHighOrCritical": 0})
        severe = severity in ("HIGH", "CRITICAL")
        group["total"] += 1
        group["fixable"] += int(fixed)
        group["highOrCritical"] += int(severe)
        group["fixableHighOrCritical"] += int(severe and fixed)
    return {"packages": len(packages), "findings": counts, "byPackageClass": triage,
            "fixableHighOrCritical": sum(row["fixableHighOrCritical"] for row in triage.values()),
            "fixable": sum(row["fixable"] for row in triage.values()),
            "blocked": bool(counts["HIGH"] + counts["CRITICAL"])}


def scan_report(scanner, work, cache, part, output, image=None):
    mode = ["fs", "--include-dev-deps"] if part in ("source", "windmill-source", "windmill-cargo-lock") else ["rootfs"]
    target = [part]
    if image:
        mode = ["image", "--parallel", "2", "--timeout", "12m"]
        target = ["--input", part + ".tar"]
    cmd = [scanner, *mode, "--cache-dir", cache, "--skip-db-update", "--skip-java-db-update",
           "--skip-version-check", "--disable-telemetry", "--offline-scan", "--no-progress",
           "--scanners", "vuln", "--list-all-pkgs", "--format", "json", "--output", output, *target]
    subprocess.run(cmd, cwd=work, timeout=735 if image else 180, check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env={"HOME": str(work), "PATH": os.defpath})
    return json.loads(output.read_bytes())


def scan_inventory(scanner, work, output):
    sbom = output.with_suffix(".cdx.json")
    subprocess.run([scanner, "convert", "--format", "cyclonedx", "--output", sbom, output],
                   cwd=work, timeout=90, check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env={"HOME": str(work), "PATH": os.defpath})
    inventory = json.loads(sbom.read_bytes())
    require(inventory["bomFormat"] == "CycloneDX" and inventory["components"], "empty SBOM")
    return {"reportSha256": digest(output), "sbomSha256": digest(sbom)}


def scan(scanner, work, cache, part, output, image=None):
    report = scan_report(scanner, work, cache, part, output, image)
    summary = summarize(part, report)
    if image:
        if not verify_image(part, report, image["tag"]):
            summary["coverageGap"] = "missing Windmill server Rust dependency metadata"
            summary["blocked"] = True
        summary["imageID"] = report["Metadata"]["ImageID"]
    else:
        verify_coverage(part, work / part, report)
    summary.update(scan_inventory(scanner, work, output))
    return summary


def bound_cargo_lock(target, binding):
    cargo_lock = bounded_file(target / "backend/Cargo.lock", WINDMILL_FILE_LIMIT)
    for name in WINDMILL_FILES:
        data = cargo_lock if name == "backend/Cargo.lock" else bounded_file(target / name, WINDMILL_FILE_LIMIT)
        require(hashlib.sha256(data).hexdigest() == binding["files"][name], "verified Windmill source changed")
    return cargo_lock


def merge_windmill_cargo(report, supplemental, cargo_lock):
    check_report_version(supplemental)
    row, = supplemental["Results"]
    require(row["Type"] == "cargo" and row["Target"] in ("Cargo.lock", "windmill-cargo-lock/Cargo.lock"),
            "unexpected supplemental Cargo scope")
    locked = {(p["name"], p["version"]) for p in tomllib.loads(cargo_lock.decode())["package"]}
    rows = row.get("Packages", [])
    packages = {(p["Name"], p["Version"]) for p in rows}
    require(len(packages) == len(rows) and packages <= locked,
            "unexpected supplemental Cargo package")
    require(all((v["PkgName"], v["InstalledVersion"]) in packages for v in row.get("Vulnerabilities", [])),
            "supplemental finding does not match inventory")
    return {**report, "Results": [*report["Results"], {**row, "Target": "backend/Cargo.lock"}]}


def scan_windmill(scanner, work, cache, output, binding, database_snapshot):
    source = work / "windmill-source"
    cargo_lock = bound_cargo_lock(source, binding)
    report = scan_report(scanner, work, cache, "windmill-source", output)
    summary = summarize("windmill-source", report)
    coverage = windmill_coverage(source, report)
    evidence = scan_inventory(scanner, work, output)
    if coverage["cargo"]["omitted"]:
        # Trivy 0.77.0 prunes Cargo's build dependencies when Cargo.toml is
        # adjacent. Rescan the already verified lock bytes without that step.
        require(database_snapshot == database(cache, datetime.now(timezone.utc)),
                "database changed before supplemental scan")
        lock = work / "windmill-cargo-lock" / "Cargo.lock"
        lock.parent.mkdir()
        lock.write_bytes(cargo_lock)
        extra = output.with_name("windmill-cargo-lock.json")
        supplemental = scan_report(scanner, work, cache, "windmill-cargo-lock", extra)
        evidence["supplementalCargo"] = {
            "lockSha256": binding["files"]["backend/Cargo.lock"],
            "database": database_snapshot,
            **scan_inventory(scanner, work, extra),
        }
        require(bounded_file(lock, WINDMILL_FILE_LIMIT) == cargo_lock, "supplemental Cargo lock changed")
        combined = merge_windmill_cargo(report, supplemental, cargo_lock)
        summary = summarize("windmill-source", combined)
        coverage = windmill_coverage(source, combined)
    bound_cargo_lock(source, binding)
    summary.update(evidence, coverage=coverage)
    if any(item["omitted"] for item in coverage.values()):
        summary["coverageGap"] = "incomplete Windmill source lock coverage"
        summary["blocked"] = True
    return summary


def audit(args):
    scanner = pinned_scanner()
    require(not args.output.is_symlink(), "linked output")
    out = args.output.resolve()
    require(not out.is_relative_to(ROOT) and (not args.tfc_source or not out.is_relative_to(args.tfc_source.resolve()))
            and (not args.windmill_source or not out.is_relative_to(args.windmill_source.resolve())),
            "choose a private output outside both repositories")
    out.mkdir(mode=0o700)
    if args.documenso:
        require(shutil.disk_usage(out).free >= 15 * 2**30, "insufficient image audit space")
    cache = args.cache.resolve(strict=True)
    meta = database(cache, datetime.now(timezone.utc))
    summary = {"database": meta, "scanner": digest(scanner), "results": {}}
    with tempfile.TemporaryDirectory(dir=out) as temp:
        work = Path(temp)
        local = work / "cache"
        (local / "db").mkdir(parents=True)
        for name in ("metadata.json", "trivy.db"):
            shutil.copyfile(cache / "db" / name, local / "db" / name)
        require(meta == database(local, datetime.now(timezone.utc)), "database changed while copying")
        if args.windmill_source:
            summary["windmillSource"] = windmill_sources(
                args.windmill_source, args.windmill_manifest, args.windmill_manifest_sha256,
                args.windmill_source_version, args.windmill_revision, args.windmill_candidate,
                work / "windmill-source")
            summary["results"]["windmill-source"] = scan_windmill(
                scanner, work, local, out / "windmill-source.json", summary["windmillSource"], meta)
        elif args.documenso:
            summary["images"] = {}
            for part in IMAGES:
                image = image_input(part, getattr(args, part), work)
                summary["images"][part] = image
                summary["results"][part] = scan(scanner, work, local, part, out / (part + ".json"), image)
                (work / (part + ".tar")).unlink()
        else:
            pin = json.loads((ROOT / "platform/website-release.json").read_bytes())
            summary.update(revision=pin["revision"], archives={k: pin[k] for k in PARTS})
            sources(args.tfc_source, pin["revision"], work / "source")
            for part in PARTS:
                unpack(getattr(args, part), work / part, part, pin)
            for part in EXPECTED:
                summary["results"][part] = scan(scanner, work, local, part, out / (part + ".json"))
        require(meta == database(local, datetime.now(timezone.utc)), "database changed during scan")
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    if args.windmill_source:
        print(json.dumps({"blocked": summary["results"]["windmill-source"]["blocked"],
                          "coverageGap": "coverageGap" in summary["results"]["windmill-source"]}))
    else:
        print(json.dumps(summary["results"], sort_keys=True))
    if any("coverageGap" in item for item in summary["results"].values()):
        return 2
    return int(any(item["blocked"] for item in summary["results"].values()))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in (*PARTS, "tfc-source", *IMAGES):
        parser.add_argument("--" + flag, type=Path)
    for flag in ("cache", "output"):
        parser.add_argument("--" + flag, type=Path, required=True)
    for flag in ("windmill-source", "windmill-manifest"):
        parser.add_argument("--" + flag, type=Path)
    for flag in ("windmill-manifest-sha256", "windmill-source-version", "windmill-revision"):
        parser.add_argument("--" + flag)
    parser.add_argument("--windmill-candidate", action="store_true")
    args = parser.parse_args()
    website = [args.web, args.cms, args.tfc_source]
    images = [args.documenso, args.windmill]
    locks = [args.windmill_source, args.windmill_manifest, args.windmill_manifest_sha256,
             args.windmill_source_version, args.windmill_revision]
    if not ((all(website) and not any(images) and not any(locks) and not args.windmill_candidate)
            or (all(images) and not any(website) and not any(locks) and not args.windmill_candidate)
            or (all(locks) and not any(website) and not any(images))):
        parser.error("supply exactly one complete website, image or Windmill source-lock mode")
    try:
        return audit(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError,
            subprocess.SubprocessError, tarfile.TarError):
        print("Audit incomplete. Check release inputs, database freshness, scanner and coverage.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
