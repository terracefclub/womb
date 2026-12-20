"""Synthetic tests of closure and Docker archive audit receipts."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
import gzip
import hashlib
import io
import json
from pathlib import Path
import runpy
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
audit = runpy.run_path(str(ROOT / "tools/closure-sbom-audit.py"))
STORE = "/nix/store/" + "a" * 32 + "-app-1.0"
EXTRA_OUTPUT = "/nix/store/" + "c" * 32 + "-app-1.0-dev"
TOOLS = "/nix/store/" + "b" * 32 + "-terrace-closure-scanner"
NAR = "sha256-bKE12OWN/GwHYt0hxxNy7jqNYDHEGSKpDy6QzUMTXYg="
DATABASE = {"schemaVersion": 6, "built": "2026-12-20T00:00:00Z"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def report(matches=(), source="image", db=DATABASE):
    return {"descriptor": {"name": "grype", "version": "test", "db": db},
            "source": {"type": source}, "matches": list(matches)}


def match(severity, fixed=False):
    return {"vulnerability": {"severity": severity, "id": "TEST-1",
                              "fix": {"versions": ["1.1"] if fixed else []}},
            "artifact": {"type": "nix", "name": "app", "version": "1.0"}}


class ClosureSbomTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def test_scan_timeout_kills_owned_group_even_with_stubborn_descendant(self):
        script = """import signal, os, time
if not os.fork():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(1.4)
    open("survived", "w").close()
else:
    open("child", "w").write(str(os.getpid()))
    time.sleep(12)
