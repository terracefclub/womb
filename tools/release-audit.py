"""Audit the pinned website and source graphs or service image archives. Python 3.12+."""

import argparse
import base64
from collections import Counter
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
CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
CARGO_FULL_REPORT = "windmill-cargo-lock"
CARGO_REGISTRY_REPORT = "windmill-cargo-crates-io"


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


def cargo_lock_packages(lock):
    cargo = tomllib.loads(lock.decode())["package"]
    require(isinstance(cargo, list) and cargo, "invalid Cargo lock")
    require(all(isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"]
                and isinstance(p.get("version"), str) and p["version"]
                and ("source" not in p or isinstance(p["source"], str) and p["source"]) for p in cargo),
            "invalid Cargo package")
    packages, references = {}, {}
    for package in cargo:
        name, version = package["name"], package["version"]
        source = package.get("source", "")
        sources = packages.setdefault((name, version), {})
        require(source not in sources, "duplicate Cargo package identity")
        sources[source] = package
        keys = [name, f"{name} {version}"]
        if source:
            # Cargo writes Git dependency references without the resolved commit.
            locator = source.split("#", 1)[0] if source.startswith("git+") else source
            keys.append(f"{name} {version} ({locator})")
        for key in keys:
            references[key] = references.get(key, 0) + 1
    for package in cargo:
        deps = package.get("dependencies", [])
        require(isinstance(deps, list), "invalid Cargo dependencies")
        for dep in deps:
            require(isinstance(dep, str), "invalid Cargo dependency")
            require(references.get(dep) == 1, "incomplete or ambiguous Cargo lock graph")
    return packages


def windmill_coverage(target, report, cargo, registry_matches=()):
    tomllib.loads((target / "backend/Cargo.toml").read_text())
    npm = json.loads((target / "frontend/package-lock.json").read_bytes())
    json.loads((target / "frontend/package.json").read_bytes())
    require(npm["lockfileVersion"] in (2, 3) and isinstance(npm["packages"], dict), "unsupported npm lock")
    expected_cargo = {(n, v, s) for (n, v), sources in cargo.items() for s in sources if s}
    expected_npm = set()
    for path, package in npm["packages"].items():
        if not path or package.get("link"):
            continue
        require("node_modules/" in path and package.get("version"), "unsupported npm package")
        name = package.get("name") or path.rsplit("node_modules/", 1)[1]
        expected_npm.add((name, package["version"]))
    require(expected_cargo and expected_npm, "empty source lock")

    def inventory(kind, filename):
        rows = [r for r in report["Results"] if r["Type"] == kind
                and r["Target"] in (filename, "windmill-source/" + filename)]
        return {(p["Name"], p["Version"]) for r in rows for p in r.get("Packages", [])}

    cargo_matches = inventory("cargo", "backend/Cargo.lock")
    covered_cargo = {(n, v, s) for n, v, s in expected_cargo
                     if len(cargo[n, v]) == 1 and (n, v) in cargo_matches}
    covered_cargo.update((n, v, CRATES_IO) for n, v in registry_matches)
    omitted_cargo = []
    for name, version, source in sorted(expected_cargo - covered_cargo):
        omission = {"name": name, "version": version}
        if len(cargo[name, version]) > 1:
            omission["source"] = source
        omitted_cargo.append(omission)
    covered_npm = expected_npm & inventory("npm", "frontend/package-lock.json")
    return {
        "cargo": {"expected": len(expected_cargo), "covered": len(covered_cargo), "omitted": omitted_cargo},
        "npm": {"expected": len(expected_npm), "covered": len(covered_npm),
                "omitted": [{"name": n, "version": v} for n, v in sorted(expected_npm - covered_npm)]},
    }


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
    source_scopes = ("source", "windmill-source", CARGO_FULL_REPORT, CARGO_REGISTRY_REPORT)
    mode = ["fs", "--include-dev-deps"] if part in source_scopes else ["rootfs"]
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


