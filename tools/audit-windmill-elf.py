"""Correlate the shipped Windmill ELF's Rust inventory with a bound source audit."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import stat
import struct
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
VENDOR_CRATES = runpy.run_path(str(ROOT / "windmill-source-audit.py"))["VENDOR_CRATES"]
MAX_ELF = 1024**3
MAX_METADATA = 8 * 1024**2
MAX_REPORT = 64 * 1024**2


def sha(data):
    return hashlib.sha256(data).hexdigest()


def checked_json(file, read, expected=None, limit=MAX_REPORT):
    data = read(file, limit)
    if expected is not None and sha(data) != expected:
        raise ValueError("source scan artifact digest mismatch")
    return json.loads(data)


def embedded_inventory(elf, extractor, require):
    extractor = extractor.resolve(strict=True)
    require(extractor.is_relative_to("/nix/store") and extractor.name == "rust-audit-info",
            "use the pinned Nix rust-audit-info")
    fd = os.open(elf, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as binary:
        fingerprint = os.fstat(fd)
        require(stat.S_ISREG(fingerprint.st_mode) and 64 <= fingerprint.st_size <= MAX_ELF,
                "invalid Windmill executable")
        header = binary.read(64)
        require(header[:7] == b"\x7fELF\x02\x01\x01"
                and struct.unpack_from("<HH", header, 16) in ((2, 62), (3, 62)),
                "expected a Linux amd64 ELF executable")
        binary.seek(0)
        binary_hash = hashlib.file_digest(binary, "sha256").hexdigest()
        result = subprocess.run(
            [extractor, f"/proc/self/fd/{fd}", str(MAX_ELF), str(MAX_METADATA)],
            check=True, timeout=30, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": os.defpath}, pass_fds=(fd,),
        )
        after = os.fstat(fd)
        require((fingerprint.st_size, fingerprint.st_mtime_ns, fingerprint.st_ctime_ns)
                == (after.st_size, after.st_mtime_ns, after.st_ctime_ns),
                "Windmill executable changed during audit")
    require(0 < len(result.stdout) <= MAX_METADATA, "missing embedded Rust inventory")
    return json.loads(result.stdout), binary_hash, sha(result.stdout)


def compiled_packages(metadata, locked, version, helpers, vendors=frozenset()):
    require = helpers["require"]
    crates_io = helpers["CRATES_IO"]
    require(type(metadata.get("format")) is int and metadata["format"] in (1, 8),
            "unsupported embedded metadata format")
    entries = metadata["packages"]
    require(isinstance(entries, list) and 1 < len(entries) <= len(locked),
            "empty or oversized embedded dependency graph")
    compiled, roots, edges = {}, [], {}
    for position, entry in enumerate(entries):
        pair = entry["name"], entry["version"]
        require(pair in locked and len(locked[pair]) == 1 and pair not in compiled,
                "unknown or ambiguous compiled Cargo package")
        record = next(iter(locked[pair].values()))
        source = record.get("source", "")
        kind = entry.get("kind", "runtime")
        category = entry["source"]
        require(kind in ("runtime", "build"), "unsupported compiled dependency kind")
        require(type(entry.get("root", False)) is bool, "invalid embedded root flag")
        if entry.get("root"):
            roots.append(position)
            require(pair == ("windmill", version) and kind == "runtime" and category == "local",
                    "unexpected compiled root")
        # These are patched third-party sources with a separate identity scan.
        # Never treat them as first-party.
        require(source or pair[0] not in VENDOR_CRATES or pair in vendors,
                "compiled vendor requires a bound vendor scan")
        if source == crates_io:
            require(category == "crates.io" and re.fullmatch(r"[0-9a-f]{64}", record.get("checksum", "")),
                    "unverified registry source")
        elif source.startswith("git+"):
            require(category == "git" and re.search(r"#[0-9a-f]{40}$", source), "unverified Git source")
        else:
            require(not source and category == "local", "unexpected compiled package origin")
        dependencies = entry.get("dependencies", [])
        require(isinstance(dependencies, list) and all(type(d) is int and 0 <= d < len(entries)
                and d != position for d in dependencies),
                "invalid embedded dependency edge")
        # Cargo aliases can encode the same package edge more than once.
        edges[position] = set(dependencies)
        compiled[pair] = {"name": pair[0], "version": pair[1], "kind": kind,
                          "source": "vendored" if not source and pair in vendors else category}

    require(len(roots) == 1, "missing unique Windmill root")
    require(any(pkg["kind"] == "runtime" and pkg["source"] not in ("local", "vendored") for pkg in compiled.values()),
            "missing third-party runtime dependencies")
    for position, dependencies in edges.items():
        parent = entries[position]
        record = next(iter(locked[parent["name"], parent["version"]].values()))
        recorded = set(record.get("dependencies", []))
        for child in dependencies:
            name, version = entries[child]["name"], entries[child]["version"]
            source = next(iter(locked[name, version]))
            refs = {name, f"{name} {version}"}
            if source:
                locator = source.split("#", 1)[0] if source.startswith("git+") else source
                refs.add(f"{name} {version} ({locator})")
            require(recorded & refs, "compiled edge absent from the bound Cargo lock")

    seen, queue = set(), roots
    while queue:
        position = queue.pop()
        if position not in seen:
            seen.add(position)
            queue.extend(edges[position])
    require(len(seen) == len(entries), "disconnected embedded dependency graph")
    return compiled


def source_report(directory, lock_hash, locked, helpers, now):
    read, require = helpers["bounded_file"], helpers["require"]
    require(not directory.is_symlink(), "linked source audit directory")
    summary = checked_json(directory / "summary.json", read, limit=1024 * 1024)
    binding = summary["windmillSource"]
    require(binding["files"]["backend/Cargo.lock"] == lock_hash, "source audit used a different lock")
    require(re.fullmatch(r"[0-9a-f]{40}", binding["revision"])
            and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", binding["version"]),
            "invalid source audit binding")
    evidence = summary["results"]["windmill-source"]
    require(not evidence.get("coverageGap") and not evidence["coverage"]["cargo"]["omitted"],
            "source scan has unresolved coverage gaps")
    database = summary["database"]
    age = now - datetime.fromisoformat(database["updated"])
    require(timedelta() <= age <= timedelta(hours=48)
            and re.fullmatch(r"[0-9a-f]{64}", database["sha256"])
            and re.fullmatch(r"[0-9a-f]{64}", summary["scanner"]), "invalid source scan provenance")

    report = checked_json(directory / "windmill-source.json", read, evidence["reportSha256"])
    helpers["check_report_version"](report)
    rows = [row for row in report["Results"] if row["Type"] == "cargo"
            and row["Target"] in ("backend/Cargo.lock", "windmill-source/backend/Cargo.lock")]
    require(len(rows) == 1, "missing or ambiguous backend Cargo scan")
    if "supplementalCargo" in evidence:
        extra = evidence["supplementalCargo"]
        require(extra["lockSha256"] == lock_hash and extra["database"] == database,
                "supplemental scan binding mismatch")
        report = checked_json(directory / "windmill-cargo-lock.json", read, extra["reportSha256"])
        rows.append(helpers["windmill_cargo_row"](report, "windmill-cargo-lock", locked))
    return binding, summary, rows


def vendor_report(directory, binding, summary, helpers):
    """The scan of the upstream identities behind the patched vendored crates."""
    read, require = helpers["bounded_file"], helpers["require"]
    require(not directory.is_symlink(), "linked source audit directory")
    combined = checked_json(directory / "summary.json", read, limit=1024 * 1024)
    require(combined["scanner"] == summary["scanner"] and combined["database"] == summary["database"]
            and combined["manifestSha256"] == binding["manifestSha256"]
            and combined["results"]["windmill-source"] == summary["results"]["windmill-source"],
            "vendor scan belongs to a different source audit")
    manifest = checked_json(directory / "windmill-candidate.json", read, binding["manifestSha256"])
    projection = read(directory / "windmill-vendored-cargo.Cargo.lock", helpers["WINDMILL_FILE_LIMIT"])
    evidence = combined["results"]["windmill-vendored-cargo"]
    require(sha(projection) == evidence["lockSha256"] == manifest[binding["version"]]["vendoredProjectionSha256"],
            "vendor scan used a different projection")
    require(not evidence.get("coverageGap") and not evidence["coverage"]["omitted"],
            "vendor scan has unresolved coverage gaps")
    vendors = frozenset(helpers["cargo_lock_packages"](projection))
    require(vendors == {(name, version) for name, (version, _) in VENDOR_CRATES.items()},
            "unexpected vendored crate identities")
    report = checked_json(directory / "windmill-vendored-cargo.json", read, evidence["reportSha256"])
    helpers["check_report_version"](report)
    rows = [row for row in report["Results"] if row["Type"] == "cargo"]
    require(len(rows) == 1 and vendors <= {(item["Name"], item["Version"]) for item in rows[0]["Packages"]},
            "missing or ambiguous vendored Cargo scan")
    return vendors, rows[0], evidence["reportSha256"]


def correlate(compiled, rows, helpers):
    require = helpers["require"]
    levels = helpers["LEVELS"]
    covered, findings = set(), {}
    for row in rows:
        inventory = {(item["Name"], item["Version"]) for item in row["Packages"]}
        require(inventory, "empty Cargo scan inventory")
        covered.update(inventory)
        for finding in row.get("Vulnerabilities", []):
            pair = finding["PkgName"], finding["InstalledVersion"]
            ident, severity = finding["VulnerabilityID"], finding["Severity"]
            require(pair in inventory and ident and severity in levels,
                    "scan finding does not match its inventory")
            if pair not in compiled:
                continue
            key = ident, pair
            if key not in findings or levels.index(severity) < levels.index(findings[key]["severity"]):
                findings[key] = {"advisory": ident, "severity": severity, **compiled[pair]}
    require(compiled.keys() <= covered, "compiled Cargo package absent from bound Trivy inventory")
    return [findings[key] for key in sorted(findings)]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-audit", type=Path, required=True)
    args = parser.parse_args()
    try:
        helpers = runpy.run_path(str(ROOT / "release-audit.py"))
        recipe = ROOT.parent / "platform/windmill/source"
        result = subprocess.run([
            "nix", "eval", "--offline", "--impure", "--builders", "", "--max-jobs", "1",
            "--option", "post-build-hook", "", "--json", "--file", recipe, "--apply",
            "r: { inherit (r) version rev; src = r.src.outPath; app = r.app.outPath; "
            "appSrc = r.app.src.outPath; extractor = r.extractor.outPath; }",
        ], check=True, timeout=60, capture_output=True)
        pin = json.loads(result.stdout)
        helpers["require"](pin["src"] == pin["appSrc"], "source and application recipe disagree")
        source = Path(pin["src"])
        extractor = Path(pin["extractor"]) / "bin/rust-audit-info"
        raw_lock = helpers["bounded_file"](source / "backend/Cargo.lock", helpers["WINDMILL_FILE_LIMIT"])
        lock_hash = sha(raw_lock)
        locked = helpers["cargo_lock_packages"](raw_lock)
        binding, summary, rows = source_report(
            args.source_audit, lock_hash, locked, helpers, datetime.now(timezone.utc),
        )
        helpers["require"](binding["revision"] == pin["rev"] and binding["version"] == "v" + pin["version"]
                           and summary["scanner"] == helpers["digest"](helpers["pinned_scanner"]()),
                           "unmatched release or scanner")
        elf = (Path(pin["app"]) / "bin/.windmill-wrapped").resolve(strict=True)
        helpers["require"](elf.is_relative_to("/nix/store"), "use the deployed Nix-built ELF")
        metadata, elf_hash, metadata_hash = embedded_inventory(elf, extractor, helpers["require"])
        vendors, vendor_row, vendor_hash = vendor_report(args.source_audit.parent, binding, summary, helpers)
        rows.append(vendor_row)
        compiled = compiled_packages(metadata, locked, binding["version"].removeprefix("v"), helpers, vendors)
        findings = correlate(compiled, rows, helpers)
        blocked = any(row["severity"] in ("HIGH", "CRITICAL") for row in findings)
        evidence = summary["results"]["windmill-source"]
        receipt = {
            "app": pin["app"], "source": pin["src"],
            "elfSha256": elf_hash, "elfRustMetadataSha256": metadata_hash,
            "elfRustMetadataFormat": metadata["format"],
            "extractorSha256": helpers["digest"](extractor.resolve(strict=True)),
            "revision": binding["revision"], "version": binding["version"], "lockSha256": lock_hash,
            "sourceReportSha256": evidence["reportSha256"], "vendorReportSha256": vendor_hash, "scanner": summary["scanner"],
            "database": summary["database"],
            "packages": [compiled[pair] for pair in sorted(compiled)],
            "findings": findings, "blocked": blocked,
        }
        if "supplementalCargo" in evidence:
            receipt["supplementalReportSha256"] = evidence["supplementalCargo"]["reportSha256"]
        print(json.dumps(receipt, indent=2))
        return int(blocked)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            OverflowError, struct.error, subprocess.SubprocessError):
        print("Compiled Windmill audit incomplete; check the ELF, Cargo lock and bound source reports.",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
