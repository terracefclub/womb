"""Synthetic audit fixtures. These tests never launch Nix or a scanner."""
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch

tools = Path(__file__).resolve().parents[2] / "tools"
binary_audit = runpy.run_path(str(tools / "audit-windmill-elf.py"))
helpers = runpy.run_path(str(tools / "release-audit.py"))

LOCK = b'''version = 4
[[package]]
name = "windmill"
version = "1.917.0"
dependencies = ["dependency"]

[[package]]
name = "dependency"
version = "0.23.48"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "1111111111111111111111111111111111111111111111111111111111111111"

[[package]]
name = "inactive"
version = "1.0.0"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "2222222222222222222222222222222222222222222222222222222222222222"
'''
METADATA = {
    "format": 1,
    "packages": [
        {"name": "dependency", "version": "0.23.48", "source": "crates.io"},
        {"name": "windmill", "version": "1.917.0", "source": "local", "root": True, "dependencies": [0, 0]},
    ],
}
NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def report(target, identities, vulnerability=None):
    row = {"Type": "cargo", "Target": target,
           "Packages": [{"Name": name, "Version": version} for name, version in identities],
           "Vulnerabilities": [vulnerability] if vulnerability else []}
    return {"SchemaVersion": 2, "Trivy": {"Version": "0.77.0"}, "Results": [row]}


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.locked = helpers["cargo_lock_packages"](LOCK)
        self.metadata = copy.deepcopy(METADATA)
        self.lock_hash = binary_audit["sha"](LOCK)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)

    def compile_graph(self):
        return binary_audit["compiled_packages"](self.metadata, self.locked, "1.917.0", helpers)

    def write(self, filename, value):
        data = json.dumps(value).encode()
        (self.path / filename).write_bytes(data)
        return binary_audit["sha"](data)

    def scan_records(self):
        main = report("backend/Cargo.lock", [("windmill", "1.917.0"), ("inactive", "1.0.0")], {
            "VulnerabilityID": "CVE-2026-1000", "PkgName": "inactive", "InstalledVersion": "1.0.0",
            "Severity": "HIGH",
        })
        extra = report("Cargo.lock", [("dependency", "0.23.48")], {
            "VulnerabilityID": "CVE-2026-1001", "PkgName": "dependency", "InstalledVersion": "0.23.48",
            "Severity": "MEDIUM",
        })
        db = {"updated": NOW.isoformat(), "sha256": "b" * 64}
        evidence = {"coverage": {"cargo": {"omitted": []}},
                    "reportSha256": self.write("windmill-source.json", main),
                    "supplementalCargo": {"database": db, "lockSha256": self.lock_hash,
                                          "reportSha256": self.write("windmill-cargo-lock.json", extra)}}
        summary = {"database": db, "scanner": "c" * 64,
                   "windmillSource": {"version": "v1.917.0", "revision": "d" * 40,
                                      "files": {"backend/Cargo.lock": self.lock_hash}},
                   "results": {"windmill-source": evidence}}
        self.write("summary.json", summary)
        return summary

    def test_attaches_only_findings_in_auditable_graph(self):
        self.scan_records()
        _, _, rows = binary_audit["source_report"](self.path, self.lock_hash, self.locked, helpers, NOW)
        findings = binary_audit["correlate"](self.compile_graph(), rows, helpers)
        self.assertEqual([(v["advisory"], v["severity"]) for v in findings], [("CVE-2026-1001", "MEDIUM")])

    def test_rejects_tampered_report_and_wrong_lock(self):
        self.scan_records()
        check = binary_audit["source_report"]
        with self.assertRaises(ValueError):
            check(self.path, "a" * 64, self.locked, helpers, NOW)
        (self.path / "windmill-cargo-lock.json").write_text("{}")
        with self.assertRaises(ValueError):
            check(self.path, self.lock_hash, self.locked, helpers, NOW)

    def test_rejects_compiled_vendor_without_vendor_scan(self):
        self.metadata["packages"][0].update(name="deno_tls", source="local")
        self.locked["deno_tls", "0.23.48"] = {"": {}}
        with self.assertRaisesRegex(ValueError, "compiled vendor"):
            self.compile_graph()

    def test_rejects_missing_scanner_coverage(self):
        self.scan_records()
        _, _, rows = binary_audit["source_report"](self.path, self.lock_hash, self.locked, helpers, NOW)
        with self.assertRaises(ValueError):
            binary_audit["correlate"](self.compile_graph(), rows[:1], helpers)

    def test_rejects_ambiguous_identity_and_unbound_edge(self):
        self.metadata["packages"][0]["name"] = "inactive"
        self.metadata["packages"][0]["version"] = "1.0.0"
        with self.assertRaises(ValueError):
            self.compile_graph()
        self.metadata = copy.deepcopy(METADATA)
        self.locked["dependency", "0.23.48"]["git+example#"+ "e"*40] = {}
        with self.assertRaises(ValueError):
            self.compile_graph()

    def test_rejects_missing_metadata_and_wrong_root(self):
        self.metadata["packages"] = []
        with self.assertRaises(ValueError):
            self.compile_graph()
        self.metadata = copy.deepcopy(METADATA)
        del self.metadata["packages"][1]["root"]
        with self.assertRaises(ValueError):
            self.compile_graph()

    def test_rejects_wrapper_instead_of_elf(self):
        elf = self.path / "windmill"
        elf.write_bytes(b"#!/bin/sh\nexit 0\n" + b" " * 64)
        with patch.object(Path, "resolve", return_value=Path("/nix/store/example/bin/rust-audit-info")):
            with patch("subprocess.run") as extract:
                with self.assertRaisesRegex(ValueError, "ELF executable"):
                    binary_audit["embedded_inventory"](elf, Path("/fake/extractor"), helpers["require"])
                extract.assert_not_called()


if __name__ == "__main__":
    unittest.main()
