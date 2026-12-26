#!/usr/bin/env python3
"""Match emitted WebAssembly bytes to an npm lock and a clean npm ci tree."""

import argparse
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys
from urllib.parse import urlsplit


def require(condition, message):
    if not condition:
        raise ValueError(message)


def lock_data(path):
    raw = path.read_bytes()
    lock = json.loads(raw)
    require(lock["lockfileVersion"] in (2, 3) and isinstance(lock["packages"], dict),
            "unsupported npm lock")
    return lock["packages"], hashlib.sha256(raw).hexdigest()


def wasm_files(root, reject_links=False):
    def fail(error):
        raise error

    for parent, dirs, names in os.walk(root, onerror=fail, followlinks=False):
        folder = Path(parent)
        if reject_links:
            require(not any((folder / name).is_symlink() for name in dirs),
                    "linked directory in built output")
        for name in sorted(names):
            if name.endswith(".wasm"):
                path = folder / name
                require(path.is_file() and not path.is_symlink(), "nonregular WASM input")
                yield path


def wasm_hash(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode), "nonregular WASM file")
        require(stream.read(4) == b"\0asm", "WASM magic mismatch")
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
        require((after.st_mtime_ns, after.st_size) == (info.st_mtime_ns, info.st_size),
                "WASM file changed while hashing")
        return digest, info.st_size


def package_owner(relative, lock):
    parts = relative.parts
    start = max(i for i, part in enumerate(parts) if part == "node_modules") + 1
    end = start + (2 if parts[start].startswith("@") else 1)
    require(end < len(parts), "invalid WASM npm package path")
    owner = PurePosixPath(*parts[:end]).as_posix()
    require(owner in lock, "WASM input has no owning npm lock package")
    return owner, lock[owner]


def identity(path, package, installed):
    url = urlsplit(package["resolved"])
    require(url.scheme == "https" and url.netloc == "registry.npmjs.org"
            and url.path.endswith(".tgz") and not url.query and not url.fragment,
            "WASM package has no public npm archive pin")
    integrity = package["integrity"]
    require(re.fullmatch(r"sha512-[A-Za-z0-9+/]{85}[AQgw]==", integrity),
            "invalid npm WASM package integrity")
    name = package.get("name", path.rsplit("node_modules/", 1)[-1])
    require(installed["name"] == name and installed["version"] == package["version"],
            "installed WASM package differs from npm lock")
    return {"name": name, "version": package["version"], "resolved": package["resolved"],
            "integrity": integrity}


def capture(lock_path, modules):
    require(modules.name == "node_modules" and modules.is_dir() and not modules.is_symlink(),
            "expected a real node_modules directory")
    lock, lock_hash = lock_data(lock_path)
    owners = {}
    rows = []
    for path in wasm_files(modules):
        relative = PurePosixPath("node_modules") / path.relative_to(modules).as_posix()
        owner, package = package_owner(relative, lock)
        if owner not in owners:
            package_manifest = modules.parent / owner / "package.json"
            require(not package_manifest.is_symlink() and package_manifest.is_file(),
                    "missing regular npm package manifest")
            owners[owner] = identity(owner, package, json.loads(package_manifest.read_bytes()))
        digest, size = wasm_hash(path)
        rows.append({"path": relative.as_posix(), "owner": owner, "sha256": digest, "bytes": size,
                     "package": owners[owner]})
    require(bool(rows), "npm dependency tree has no WASM files")
    return {"schema": 1, "lockSha256": lock_hash, "files": sorted(rows, key=lambda row: row["path"])}


def match(lock_path, receipt, output, expect_count=None):
    lock, lock_hash = lock_data(lock_path)
    require(receipt["schema"] == 1 and receipt["lockSha256"] == lock_hash,
            "WASM inventory refers to another npm lock")
    require(output.is_dir() and not output.is_symlink(), "expected a real build directory")
    by_hash = defaultdict(list)
    for row in receipt["files"]:
        relative = PurePosixPath(row["path"])
        require(relative.parts[0] == "node_modules" and ".." not in relative.parts
                and relative.suffix == ".wasm", "invalid inventory asset path")
        name, package = package_owner(relative, lock)
        require(name == row["owner"] and identity(name, package, row["package"]) == row["package"],
                "WASM inventory package does not match npm lock")
        by_hash[row["sha256"], row["bytes"]].append(row)
    entries = []
    for path in wasm_files(output, reject_links=True):
        digest, size = wasm_hash(path)
        candidates = by_hash[digest, size]
        name = path.relative_to(output).as_posix()
        require(bool(candidates), f"emitted WASM has no npm match: {name}")
        package = candidates[0]["package"]
        require(all(row["package"] == package for row in candidates),
                f"emitted WASM matches multiple npm identities: {name}")
        entries.append({"path": name, "sha256": digest, "bytes": size, "package": package,
                        "npmPaths": sorted({row["path"] for row in candidates})})
    require(bool(entries), "build has no emitted WASM files")
    require(expect_count is None or len(entries) == expect_count, "emitted WASM count differs")
    return {"schema": 1, "lockSha256": lock_hash, "inventoryFiles": len(receipt["files"]),
            "emittedFiles": len(entries), "files": sorted(entries, key=lambda row: row["path"])}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    inventory = commands.add_parser("inventory")
    inventory.add_argument("--node-modules", required=True, type=Path)
    verify = commands.add_parser("match")
    verify.add_argument("--inventory", required=True, type=Path)
    verify.add_argument("--build", required=True, type=Path)
    verify.add_argument("--expect-count", type=int)
    for command in (inventory, verify):
        command.add_argument("--lock", required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.mode == "inventory":
            result = capture(args.lock, args.node_modules)
        else:
            raw = args.inventory.read_bytes()
            result = match(args.lock, json.loads(raw), args.build, args.expect_count)
            result["inventorySha256"] = hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError):
        print("WASM provenance check failed. Check the lock, npm tree, inventory and build output.",
              file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
