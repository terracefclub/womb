"""Audit an immutable Windmill Nix source output and its nested lockfiles."""

import argparse
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib

SPEC = importlib.util.spec_from_file_location(
    "release_audit", Path(__file__).with_name("release-audit.py")
)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)

CODEGEN_LOCK = "frontend/codegen/package-lock.json"
CODEGEN_MANIFEST = "frontend/codegen/package.json"
WASM_LOCK = "backend/parsers/windmill-parser-wasm/Cargo.lock"
# Checked against both the original registry lock and the original crates.io archives.
VENDOR_CRATES = {
    "deno_crypto": ("0.273.0", "d9931d22328961b9a9c8d3b666a27312c1f3ddcc7ea78d8610ddfbc934ac61a0"),
    "deno_fs": ("0.169.0", "a0b0ae3c55f4af9d33113ba4935828a2e9a7bfcbf4d3058533403b9ef332a966"),
    "deno_io": ("0.169.0", "ba495b6c141d34e49fb2dbe7ca746d7ac068b1962470776eb341c59059b758f6"),
    "deno_subprocess_windows": ("0.54.0", "04d4f451b2f94d2847de4895d39ca5aa264b90af34e72fd79ddc1d0da05a5ea0"),
    "deno_fetch": ("0.283.0", "20e792f76d45e20cf6f1ad46157bbe1a0a895a6f09ec4d99b0911112be8e05e3"),
    "deno_net": ("0.251.0", "19ba02152d978f30e2eb5f8d074b343363f53cb1364b5c304b3176da916a06c0"),
    "deno_tls": ("0.246.0", "6229f7a00441b2acbf7fae58dd14bded0e835f212653402083430826e640f99d"),
    "openidconnect": ("4.1.0", "df0d098a59353679624d406825940139e2b2d554a52b64c9fb1b1bc42a11fe5c"),
}
VENDOR_MANIFESTS = {
    name: f"backend/vendor/{name}-{version}/Cargo.toml"
    for name, (version, _) in VENDOR_CRATES.items()
}
FILES = (*release.WINDMILL_FILES, CODEGEN_LOCK, CODEGEN_MANIFEST, WASM_LOCK,
         *VENDOR_MANIFESTS.values())
SOURCE_RECIPE = release.ROOT / "platform/windmill/source"
STORE = Path("/nix/store")


def source_recipe(recipe, source):
    path = recipe.resolve(strict=True)
    result = subprocess.run([
        "nix", "eval", "--offline", "--impure", "--json", "--file", path, "--apply",
        "value: { inherit (value) version rev; src = value.src.outPath; }",
    ], capture_output=True, text=True, timeout=45, check=True)
    values = json.loads(result.stdout)
    release.require(values["src"] == str(source), "source does not match Nix recipe")
    version = "v" + values["version"].removeprefix("v")
    revision = values["rev"]
    release.require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", version)
                    and re.fullmatch(r"[0-9a-f]{40}", revision), "invalid Nix recipe version or revision")
    return {"recipe": str(path), "version": version, "revision": revision}


def store_identity(source):
    release.require(source.parent == STORE and source.resolve(strict=True) == source
                    and re.fullmatch(r"[0-9a-df-np-sv-z]{32}-.+", source.name)
                    and source.is_dir() and not source.stat().st_mode & 0o222,
                    "expected a direct immutable Nix store source output")
    result = subprocess.run(
        ["nix-store", "--query", "--hash", source], capture_output=True, text=True,
        timeout=45, check=True,
    ).stdout.strip()
    release.require(bool(re.fullmatch(r"sha256:[0-9a-df-np-sv-z]{52}", result)),
                    "missing registered source NAR hash")
    return {"path": str(source), "narHash": result}


def read_source(source, name):
    path = source
    for component in Path(name).parts:
        path /= component
        release.require(not path.is_symlink() and not path.stat().st_mode & 0o222,
                        "linked or writable source input")
    return release.bounded_file(path, release.WINDMILL_FILE_LIMIT)


def file_record(data):
    header = b"blob " + str(len(data)).encode() + b"\0"
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "gitBlob": hashlib.sha1(header + data).hexdigest()}


