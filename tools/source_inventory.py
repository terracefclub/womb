#!/usr/bin/env python3
"""Check runtime provenance and pins. Use --nix to check locked nixpkgs metadata too."""

import argparse
import base64
import binascii
import datetime
import json
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
INVENTORY = "platform/source-inventory.json"
FIELDS = {
    "upstream-image": {"imageName": "text", "version": "text", "imageDigest": "digest", "sha256": "sri", "archiveHash": "sri"},
    "source-recipe": {"version": "text", "sourceHash": "sri", "cargoHash": "sri"},
    "nixpkgs-pinned": {"webvaultVersion": "text"},
    "ci-release": {"revision": "revision", "node": "text", "web": "hex", "cms": "hex"},
}
KINDS = {*FIELDS, "nixpkgs"}
# Runtime scope includes optional platform modules and operator backup tooling.
REQUIRED = {"postgresql", "nginx", "headscale", "keycloak", "node", "website-and-cms", "website-and-cms-production",
            "vaultwarden", "webvault", "windmill", "documenso", "k3s", "podman", "restic", "openssh"}
PROVENANCE = {"fromSource", "binaryBytecode", "binaryNativeCode", "binaryFirmware", "obfuscatedCode"}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key}")
        result[key] = value
    return result


def read_json(path):
    return json.loads(path.read_text(), object_pairs_hook=unique_object)


def local_path(root, name):
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise ValueError("expected a repository-relative path")
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError(f"missing or out-of-tree file {name}")
    return path


def valid_value(value, kind):
    if not isinstance(value, str):
        return False
    if kind == "sri":
        try:
            return value.startswith("sha256-") and len(base64.b64decode(value[7:], validate=True)) == 32
        except (ValueError, binascii.Error):
            return False
    patterns = {"text": r"[^\s]+", "digest": r"sha256:[0-9a-f]{64}", "revision": r"[0-9a-f]{40}", "hex": r"[0-9a-f]{64}"}
    return re.fullmatch(patterns[kind], value) is not None


def validate_component(root, row, today):
    errors = []
    name = row.get("id", "<missing>")
    kind = row.get("kind")
    if kind not in KINDS:
        return [f"{name}: unknown kind"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]*", name):
        errors.append(f"{name}: invalid id")
    if not isinstance(row.get("owner"), str) or not row["owner"].strip():
        errors.append(f"{name}: owner required")
    pin = row.get("pin", {})
    if kind == "nixpkgs":
        if not isinstance(pin, dict) or set(pin) != {"package"} or not re.fullmatch(r"[a-zA-Z0-9_]+", str(pin.get("package", ""))):
            errors.append(f"{name}: invalid nixpkgs package")
        if row.get("provenance") not in PROVENANCE:
            errors.append(f"{name}: invalid nixpkgs provenance")
    else:
        try:
            if not isinstance(pin, dict) or set(pin) != {"file"}:
                raise ValueError("invalid pin reference")
            data = read_json(local_path(root, pin["file"]))
            if not isinstance(data, dict):
                raise ValueError("pin must be a JSON object")
            fields = FIELDS[kind]
            if kind == "upstream-image":
                if ("sha256" in data) == ("archiveHash" in data):
                    errors.append(f"{name}: require exactly one image archive hash")
                fields = {key: value for key, value in fields.items() if key not in ("sha256", "archiveHash") or key in data}
            for field, value_kind in fields.items():
                if not valid_value(data.get(field), value_kind):
                    errors.append(f"{name}: invalid {field} in {pin['file']}")
        except (ValueError, OSError, TypeError) as error:
            errors.append(f"{name}: invalid pin: {error}")
    bindings = row.get("bindings")
    if not isinstance(bindings, dict) or not bindings:
        errors.append(f"{name}: source bindings required")
    else:
        for file, fragments in bindings.items():
            try:
                content = local_path(root, file).read_text()
                # Ignore full-line comments so a removed binding cannot be kept in a comment.
                code = "\n".join(line for line in content.splitlines() if not line.lstrip().startswith("#"))
                if not isinstance(fragments, list) or not fragments or not all(isinstance(x, str) and x.strip() and x in code for x in fragments):
                    errors.append(f"{name}: source binding missing in {file}")
            except (ValueError, OSError) as error:
                errors.append(f"{name}: invalid binding: {error}")
    needs_exception = kind in {"upstream-image", "ci-release"} or (
        kind == "nixpkgs" and row.get("provenance") != "fromSource"
    )
    exception = row.get("exception")
    if needs_exception and not exception:
        errors.append(f"{name}: non-source input requires a reviewed exception")
    if exception is not None:
        try:
            if not isinstance(exception["reason"], str) or not exception["reason"].strip():
                raise ValueError("missing reason")
            reviewed = datetime.date.fromisoformat(exception["reviewed"])
            review_by = datetime.date.fromisoformat(exception["reviewBy"])
            if reviewed > today or review_by <= reviewed or review_by < today:
                raise ValueError("invalid or expired review dates")
        except (KeyError, TypeError, ValueError) as error:
            errors.append(f"{name}: invalid exception: {error}")
    return errors


