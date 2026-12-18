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


def summarize(part, report):
    require(report["SchemaVersion"] == 2 and report["Trivy"]["Version"] == "0.77.0",
            "unsupported scanner or report version")
    found, packages = {}, set()
    classes = {"os-pkgs": "os", "lang-pkgs": "language"}
    missing = set(EXPECTED.get(part, {}))
    require(part in EXPECTED or part in IMAGES, "unexpected scope")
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


def scan(scanner, work, cache, part, output, image=None):
    mode = ["fs", "--include-dev-deps"] if part == "source" else ["rootfs"]
    target = [part]
    if image:
        mode = ["image", "--parallel", "2", "--timeout", "12m"]
        target = ["--input", part + ".tar"]
    cmd = [scanner, *mode, "--cache-dir", cache, "--skip-db-update", "--skip-java-db-update",
           "--skip-version-check", "--disable-telemetry", "--offline-scan", "--no-progress",
           "--scanners", "vuln", "--list-all-pkgs", "--format", "json", "--output", output, *target]
    subprocess.run(cmd, cwd=work, timeout=735 if image else 180, check=True, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, env={"HOME": str(work), "PATH": os.defpath})
    report = json.loads(output.read_bytes())
    summary = summarize(part, report)
    if image:
        if not verify_image(part, report, image["tag"]):
            summary["coverageGap"] = "missing Windmill server Rust dependency metadata"
            summary["blocked"] = True
        summary["imageID"] = report["Metadata"]["ImageID"]
    else:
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
    scanner = pinned_scanner()
    require(not args.output.is_symlink(), "linked output")
    out = args.output.resolve()
    require(not out.is_relative_to(ROOT) and (not args.tfc_source or not out.is_relative_to(args.tfc_source.resolve())),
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
        if args.documenso:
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
    args = parser.parse_args()
    website = [args.web, args.cms, args.tfc_source]
    images = [args.documenso, args.windmill]
    if not ((all(website) and not any(images)) or (all(images) and not any(website))):
        parser.error("supply either --web, --cms and --tfc-source together or both --documenso and --windmill")
    try:
        return audit(args)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, EOFError,
            subprocess.SubprocessError, tarfile.TarError):
        print("Audit incomplete. Check release inputs, database freshness, scanner and coverage.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