"""
        with self.assertRaises(subprocess.TimeoutExpired):
            audit["run"]([sys.executable, "-c", script], {}, self.work, timeout=0.7)
        with self.assertRaises(ProcessLookupError):
            os.kill(int((self.work / "child").read_text()), 0)
        import time
        time.sleep(1.1)
        self.assertFalse((self.work / "survived").exists())

    def test_duplicate_findings_use_worst_severity_and_retain_fix(self):
        result = audit["findings"](report([match("Low", fixed=True), match("Critical")]), archive=True)
        self.assertEqual(result["findings"]["CRITICAL"], 1)
        self.assertEqual(sum(result["findings"].values()), 1)
        self.assertEqual(result["fixable"]["CRITICAL"], 1)
        self.assertTrue(result["blocked"])

    def test_closure_rejects_a_grype_report_from_another_source_type(self):
        with self.assertRaises(ValueError):
            audit["findings"](report(source="image"))

    def test_rejects_incomplete_or_suppressed_reports(self):
        for malformed in (report(source="file"), report(db={}), report(matches=[match("bogus")]),
                          {**report(), "matches": None}, {**report(), "ignoredMatches": [{}]}):
            with self.subTest(), self.assertRaises(ValueError):
                audit["findings"](malformed, archive=True)
        with self.assertRaises(ValueError):
            audit["sbom_coverage"]({"bomFormat": "CycloneDX", "components": []}, {sha(STORE.encode())}, sha)

    def test_archive_stages_uncompressed_bytes_only_after_pin_validation(self):
        original = b"synthetic Docker-save bytes"
        compressed = gzip.compress(original)
        archive, target = self.work / "image.tar.gz", self.work / "image.tar"
        archive.write_bytes(compressed)
        with self.assertRaises(ValueError):
            audit["stage_file"](archive, target, "0" * 64, audit["MAX_ARCHIVE"], decompress=True)
        self.assertFalse(target.exists())
        self.assertEqual(audit["stage_file"](archive, target, sha(compressed), audit["MAX_ARCHIVE"],
                                             decompress=True), sha(original))
        self.assertEqual(target.read_bytes(), original)

    def test_archives_reject_symlinks_and_truncation(self):
        compressed = gzip.compress(b"fixture")[:-5]
        source = self.work / "truncated"
        source.write_bytes(compressed)
        link = self.work / "link"
        link.symlink_to(source)
        with self.assertRaises(OSError):
            audit["stage_file"](link, self.work / "linked.tar", sha(compressed), audit["MAX_ARCHIVE"])
        with self.assertRaises(EOFError):
            audit["stage_file"](source, self.work / "truncated.tar", sha(compressed),
                                audit["MAX_ARCHIVE"], decompress=True)

    def test_private_environment_contains_no_inherited_credentials(self):
        with patch.dict("os.environ", {"GRYPE_DB_AUTO_UPDATE": "true", "HTTPS_PROXY": "secret",
                                       "AWS_ACCESS_KEY_ID": "secret"}):
            env = audit["scanner_environment"](Path(TOOLS), self.work)
        self.assertEqual(env["GRYPE_DB_AUTO_UPDATE"], "false")
        self.assertNotIn("HTTPS_PROXY", env)
        self.assertNotIn("AWS_ACCESS_KEY_ID", env)
        for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "GRYPE_DB_CACHE_DIR", "TMPDIR"):
            directory = Path(env[key])
            self.assertEqual(directory.parent, self.work)
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)

    def staged_scan(self, drift=False, archive_db=DATABASE, omit_runtime=False):
        db = self.work / "db"
        db.write_bytes(b"offline database fixture")
        image = self.work / "recorded-image"
        image.write_bytes(gzip.compress(b"docker save fixture"))
        out = self.work / "receipts"
        args = argparse.Namespace(closure=STORE, tools=Path(TOOLS), output=out,
                                  db_archive=db, db_sha256=sha(db.read_bytes()),
                                  archive=image, archive_sha256=sha(image.read_bytes()))
        commands = []

        def execute(command, env, work, output=None, timeout=180):
            self.assertTrue(Path(env["HOME"]).is_relative_to(work))
            executable, *arguments = [str(v) for v in command]
            commands.append(arguments)
            if Path(executable).name == "nix":
                self.assertEqual(arguments, ["path-info", "--offline", "--recursive", "--json", STORE])
                data = {STORE: {"narHash": NAR, "narSize": 1 + (drift and "-after" in output.name),
                                "references": []}}
            elif Path(executable).name == "sbomnix":
                output = Path(arguments[-1])
                data = {"bomFormat": "CycloneDX", "components": [
                    {"name": "app", "version": "1.0", "properties": [
                        {"name": "nix:output_path", "value": EXTRA_OUTPUT},
                        {"name": "nix:output_path", "value": EXTRA_OUTPUT},
                    ]},
                ]}
                if not omit_runtime:
                    data["metadata"] = {"component": {"name": "app", "properties": [
                        {"name": "nix:output_path", "value": STORE},
                    ]}}
            elif arguments[:2] == ["db", "import"]:
                return
            elif arguments[0].startswith("docker-archive:"):
                scanned = Path(arguments[0].removeprefix("docker-archive:"))
                self.assertEqual(scanned.read_bytes(), b"docker save fixture")
                data = report([match("High")], db=archive_db)
            else:
                self.assertTrue(arguments[0].startswith("sbom:"))
                data = report(source="sbom-file")
            output.write_text(json.dumps(data))

        with patch.dict(audit["scan"].__globals__, {"run": execute, "digest": lambda _: "0" * 64}):
            with patch.object(Path, "resolve", lambda p, **_: p), patch.object(Path, "is_file", return_value=True):
                with patch("os.access", return_value=True), patch("os.path.lexists", return_value=True):
                    if drift or archive_db != DATABASE or omit_runtime:
                        with self.assertRaises(ValueError):
                            audit["scan"](args)
                        self.assertFalse((out / "summary.json").exists())
                    else:
                        with redirect_stdout(io.StringIO()):
                            self.assertEqual(audit["scan"](args), 1)
        return out, commands

    def test_complete_run_binds_reports_and_counts_archive_separately(self):
        out, commands = self.staged_scan()
        receipt = json.loads((out / "summary.json").read_text())
        self.assertFalse(receipt["closure"]["blocked"])
        self.assertEqual(receipt["closure"]["coveredRuntimePaths"], 1)
        self.assertEqual(receipt["closure"]["additionalOutputPaths"], 1)
        self.assertTrue(receipt["archive"]["blocked"])
        self.assertEqual(receipt["archive"]["reportSha256"], sha((out / "archive.grype.json").read_bytes()))
        self.assertEqual(len([c for c in commands if c[0] == "path-info"]), 2)

    def test_sbom_omission_fails_without_scanning_or_publishing_receipt(self):
        _, commands = self.staged_scan(omit_runtime=True)
        self.assertFalse(any(c[0].startswith(("sbom:", "docker-archive:")) for c in commands))

    def test_changed_closure_fails_without_publishing_receipt(self):
        self.staged_scan(drift=True)

    def test_changed_database_metadata_fails_without_receipt(self):
        self.staged_scan(archive_db={"schemaVersion": 6, "built": "2026-12-21T00:00:00Z"})


class CompareTests(unittest.TestCase):
    def setUp(self):
        private = tempfile.TemporaryDirectory()
        self.addCleanup(private.cleanup)
        self.private = Path(private.name)

    def receipt(self, name, closure_matches=(), archive_matches=None, db=DATABASE):
        directory = self.private / name
        directory.mkdir()
        document = {"bomFormat": "CycloneDX", "components": [{"name": "app"}]}
        sbom = directory / "closure.cdx.json"
        sbom.write_text(json.dumps(document))
        summary = {"schemaVersion": 1, "databaseArchiveSha256": "a" * 64,
                   "databaseMetadataSha256": sha(json.dumps(db, sort_keys=True,
                                                          separators=(",", ":")).encode()),
                   "toolsSha256": dict.fromkeys(("nix", "sbomnix", "grype"), "b" * 64)}
        for scope, matches in (("closure", closure_matches), ("archive", archive_matches)):
            if matches is None:
                continue
            archive = scope == "archive"
            raw = report(matches, source="image" if archive else "sbom-file", db=db)
            path = directory / f"{scope}.grype.json"
            path.write_text(json.dumps(raw))
            evidence = {"reportSha256": sha(path.read_bytes()), **audit["findings"](raw, archive=archive)}
            if archive:
                evidence.update(archiveSha256="c" * 64, dockerTarSha256="d" * 64)
            else:
                evidence.update(rootId="e" * 64, inventorySha256="f" * 64, runtimePaths=1,
                                totalNarBytes=64, components=1, sbomSha256=sha(sbom.read_bytes()))
            summary[scope] = evidence
        summary["blocked"] = any(summary[scope]["blocked"] for scope in ("closure", "archive") if scope in summary)
        (directory / "summary.json").write_text(json.dumps(summary))
        return directory, summary

    def vulnerability(self, advisory, severity, *, fixed=False, package="app"):
        row = match(severity, fixed)
        row["vulnerability"]["id"] = advisory
        row["artifact"]["name"] = package
        return row

    def test_compare_distinguishes_scopes_and_deduplicates_worst_severity(self):
        persistent_old = self.vulnerability("CVE-2026-12345", "high")
        persistent_new = self.vulnerability("CVE-2026-12345", "critical")
        duplicate = self.vulnerability("CVE-2026-12345", "low", fixed=True)
        removed = self.vulnerability("CVE-2026-22222", "medium")
        added = self.vulnerability("CVE-2026-33333", "high", package="/private/example")
        old, _ = self.receipt("old", [persistent_old, removed], [])
        new, _ = self.receipt("new", [persistent_new, duplicate, added], [removed])
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(audit["compare"](old, new), 1)
        self.assertNotIn("/private/", output.getvalue())
        scopes = json.loads(output.getvalue())["scopes"]
        closure = scopes["closure"]
        self.assertEqual(closure["added"]["findings"]["HIGH"], 1)
        self.assertEqual(closure["added"]["identifiers"], [])
        self.assertEqual(closure["removed"]["identifiers"][0]["advisory"], "CVE-2026-22222")
        self.assertEqual(closure["stillPresent"]["old"]["findings"]["HIGH"], 1)
        self.assertEqual(closure["stillPresent"]["new"]["fixable"]["CRITICAL"], 1)
        self.assertEqual(len(closure["stillPresent"]["identifiers"]), 1)
        self.assertEqual(scopes["archive"]["added"]["findings"]["MEDIUM"], 1)

    def test_cli_clean_comparison_runs_no_scanner(self):
        old, _ = self.receipt("old", [match("high")])
        new, _ = self.receipt("new")
        with patch.object(sys, "argv", [sys.argv[0], "--compare", str(old), str(new)]):
            with patch("subprocess.Popen", side_effect=AssertionError("unexpected process")):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(audit["main"](), 0)
        self.assertFalse(json.loads(output.getvalue())["blocked"])

    def test_cli_rejects_mismatched_receipts_silently(self):
        old, _ = self.receipt("old")
        new, summary = self.receipt("new")
        mutations = (
            ("database archive", lambda s: s.update(databaseArchiveSha256="c" * 64)),
            ("scanner tools", lambda s: s["toolsSha256"].update(grype="d" * 64)),
            ("missing scope", lambda s: s.pop("closure")),
            ("summary findings", lambda s: s["closure"]["findings"].update(LOW=1)),
            ("wrong report digest", lambda s: s["closure"].update(reportSha256="e" * 64)),
            ("wrong db metadata", lambda s: s.update(databaseMetadataSha256="f" * 64)),
        )
        pristine = json.dumps(summary)
        for label, mutate in mutations:
            with self.subTest(label=label):
                modified = json.loads(pristine)
                mutate(modified)
                (new / "summary.json").write_text(json.dumps(modified))
                with patch.object(sys, "argv", [sys.argv[0], "--compare", str(old), str(new)]):
                    with redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(audit["main"](), 2)
                self.assertEqual(output.getvalue(), "")
                self.assertEqual(err.getvalue(), "SBOM audit comparison incomplete; check the input receipts.\n")

    def test_different_private_database_paths_compare_without_rewriting_receipts(self):
        old_db = {**DATABASE, "status": {"valid": True, "path": "/audit/old/.scan-a1/db/6/vulnerability.db"}}
        new_db = {**DATABASE, "status": {"valid": True, "path": "/tmp/new/.scan-z2/db/6/vulnerability.db"}}
        old, old_summary = self.receipt("old", archive_matches=[], db=old_db)
        new, new_summary = self.receipt("new", archive_matches=[], db=new_db)
        self.assertNotEqual(old_summary["databaseMetadataSha256"], new_summary["databaseMetadataSha256"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(audit["compare"](old, new), 0)
        self.assertEqual(json.loads((old / "summary.json").read_text()), old_summary)
        self.assertEqual(json.loads((new / "summary.json").read_text()), new_summary)

        archive = new / "archive.grype.json"
        archive.write_text(json.dumps(report(db=old_db)))
        new_summary["archive"]["reportSha256"] = sha(archive.read_bytes())
        (new / "summary.json").write_text(json.dumps(new_summary))
        with self.assertRaises(ValueError):
            audit["compare"](old, new)

    def test_rejects_other_metadata_changes_or_invalid_status(self):
        status = {"valid": True, "path": "/audit/.scan-a1/db/6/vulnerability.db"}
        old_db = {**DATABASE, "status": status, "providers": ["provider-a"]}
        old, _ = self.receipt("old", db=old_db)
        cases = (
            {"providers": ["provider-b"]},
            {"built": "2026-12-22T00:00:00Z"},
            {"other": "changed"},
            {"status": {"valid": True}},
            {"status": {**status, "valid": False}},
            {"status": {**status, "valid": 1}},
            {"status": {**status, "path": " "}},
            {"status": {**status, "path": "/shared/db/6/vulnerability.db"}},
        )
        for number, changes in enumerate(cases):
            new, _ = self.receipt(f"new-{number}", db={**old_db, **changes})
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                audit["compare"](old, new)

    def test_rejects_fifo_and_symlink_receipt_inputs(self):
        old, _ = self.receipt("old")
        new, _ = self.receipt("new")
        item = new / "closure.grype.json"
        item.unlink()
        os.mkfifo(item)
        with self.assertRaises((OSError, ValueError)):
            audit["compare"](old, new)
        item.unlink()
        item.symlink_to(old / item.name)
        with self.assertRaises((OSError, ValueError)):
            audit["compare"](old, new)

    def test_rejects_unpaired_archive_and_ignored_results_even_with_valid_hash(self):
        old, _ = self.receipt("old")
        new, summary = self.receipt("new", archive_matches=[])
        with self.assertRaises(ValueError):
            audit["compare"](old, new)
        summary.pop("archive")
        raw = report(source="sbom-file")
        raw["ignoredMatches"] = [match("critical")]
        report_path = new / "closure.grype.json"
        report_path.write_text(json.dumps(raw))
        summary["closure"]["reportSha256"] = sha(report_path.read_bytes())
        (new / "summary.json").write_text(json.dumps(summary))
        with self.assertRaises(ValueError):
            audit["compare"](old, new)


if __name__ == "__main__":
    unittest.main()