def windmill_cargo_row(report, part, locked):
    check_report_version(report)
    row, = report["Results"]
    require(row["Type"] == "cargo" and row["Target"] in ("Cargo.lock", f"{part}/Cargo.lock"),
            "unexpected supplemental Cargo scope")
    packages = Counter((p["Name"], p["Version"]) for p in row.get("Packages", []))
    require(all(pair in locked and count <= len(locked[pair]) for pair, count in packages.items()),
            "unexpected supplemental Cargo package")
    require(all((v["PkgName"], v["InstalledVersion"]) in packages for v in row.get("Vulnerabilities", [])),
            "supplemental finding does not match inventory")
    return {**row, "Target": "backend/Cargo.lock"}


def windmill_cargo_scan(scanner, work, cache, output, part, lock_data, locked, snapshot):
    require(snapshot == database(cache, datetime.now(timezone.utc)),
            "database changed before supplemental scan")
    lock = work / part / "Cargo.lock"
    lock.parent.mkdir()
    lock.write_bytes(lock_data)
    extra = output.with_name(part + ".json")
    report = scan_report(scanner, work, cache, part, extra)
    evidence = scan_inventory(scanner, work, extra)
    require(bounded_file(lock, WINDMILL_FILE_LIMIT) == lock_data, "supplemental Cargo lock changed")
    return windmill_cargo_row(report, part, locked), {"database": snapshot, **evidence}


def scan_windmill(scanner, work, cache, output, binding, database_snapshot):
    source = work / "windmill-source"
    cargo_lock = bound_cargo_lock(source, binding)
    cargo = cargo_lock_packages(cargo_lock)
    report = scan_report(scanner, work, cache, "windmill-source", output)
    check_report_version(report)
    coverage = windmill_coverage(source, report, cargo)
    evidence = scan_inventory(scanner, work, output)
    lock_hash = binding["files"]["backend/Cargo.lock"]
    if coverage["cargo"]["omitted"]:
        # Trivy 0.77.0 prunes Cargo's build dependencies when Cargo.toml is
        # adjacent. Rescan the already verified lock bytes without that step.
        row, receipt = windmill_cargo_scan(scanner, work, cache, output, CARGO_FULL_REPORT,
                                           cargo_lock, cargo, database_snapshot)
        report["Results"].append(row)
        evidence["supplementalCargo"] = {"lockSha256": lock_hash, **receipt}

    # Trivy keys Cargo advisories by name and version. Project only the
    # checksummed crates.io records for colliding pairs into a lock of their own.
    # Keep other colliding sources as gaps even when Trivy returned their pair.
    registry, records = {}, []
    for pair, sources in sorted(cargo.items()):
        package = sources.get(CRATES_IO, {})
        checksum = package.get("checksum")
        if len(sources) > 1 and isinstance(checksum, str) and re.fullmatch(r"[0-9a-f]{64}", checksum):
            registry[pair] = (CRATES_IO,)
            fields = ("name", "version", "source", "checksum")
            records.append("[[package]]\n" + "".join(
                f"{key} = {json.dumps(package[key], ensure_ascii=False)}\n" for key in fields
            ))
    registry_matches = set()
    if registry:
        projection = ("version = 4\n\n" + "\n".join(records)).encode()
        row, receipt = windmill_cargo_scan(scanner, work, cache, output, CARGO_REGISTRY_REPORT,
                                           projection, registry, database_snapshot)
        path = output.with_name(CARGO_REGISTRY_REPORT + ".Cargo.lock")
        path.write_bytes(projection)
        registry_matches = {(p["Name"], p["Version"]) for p in row.get("Packages", [])}
        evidence["cratesIoCargo"] = {"lockSha256": lock_hash, "projectionSha256": digest(path),
                                    **receipt}
        report["Results"].append(row)

    bound_cargo_lock(source, binding)
    summary = summarize("windmill-source", report)
    coverage = windmill_coverage(source, report, cargo, registry_matches)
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
            pin = json.loads((ROOT / ("platform/website-release-prod.json" if args.prod else "platform/website-release.json")).read_bytes())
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
    parser.add_argument("--prod", action="store_true", help="audit the website release production runs, not staging's")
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