def vendor_projection(files):
    workspace = tomllib.loads(files["backend/Cargo.toml"].decode())
    patches = workspace["patch"]["crates-io"]
    locked = release.cargo_lock_packages(files["backend/Cargo.lock"])
    records = []
    provenance = {}
    for name, (version, checksum) in sorted(VENDOR_CRATES.items()):
        filename = VENDOR_MANIFESTS[name]
        manifest = tomllib.loads(files[filename].decode())["package"]
        expected_path = str(Path(filename).relative_to("backend").parent)
        local = patches[name]
        release.require(local["path"] == expected_path and local.get("package", name) == name
                        and manifest["name"] == name and manifest["version"] == version,
                        "unexpected vendored Cargo manifest or patch path")
        matches = [(pair, sources) for pair, sources in locked.items() if pair[0] == name]
        release.require(len(matches) == 1 and matches[0][0] == (name, version)
                        and set(matches[0][1]) == {""}
                        and "checksum" not in matches[0][1][""],
                        "vendored crate does not resolve exactly once as a local dependency")
        record = {"name": name, "version": version, "source": release.CRATES_IO,
                  "checksum": checksum}
        records.append("[[package]]\n" + "".join(
            f"{key} = {json.dumps(value)}\n" for key, value in record.items()
        ))
        provenance[name] = {
            "version": version, "vendoredManifest": filename, "upstreamArchiveSha256": checksum,
            "upstreamArchive": f"https://static.crates.io/crates/{name}/{name}-{version}.crate",
        }
    return ("version = 4\n\n" + "\n".join(records)).encode(), provenance


def npm_packages(data, manifest):
    lock = json.loads(data)
    pkg = json.loads(manifest)
    release.require(lock["lockfileVersion"] in (2, 3) and isinstance(lock["packages"], dict),
                    "unsupported codegen npm lock")
    root = lock["packages"][""]
    for kind in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        release.require(root.get(kind, {}) == pkg.get(kind, {}), "codegen manifest mismatch")
    expected = set()
    for path, package in lock["packages"].items():
        if not path:
            continue
        name = path.rsplit("node_modules/", 1)[-1]
        version = package.get("version")
        release.require("node_modules/" in path and name and not package.get("link")
                        and isinstance(version, str) and version, "unsupported codegen package")
        expected.add((package.get("name", name), version))
    for kind in ("dependencies", "devDependencies"):
        for name in pkg.get(kind, {}):
            release.require("node_modules/" + name in lock["packages"], "missing direct codegen dependency")
    release.require(bool(expected), "empty codegen npm lock")
    return expected


def supplemental_coverage(report, kind, name, expected, cargo=None):
    release.check_report_version(report)
    row, = report["Results"]
    release.require(row["Type"] == kind and row["Target"] in (name, f"windmill-source/{name}"),
                    "unexpected supplemental lock scope")
    packages = {(package["Name"], package["Version"]) for package in row.get("Packages", [])}
    release.require(packages <= (expected if cargo is None else set(cargo)),
                    "unexpected supplemental package")
    release.require(all((finding["PkgName"], finding["InstalledVersion"]) in packages
                        for finding in row.get("Vulnerabilities", [])),
                    "supplemental finding does not match package inventory")
    # Trivy reports pairs only. A matching pair cannot prove which source was covered.
    if cargo is not None:
        identities = {(n, v, source) for n, v in expected for source in cargo[n, v] if source}
        covered = {(n, v, source) for n, v, source in identities
                   if len(cargo[n, v]) == 1 and (n, v) in packages}
        return {"expected": len(identities), "covered": len(covered),
                "omitted": [{"name": n, "version": v, "source": source}
                            for n, v, source in sorted(identities - covered)]}
    covered = packages & expected
    return {"expected": len(expected), "covered": len(covered),
            "omitted": [{"name": n, "version": v} for n, v in sorted(expected - covered)]}


def supplemental(scanner, cache, out, files, kind):
    part, lock = {
        "npm": ("windmill-codegen-npm", CODEGEN_LOCK),
        "cargo": ("windmill-parser-wasm-cargo", WASM_LOCK),
        "vendor": ("windmill-vendored-cargo", "windmill-vendored-cargo.Cargo.lock"),
    }[kind]
    name = "package-lock.json" if kind == "npm" else "Cargo.lock"
    with tempfile.TemporaryDirectory(dir=out) as temp:
        work = Path(temp)
        target = work / "windmill-source"
        target.mkdir()
        (target / name).write_bytes(files[lock])
        if kind == "npm":
            (target / "package.json").write_bytes(files[CODEGEN_MANIFEST])
            coverage_args = (npm_packages(files[lock], files[CODEGEN_MANIFEST]),)
        else:
            cargo = release.cargo_lock_packages(files[lock])
            external = {pair for pair, sources in cargo.items() if any(sources)}
            release.require(bool(external), "empty WASM Cargo lock")
            coverage_args = (external, cargo)
        output = out / (part + ".json")
        report = release.scan_report(scanner, work, cache, "windmill-source", output)
        coverage = supplemental_coverage(report, "npm" if kind == "npm" else "cargo", name, *coverage_args)
        summary = release.summarize("windmill-source", report)
        summary.update(release.scan_inventory(scanner, work, output), coverage=coverage,
                       lock=lock, lockSha256=file_record(files[lock])["sha256"])
        for path, original in [(target / name, files[lock])] + (
            [(target / "package.json", files[CODEGEN_MANIFEST])] if kind == "npm" else []
        ):
            release.require(release.bounded_file(path, release.WINDMILL_FILE_LIMIT) == original,
                            "supplemental input changed")
        if coverage["omitted"]:
            summary.update(blocked=True, coverageGap="incomplete supplemental lock coverage")
    return part, summary