def validate_coverage(root, rows):
    errors = []
    ids = [row["id"] for row in rows]
    if len(ids) != len(set(ids)):
        errors.append("duplicate component id")
    missing = REQUIRED - set(ids)
    if missing:
        errors.append("missing runtime components: " + ", ".join(sorted(missing)))
    pins = {row["pin"]["file"] for row in rows if row.get("kind") != "nixpkgs" and "file" in row.get("pin", {})}
    discovered = {p.relative_to(root).as_posix() for pattern in ("platform/**/image.json", "platform/**/release.json")
                  for p in root.glob(pattern)}
    discovered |= {"platform/website-release.json", "platform/website-release-prod.json"}
    if pins != discovered:
        errors.append("release pin coverage differs: " + ", ".join(sorted(pins ^ discovered)))
    return errors


def validate_metadata(rows, metadata, root=ROOT):
    errors = []
    expected = {row["id"]: row["provenance"] for row in rows if row["kind"] == "nixpkgs"}
    if set(metadata) != set(expected):
        errors.append("nixpkgs metadata component set differs from inventory")
    for name, provenance in expected.items():
        item = metadata.get(name, {})
        if not valid_value(item.get("version"), "text") or item.get("provenance") != [provenance]:
            errors.append(f"{name}: nixpkgs version or provenance differs from inventory")
    for row in rows:
        if "matches" not in row:
            continue
        try:
            match = row["matches"]
            pinned = read_json(local_path(root, match["file"]))[match["field"]]
            if metadata[row["id"]]["version"] != pinned:
                errors.append(f"{row['id']}: nixpkgs version differs from release pin")
        except (KeyError, TypeError, ValueError, OSError):
            errors.append(f"{row['id']}: invalid matching version reference")
    return errors


def nix_metadata(root):
    # Fetch only the locked nixpkgs source. Evaluation instantiates no builds.
    expr = """
      let lock = builtins.fromJSON (builtins.readFile (builtins.toPath %s));
          src = builtins.fetchTree (builtins.removeAttrs lock.nodes.nixpkgs.locked [ "lastModified" ]);
          pkgs = import src { system = "x86_64-linux"; config = {}; overlays = []; };
      in import (builtins.toPath %s) { inherit pkgs; }
    """ % (json.dumps(str(root / "platform/flake.lock")), json.dumps(str(root / "platform/source-inventory.nix")))
    result = subprocess.run(
        ["nix", "eval", "--offline", "--no-write-lock-file", "--impure", "--json", "--expr", expr],
        capture_output=True, text=True, timeout=120, check=True,
    )
    return json.loads(result.stdout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nix", action="store_true", help="also evaluate cached locked nixpkgs metadata offline")
    args = parser.parse_args()
    try:
        inventory = read_json(ROOT / INVENTORY)
        if inventory["schemaVersion"] != 1 or not isinstance(inventory["components"], list):
            raise ValueError("unsupported inventory schema")
        rows = inventory["components"]
        if not rows or len({row["id"] for row in rows}) != len(rows):
            raise ValueError("empty inventory or duplicate component id")
        errors = validate_coverage(ROOT, rows)
        errors.extend(error for row in rows for error in validate_component(ROOT, row, datetime.datetime.now(datetime.timezone.utc).date()))
        if args.nix and not errors:
            metadata = nix_metadata(ROOT)
            errors.extend(validate_metadata(rows, metadata))
            if not errors:
                for name, item in sorted(metadata.items()):
                    print(f"{name}: {item['version']} ({', '.join(item['provenance'])})")
        if errors:
            print("\n".join(errors), file=sys.stderr)
            return 1
        print(f"PASS: {len(rows)} runtime inventory entries")
        return 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("FAIL: inventory or offline nixpkgs metadata unavailable or invalid", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
