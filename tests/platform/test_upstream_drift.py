#!/usr/bin/env python3
"""Offline tests for the upstream drift checker."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import upstream_drift as drift


class DriftTests(unittest.TestCase):
    def test_patch_and_major_are_reported_without_downgrade(self):
        status, releases = drift.compare("node", "24.21.0", ["v26.15.0", "v24.24.0", "v24.22.0"])
        self.assertEqual(status, "review")
        self.assertEqual(releases, [("minor", "24.24.0", "v24.24.0"), ("major", "26.15.0", "v26.15.0")])

    def test_postgresql_patch_and_major(self):
        status, releases = drift.compare("postgresql", "18.6", ["REL_19_0", "REL_18_7", "REL_19_RC1"])
        self.assertEqual(status, "review")
        self.assertEqual(releases, [("patch", "18.7", "REL_18_7"), ("major", "19.0", "REL_19_0")])

    def test_no_newer_requires_matching_stable_version(self):
        self.assertEqual(drift.compare("keycloak", "26.8.1", ["nightly", "26.8.1"])[0], "no-newer-in-window")
        self.assertEqual(drift.compare("keycloak", "26.8.2", ["26.8.1"])[0], "upstream-older-or-window-incomplete")
        self.assertEqual(drift.compare("keycloak", "26.8.1", ["nightly", "26.9.0-rc1"])[0],
                         "upstream-version-unrecognized")

    def test_major_only_does_not_suggest_downgrade(self):
        status, releases = drift.compare("headscale", "0.29.6", ["v0.28.0", "v1.0.0"])
        self.assertEqual((status, releases), ("review", [("major", "1.0.0", "v1.0.0")]))

    def test_upstream_calls_are_allowlisted_read_only_and_bounded(self):
        with patch.object(drift.subprocess, "run") as run:
            run.return_value.stdout = json.dumps(["v0.29.8"])
            self.assertEqual(drift.fetch_tags("headscale"), ["v0.29.8"])
            args = run.call_args.args[0]
            self.assertEqual(args[:6], ["gh", "api", "--hostname", "github.com", "--method", "GET"])
            self.assertIn("repos/juanfont/headscale/releases?per_page=100", args)
            self.assertEqual(run.call_args.kwargs["timeout"], 30)
            with self.assertRaises(KeyError):
                drift.fetch_tags("https://example.invalid")
            self.assertEqual(run.call_count, 1)

    def test_invalid_response_fails_closed(self):
        with patch.object(drift.subprocess, "run") as run:
            for payload in ('{}', '["ok", 3]', 'not json', json.dumps(["v1.0.0"] * 101)):
                run.return_value.stdout = payload
                with self.assertRaises(ValueError):
                    drift.fetch_tags("windmill")

    def test_installed_versions_use_inventory_and_locked_metadata(self):
        metadata = {name: {"version": version} for name, version in {
            "keycloak": "7.8.9", "headscale": "0.4.2", "node": "24.1.2", "postgresql": "18.3",
        }.items()}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [{"id": name, "kind": "nixpkgs"} for name in metadata]
            for name, field, version in (
                ("webvault", "webvaultVersion", "2026.2.1"),
                ("vaultwarden", "version", "1.2.3"),
                ("windmill", "version", "1.4.5"),
                ("documenso", "version", "v2.3.4"),
            ):
                filename = name + ".json"
                (root / filename).write_text(json.dumps({field: version}))
                rows.append({"id": name, "kind": "release", "pin": {"file": filename}})
            versions = drift.installed_versions(root, rows, metadata)
            self.assertEqual(versions, {
                "webvault": "2026.2.1", "vaultwarden": "1.2.3", "windmill": "1.4.5",
                "documenso": "v2.3.4", "keycloak": "7.8.9", "headscale": "0.4.2",
                "node": "24.1.2", "postgresql": "18.3",
            })


if __name__ == "__main__":
    unittest.main()