def run(args):
    binding = source_recipe(args.source_recipe, args.source)
    for key in ("version", "revision"):
        supplied = getattr(args, key)
        release.require(supplied is None or supplied == binding[key], "CLI assertion differs from Nix recipe")
        setattr(args, key, binding[key])
    with tempfile.TemporaryDirectory() as temp:
        cache = Path(temp)
        (cache / "db").mkdir()
        source_cache = args.cache.resolve(strict=True)
        db = release.database(source_cache, datetime.now(timezone.utc))
        for name in ("metadata.json", "trivy.db"):
            shutil.copyfile(source_cache / "db" / name, cache / "db" / name)
        release.require(db == release.database(cache, datetime.now(timezone.utc)),
                        "database changed while copying")
        return scan_source(args, cache, db, binding)


def scan_source(args, cache, db, recipe):
    identity = store_identity(args.source)
    files = {name: read_source(args.source, name) for name in FILES}
    records = {name: file_record(data) for name, data in files.items()}
    projection, provenance = vendor_projection(files)
    release.require(not args.output.is_symlink(), "linked output")
    out = args.output.resolve()
    release.require(not out.is_relative_to(release.ROOT) and not out.is_relative_to(STORE),
                    "choose private output outside the repository and store")
    out.mkdir(mode=0o700)
    binding = {args.version: {"commit": args.revision, "nixSource": identity, "sourceRecipe": recipe,
                              "files": records, "vendoredCargo": provenance,
                              "vendoredProjectionSha256": hashlib.sha256(projection).hexdigest()}}
    manifest = out / "windmill-candidate.json"
    manifest.write_text(json.dumps(binding, indent=2, sort_keys=True) + "\n")
    manifest_hash = release.digest(manifest)
    primary = out / "primary"
    command = [
        sys.executable, str(SPEC.origin), "--windmill-candidate",
        "--windmill-source", str(args.source), "--windmill-source-version", args.version,
        "--windmill-revision", args.revision, "--windmill-manifest", str(manifest),
        "--windmill-manifest-sha256", manifest_hash, "--cache", str(cache), "--output", str(primary),
    ]
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1200)
    release.require(result.returncode in (0, 1, 2), "primary scanner failed")
    base = json.loads((primary / "summary.json").read_bytes())
    scanner = release.pinned_scanner()
    original = base["results"]["windmill-source"]
    release.require(base["database"] == db == release.database(cache, datetime.now(timezone.utc))
                    and base["scanner"] == release.digest(scanner)
                    and base["windmillSource"] == {
                        "version": args.version, "revision": args.revision, "binding": "candidate",
                        "manifestSha256": manifest_hash,
                        "files": {name: records[name]["sha256"] for name in release.WINDMILL_FILES},
                    }
                    and result.returncode == status([original]), "primary audit evidence mismatch")
    results = dict(base["results"])
    projection_name = "windmill-vendored-cargo.Cargo.lock"
    (out / projection_name).write_bytes(projection)
    for kind in ("npm", "cargo", "vendor"):
        part, summary = supplemental(scanner, cache, out, {**files, projection_name: projection}, kind)
        results[part] = summary
        release.require(db == release.database(cache, datetime.now(timezone.utc)),
                        "database changed during supplemental scan")
    release.require(identity == store_identity(args.source)
                    and recipe == source_recipe(args.source_recipe, args.source)
                    and (out / projection_name).read_bytes() == projection
                    and all(read_source(args.source, name) == data for name, data in files.items())
                    and manifest_hash == release.digest(manifest), "source evidence changed")
    code = status(results.values())
    (out / "summary.json").write_text(json.dumps({
        "source": identity, "sourceRecipe": recipe, "manifestSha256": manifest_hash, "database": db,
        "scanner": base["scanner"], "results": results, "blocked": code != 0,
    }, indent=2) + "\n")
    return code


def status(results):
    if any("coverageGap" in item for item in results):
        return 2
    return int(any(item["blocked"] for item in results))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "cache", "output"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--source-recipe", type=Path, default=SOURCE_RECIPE)
    for name in ("version", "revision"):
        parser.add_argument("--" + name, help="optional assertion of the recipe's " + name)
    try:
        return run(parser.parse_args())
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        print("Windmill source audit incomplete. Check source, scanner, database and evidence.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
