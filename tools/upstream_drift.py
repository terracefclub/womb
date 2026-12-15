#!/usr/bin/env python3
"""Compare inventory pins with a bounded window of official upstream releases."""

import argparse
import json
import re
import subprocess
import sys

from source_inventory import ROOT, INVENTORY, local_path, nix_metadata, read_json, validate_metadata

# Only these upstreams may be queried. PostgreSQL publishes Git tags on its
# official GitHub mirror. All other projects publish GitHub releases.
UPSTREAMS = {
    "webvault": ("dani-garcia/bw_web_builds", "releases"),
    "vaultwarden": ("dani-garcia/vaultwarden", "releases"),
    "windmill": ("windmill-labs/windmill", "releases"),
    "documenso": ("documenso/documenso", "releases"),
    "keycloak": ("keycloak/keycloak", "releases"),
    "headscale": ("juanfont/headscale", "releases"),
    "node": ("nodejs/node", "releases"),
    "postgresql": ("postgres/postgres", "tags"),
}


def version_key(value, component):
    if not isinstance(value, str):
        return None
    pattern = r"([0-9]+)\.([0-9]+)" if component == "postgresql" else r"v?([0-9]+)\.([0-9]+)\.([0-9]+)"
    match = re.fullmatch(pattern, value)
    return tuple(map(int, match.groups())) if match else None


def tag_version(tag, component):
    if not isinstance(tag, str):
        return None
    if component == "postgresql":
        match = re.fullmatch(r"REL_([0-9]+)_([0-9]+)", tag)
        return ".".join(match.groups()) if match else None
    return tag.removeprefix("v") if version_key(tag, component) else None


def installed_versions(root, rows, metadata):
    by_id = {row["id"]: row for row in rows}
    versions = {}
    for name in UPSTREAMS:
        row = by_id[name]
        if row["kind"] == "nixpkgs":
            versions[name] = metadata[name]["version"]
        else:
            pin = read_json(local_path(root, row["pin"]["file"]))
            versions[name] = pin["webvaultVersion" if name == "webvault" else "version"]
        if version_key(versions[name], name) is None:
            raise ValueError("unsupported installed version")
    return versions


def fetch_tags(component):
    repo, endpoint = UPSTREAMS[component]
    fields = "[.[].name]" if endpoint == "tags" else "[.[] | select(.draft == false and .prerelease == false) | .tag_name]"
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET",
         f"repos/{repo}/{endpoint}?per_page=100", "--jq", fields],
        capture_output=True, text=True, timeout=30, check=True,
    )
    tags = json.loads(result.stdout)
    if not isinstance(tags, list) or len(tags) > 100 or not all(isinstance(tag, str) for tag in tags):
        raise ValueError("invalid upstream response")
    return tags


def compare(component, installed, tags):
    installed_key = version_key(installed, component)
    if installed_key is None:
        return "installed-version-unrecognized", []
    releases = []
    for tag in tags:
        version = tag_version(tag, component)
        key = version_key(version, component)
        if key is not None:
            releases.append((key, version, tag))
    if not releases:
        return "upstream-version-unrecognized", []
    latest = max(releases)
    if latest[0] < installed_key:
        return "upstream-older-or-window-incomplete", [latest[1:]]
    if latest[0] == installed_key:
        return "no-newer-in-window", [latest[1:]]
    # Report the newest overall release and the newest in the installed major
    # when available. Every upgrade, including a patch, requires review.
    same_major = [release for release in releases if release[0][0] == installed_key[0]]
    selected = max(same_major) if same_major else None
    changes = []
    for release in (selected, latest):
        if release is None or release[0] <= installed_key:
            continue
        key = release[0]
        level = ("major" if key[0] != installed_key[0] else
                 "minor" if component != "postgresql" and key[1] != installed_key[1] else "patch")
        if (level, release[1], release[2]) not in changes:
            changes.append((level, release[1], release[2]))
    return "review", changes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        inventory = read_json(ROOT / INVENTORY)
        rows = inventory["components"]
        if inventory["schemaVersion"] != 1:
            raise ValueError("unsupported inventory")
        metadata = nix_metadata(ROOT)
        if validate_metadata(rows, metadata):
            raise ValueError("invalid locked metadata")
        versions = installed_versions(ROOT, rows, metadata)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print("FAIL: inventory or offline locked nixpkgs metadata unavailable or invalid", file=sys.stderr)
        return 1

    failed = False
    for component, installed in versions.items():
        repo, endpoint = UPSTREAMS[component]
        base = f"https://github.com/{repo}"
        try:
            status, releases = compare(component, installed, fetch_tags(component))
            links = []
            for release in releases:
                tag = release[-1]
                route = "tree" if endpoint == "tags" else "releases/tag"
                links.append(f"{'/'.join(release[:-1])} {base}/{route}/{tag}")
            print(f"{component} {installed}: {status}" + (" | " + " | ".join(links) if links else ""))
            if status != "no-newer-in-window":
                failed = True
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            # gh errors can contain credentials or other sensitive context.
            print(f"{component} {installed}: upstream-unavailable | {base}")
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
