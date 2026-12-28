"""Synthetic tests of closure and Docker archive audit receipts and their release gate."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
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

    def staged_scan(self, drift=False, archive_db=DATABASE, omit_runtime=False, hook=None):
        db = self.work / "db"
        db.write_bytes(b"offline database fixture")
        image = self.work / "recorded-image"
        image.write_bytes(gzip.compress(b"docker save fixture"))
        out = self.work / "receipts"
        args = argparse.Namespace(closure=STORE, tools=Path(TOOLS), output=out,
                                  db_archive=db, db_sha256=sha(db.read_bytes()),
                                  archive=image, archive_sha256=sha(image.read_bytes()),
                                  unversioned=[hook[44:]] if hook else None)
        commands = []

        def execute(command, env, work, output=None, timeout=180):
            self.assertTrue(Path(env["HOME"]).is_relative_to(work))
            executable, *arguments = [str(v) for v in command]
            commands.append(arguments)
            if Path(executable).name == "nix":
                self.assertEqual(arguments, ["path-info", "--offline", "--recursive", "--json", STORE])
                data = {STORE: {"narHash": NAR, "narSize": 1 + (drift and "-after" in output.name),
                                "references": []}}
                if hook:
                    data[STORE]["references"] = [hook]
                    data[hook] = {"narHash": NAR, "narSize": 1, "references": []}
            elif Path(executable).name == "sbomnix":
                output = Path(arguments[-1])
                data = {"bomFormat": "CycloneDX", "components": [
                    {"name": "app", "version": "1.0", "properties": [
                        {"name": "nix:output_path", "value": EXTRA_OUTPUT},
                        {"name": "nix:output_path", "value": EXTRA_OUTPUT},
                    ]},
                ]}
                if not omit_runtime:
                    data["metadata"] = {"component": {"name": "app", "version": "1.0", "properties": [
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

    def test_a_shared_database_directory_imports_each_pin_once(self):
        archive = self.work / "db.tar.zst"
        imports = []

        def execute(command, env, work, output=None, timeout=180):
            imports.append(env["GRYPE_DB_CACHE_DIR"])

        def load(content, pin=None):
            archive.write_bytes(content)
            args = argparse.Namespace(db_archive=archive, db_sha256=sha(pin or content),
                                      db_dir=self.work / ".scan-db")
            audit["import_database"](args, Path(TOOLS), {}, self.work)

        with patch.dict(audit["import_database"].__globals__, {"run": execute}):
            load(b"first database")
            load(b"first database")
            self.assertEqual(imports, [str(self.work / ".scan-db" / "db")])
            load(b"second database")
            self.assertEqual(len(imports), 2)
            # The archive is still checked against its pin when nothing is imported.
            with self.assertRaises(ValueError):
                load(b"tampered", pin=b"second database")

    def test_complete_run_binds_reports_and_counts_archive_separately(self):
        out, commands = self.staged_scan()
        receipt = json.loads((out / "summary.json").read_text())
        self.assertFalse(receipt["closure"]["blocked"])
        self.assertEqual(receipt["closure"]["coveredRuntimePaths"], 1)
        self.assertEqual(receipt["closure"]["additionalOutputPaths"], 1)
        self.assertTrue(receipt["archive"]["blocked"])
        self.assertEqual(receipt["archive"]["reportSha256"], sha((out / "archive.grype.json").read_bytes()))
        self.assertEqual(len([c for c in commands if c[0] == "path-info"]), 2)

    def test_exempt_runtime_path_receipt_still_verifies(self):
        out, _ = self.staged_scan(hook="/nix/store/" + "d" * 32 + "-strip.sh")
        closure = json.loads((out / "summary.json").read_text())["closure"]
        self.assertEqual((closure["runtimePaths"], closure["coveredRuntimePaths"],
                          closure["exemptRuntimePaths"], closure["unversioned"]), (2, 1, 1, ["strip.sh"]))
        audit["audited_findings"](out)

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
        document = {"bomFormat": "CycloneDX", "components": [{"name": "app", "version": "1.0"}]}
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


class RewriteTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.helpers = runpy.run_path(str(ROOT / "tools/nix-runtime-closure"))
        self.identity = self.helpers["identity"]
        self.old_root = "/nix/store/" + "a" * 32 + "-windmill-runtime-1.917.0"
        self.new_root = "/nix/store/" + "b" * 32 + "-windmill-runtime-1.917.0"
        self.old_app = "/nix/store/" + "a" * 32 + "-app-1.0"
        self.new_app = "/nix/store/" + "b" * 32 + "-app-1.0"
        self.old = self.sbom(self.old_root, self.old_app, versioned=True)
        self.new = self.sbom(self.new_root, self.new_app, versioned=False)

    @staticmethod
    def sbom(root, app, versioned):
        def properties(path):
            return [{"name": "nix:output_path", "value": path}]
        component = {"name": "app-1.0", "version": "", "purl": "pkg:nix/app-1.0",
                     "properties": properties(app)}
        if versioned:
            component.update(name="app", version="1.0", purl="pkg:nix/app@1.0",
                             cpe="cpe:2.3:a:app:app:1.0:*:*:*:*:*:*:*")
        return {"bomFormat": "CycloneDX", "components": [component],
                "metadata": {"component": {"name": "windmill-runtime", "properties": properties(root)}}}

    def enrich(self):
        return audit["rewrite_sbom"](self.old, self.new, self.old_root, self.new_root,
                                     {self.old_root, self.old_app}, {self.new_root, self.new_app},
                                     self.identity)

    def test_preserves_originals_and_runtime_paths(self):
        enriched = self.enrich()
        component, = enriched["components"]
        self.assertEqual(component["purl"], "pkg:nix/app@1.0")
        self.assertEqual(component["cpe"], self.old["components"][0]["cpe"])
        self.assertEqual(component["properties"], self.new["components"][0]["properties"])
        self.assertEqual(self.new["components"][0]["version"], "")

    def test_reads_a_percent_encoded_versionless_purl(self):
        paths = {path: path.replace("app-1.0", "app-1.0+k3s1") for path in (self.old_app, self.new_app)}
        for document, old, versioned in ((self.old, self.old_app, True), (self.new, self.new_app, False)):
            component, = document["components"]
            component["properties"][0]["value"] = paths[old]
            if not versioned:
                component.update(name="app-1.0+k3s1", purl="pkg:nix/app-1.0%2Bk3s1")
        self.old_app, self.new_app = paths.values()
        component, = self.enrich()["components"]
        self.assertEqual(component["purl"], "pkg:nix/app@1.0")

    def test_rejects_missing_or_conflicting_cpe(self):
        component = self.new["components"][0]
        component["cpe"] = "cpe:2.3:a:app:app:9.9:*:*:*:*:*:*:*"
        with self.assertRaises(ValueError):
            self.enrich()
        component.pop("cpe")
        self.old["components"][0].pop("cpe")
        with self.assertRaises(ValueError):
            self.enrich()

    def test_rejects_missing_ambiguous_and_conflicting_identity(self):
        peer, = self.old["components"]
        peer.pop("purl")
        with self.assertRaises(ValueError):
            self.enrich()
        peer["purl"] = "pkg:nix/app@1.0"
        self.old["components"].append(dict(peer))
        with self.assertRaises(ValueError):
            self.enrich()
        self.old["components"].pop()
        self.new["components"][0].update(version="2.0", purl="pkg:nix/app@2.0")
        with self.assertRaises(ValueError):
            self.enrich()
        self.new["components"][0].update(version=0)
        with self.assertRaises(ValueError):
            self.enrich()

    def test_rejects_unpaired_and_duplicate_basenames(self):
        for path in ("/nix/store/" + "c" * 32 + "-different-1.0",
                     "/nix/store/" + "c" * 32 + "-app-1.0"):
            with self.assertRaises(ValueError):
                audit["rewrite_sbom"](self.old, self.new, self.old_root, self.new_root,
                                      {self.old_root, self.old_app, path}, {self.new_root, self.new_app},
                                      self.identity)

    def test_a_renamed_dependency_keeps_only_its_own_version(self):
        old_lib, new_lib = ("/nix/store/" + c * 32 + f"-lib-1.{n}" for c, n in (("a", 0), ("b", 1)))

        def component(path, version):
            return {"name": "lib", "version": version, "purl": f"pkg:nix/lib@{version}",
                    "properties": [{"name": "nix:output_path", "value": path}]}

        self.old["components"].append(component(old_lib, "1.0"))
        self.new["components"].append(component(new_lib, "1.1"))

        def enrich(**options):
            return audit["rewrite_sbom"](self.old, self.new, self.old_root, self.new_root,
                                         {self.old_root, self.old_app, old_lib},
                                         {self.new_root, self.new_app, new_lib}, self.identity, **options)

        with self.assertRaises(ValueError):
            enrich()
        renamed = [["lib-1.0", "lib-1.1"]]
        self.assertEqual(enrich(renamed=renamed)["components"][1]["version"], "1.1")
        self.new["components"][1]["version"] = ""
        with self.assertRaises(ValueError):
            enrich(renamed=renamed)

    def test_outputs_sharing_a_name_must_share_an_identity(self):
        old_lib, old_twin, new_lib, new_twin = ("/nix/store/" + c * 32 + "-lib-1.0" for c in "acbd")

        def component(path, version):
            return {"name": "lib", "version": version, "purl": f"pkg:nix/lib@{version}",
                    "cpe": f"cpe:2.3:a:lib:lib:{version}:*:*:*:*:*:*:*",
                    "properties": [{"name": "nix:output_path", "value": path}]}

        def unversioned(path):
            return {"name": "lib-1.0", "version": "", "purl": "pkg:nix/lib-1.0",
                    "properties": [{"name": "nix:output_path", "value": path}]}

        self.old["components"] += [component(old_lib, "1.0"), component(old_twin, "1.0")]
        self.new["components"] += [unversioned(new_lib), unversioned(new_twin)]

        def enrich():
            return audit["rewrite_sbom"](self.old, self.new, self.old_root, self.new_root,
                                         {self.old_root, self.old_app, old_lib, old_twin},
                                         {self.new_root, self.new_app, new_lib, new_twin}, self.identity)

        self.assertEqual([c["version"] for c in enrich()["components"]], ["1.0"] * 3)
        self.old["components"][2] = component(old_twin, "0.9")
        with self.assertRaises(ValueError):
            enrich()

    def test_a_package_root_takes_its_original_version(self):
        identity = {"name": "windmill-runtime", "version": "1.0", "purl": "pkg:nix/windmill-runtime@1.0",
                    "cpe": "cpe:2.3:a:w:w:1.0:*:*:*:*:*:*:*"}
        self.old["metadata"]["component"].update(identity)
        self.new["metadata"]["component"].update(name="windmill-runtime-1.917.0", version="",
                                                 purl="pkg:nix/windmill-runtime-1.917.0")
        self.assertEqual(self.enrich()["metadata"]["component"]["version"], "1.0")

    def test_replay_rejects_tamper_or_unexplained_version(self):
        def write(name, value, indent=None):
            path = self.work / name
            path.write_text(json.dumps(value, indent=indent) + "\n")
            return sha(path.read_bytes())

        enriched = self.enrich()
        rewrite = {"beforeRoot": self.old_root, "rewrittenRoot": self.new_root}
        for label, root, app, doc in (
            ("before-rewrite", self.old_root, self.old_app, self.old),
            ("rewritten", self.new_root, self.new_app, self.new),
        ):
            records = {root: {"narHash": NAR, "narSize": 1, "references": [app]},
                       app: {"narHash": NAR, "narSize": 1, "references": []}}
            evidence = audit["inventory_evidence"](root, records, self.helpers)
            rewrite[label] = {
                "inventory": evidence,
                "pathsSha256": write(f"closure.{label}.paths.json", records),
                "rawSbomSha256": write(f"closure.{label}.raw.cdx.json", doc),
            }
        closure = {**rewrite["rewritten"]["inventory"], "components": 1,
                   "coveredRuntimePaths": 2, "additionalOutputPaths": 0, "rewrite": rewrite,
                   "sbomSha256": write("closure.cdx.json", enriched, indent=2)}
        audit["replay_rewrite"](self.work, closure, enriched, self.helpers)
        enriched["components"][0]["version"] = "2.0"
        closure["sbomSha256"] = write("closure.cdx.json", enriched, indent=2)
        with self.assertRaises(ValueError):
            audit["replay_rewrite"](self.work, closure, enriched, self.helpers)
        write("closure.before-rewrite.raw.cdx.json", {})
        with self.assertRaises(ValueError):
            audit["replay_rewrite"](self.work, closure, enriched, self.helpers)

    def test_versionless_non_root_fails_without_enrichment(self):
        with self.assertRaises(ValueError):
            audit["versioned_sbom"](self.new, self.identity(self.new_root), self.identity)
        self.new["components"][0]["version"] = "1.0"
        audit["versioned_sbom"](self.new, self.identity(self.new_root), self.identity)
        with self.assertRaises(ValueError):
            audit["versioned_sbom"](self.new, self.identity(self.old_root), self.identity)


gate = runpy.run_path(str(ROOT / "tools/closure-release-gate.py"))
TODAY = date(2026, 12, 22)


def entry(scopes=("closure", "archive"), days=30, **changes):
    value = {"advisory": "CVE-2026-12345", "packageType": "nix", "package": "app", "version": "1.0",
             "severity": "HIGH", "scopes": list(scopes), "reason": "Synthetic: the fix is applied to the packaged source.",
             "evidence": ["docs/synthetic.md"], "expires": (TODAY + timedelta(days=days)).isoformat()}
    value.update(changes)
    return value


class GateTests(unittest.TestCase):
    receipt = CompareTests.receipt
    vulnerability = CompareTests.vulnerability

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.private = Path(work.name)
        high = self.vulnerability("CVE-2026-12345", "high")
        self.directory, _ = self.receipt("audit", closure_matches=[high], archive_matches=[high])

    def test_windmill_exceptions_are_valid(self):
        path = ROOT / "platform/windmill/source/vulnerability-exceptions.json"
        accepted, _ = gate["load_exceptions"](path, date.today())
        self.assertTrue(accepted)

    def exceptions(self, *entries, **document):
        path = self.private / "exceptions.json"
        path.write_text(json.dumps({"schemaVersion": 1, "exceptions": list(entries), **document}))
        return path

    def judge(self, *entries, today=TODAY):
        return gate["judge"](self.directory, self.exceptions(*entries), today)

    def test_patched_closure_finding_needs_no_entry_and_makes_one_stale(self):
        patched = frozenset({("CVE-2026-12345", "nix", "app", "1.0")})
        indexed = {"closure": {("CVE-2026-12345", "nix", "app", "1.0"): ("HIGH", False)}}
        verdict = gate["judge_index"](indexed, {}, self.exceptions(), TODAY, patched)
        self.assertTrue(verdict["passed"])
        self.assertEqual(len(verdict["scopes"]["closure"]["patched"]), 1)
        self.assertFalse(gate["judge_index"](indexed, {}, self.exceptions(entry(scopes=["closure"])), TODAY, patched)["passed"])
        archive = {"archive": indexed["closure"]}
        self.assertFalse(gate["judge_index"](archive, {}, self.exceptions(), TODAY, patched)["passed"])

    def test_patched_needs_every_path_of_that_version(self):
        fix = {"package": "glibc", "version": "2.44-94", "advisories": ["CVE-2026-12345"],
               "paths": [f"/nix/store/{'a' * 32}-glibc-2.44-94", f"/nix/store/{'a' * 32}-glibc-2.44-94-bin"]}
        old = f"/nix/store/{'b' * 32}-glibc-2.44-94"
        other = f"/nix/store/{'c' * 32}-glibc-locales-2.44-94"
        work = self.private / "proof"
        work.mkdir()

        def proven(paths, rewrite=True):
            closure = {"rewrite": {}} if rewrite else {}
            (work / "summary.json").write_text(json.dumps({"closure": closure}))
            (work / "closure.rewritten.paths.json").write_text(json.dumps(dict.fromkeys(paths, {})))
            return gate["proven_patched"](work, [fix])

        key = ("CVE-2026-12345", "nix", "glibc", "2.44-94")
        self.assertEqual(proven([fix["paths"][0], other]), {key})
        self.assertEqual(proven([*fix["paths"], old]), set())
        self.assertEqual(proven([old]), set())
        self.assertEqual(proven([other]), set())
        self.assertEqual(proven(fix["paths"], rewrite=False), set())

    def test_every_scope_needs_its_own_coverage(self):
        self.assertTrue(self.judge(entry())["passed"])
        verdict = self.judge(entry(scopes=["closure"]))
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["scopes"]["archive"]["unexceptedCount"], 1)
        self.assertFalse(self.judge()["passed"])

    def test_raw_totals_stay_visible(self):
        verdict = self.judge(entry())
        self.assertEqual(verdict["scopes"]["closure"]["findings"]["HIGH"], 1)
        self.assertTrue(verdict["scopes"]["closure"]["blocked"])
        self.assertEqual(verdict["scopes"]["closure"]["excepted"], 1)

    def test_expiry_blocks_on_the_day_and_long_horizons_are_refused(self):
        verdict = self.judge(entry(days=10), today=TODAY + timedelta(days=10))
        self.assertFalse(verdict["passed"])
        self.assertEqual(verdict["scopes"]["closure"]["expired"][0]["advisory"], "CVE-2026-12345")
        with self.assertRaises(ValueError):
            self.judge(entry(days=gate["MAX_DAYS"] + 1))

    def test_stale_or_different_version_entries_fail(self):
        verdict = self.judge(entry(), entry(advisory="CVE-2026-99999"))
        self.assertFalse(verdict["passed"])
        self.assertEqual({row["advisory"] for row in verdict["stale"]}, {"CVE-2026-99999"})
        self.assertFalse(self.judge(entry(version="1.1"))["passed"])

    def test_rejects_blanket_duplicate_and_unjustified_entries(self):
        for bad in (entry(advisory="*"), entry(package=""), entry(version=""), entry(reason="ok"),
                    entry(evidence=[]), entry(scopes=[]), entry(scopes=["all"]), entry(extra=True)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.judge(bad)
        with self.assertRaises(ValueError):
            self.judge(entry(), entry(scopes=["closure"]))

    def test_escalation_needs_a_new_review_and_the_subject_is_reported(self):
        critical = self.vulnerability("CVE-2026-12345", "critical")
        self.directory, _ = self.receipt("escalated", closure_matches=[critical], archive_matches=[critical])
        self.assertFalse(self.judge(entry())["passed"])
        verdict = self.judge(entry(severity="CRITICAL"))
        self.assertTrue(verdict["passed"])
        self.assertEqual(verdict["subject"]["archiveSha256"], "c" * 64)

    def test_medium_findings_cannot_carry_an_exception(self):
        medium = self.vulnerability("CVE-2026-12345", "medium")
        self.directory, _ = self.receipt("medium", closure_matches=[medium], archive_matches=[medium])
        self.assertFalse(self.judge(entry())["passed"])
        self.assertTrue(self.judge()["passed"])

    def test_cli_exit_codes(self):
        for entries, expected in (([entry(days=400)], 2), ([], 1)):
            path = self.exceptions(*entries)
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(gate["main"](["--audit", str(self.directory), "--exceptions", str(path)]),
                                 expected)


SCAN = runpy.run_path(str(ROOT / "tools/service-scan.py"))


class ServiceScanTest(unittest.TestCase):
    receipt = CompareTests.receipt
    vulnerability = CompareTests.vulnerability

    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.private = Path(work.name)

    def evaluate(self, matches, *entries):
        directory, _ = self.receipt(f"audit-{len(list(self.private.iterdir()))}", closure_matches=matches)
        (self.private / "nginx.json").write_text(json.dumps({"schemaVersion": 1, "exceptions": list(entries)}))
        return SCAN["evaluate"]("nginx", directory, TODAY, self.private)

    def test_only_unexcepted_critical_and_high_findings_block(self):
        low = self.vulnerability("CVE-2026-11111", "medium", fixed=True)
        high = self.vulnerability("CVE-2026-12345", "high")
        self.assertTrue(self.evaluate([low])["passed"])
        verdict = self.evaluate([low, high])
        self.assertFalse(verdict["passed"])
        self.assertIn("unexcepted: CVE-2026-12345 app 1.0", SCAN["describe"]("nginx", verdict))
        self.assertTrue(self.evaluate([high], entry(scopes=["closure"]))["passed"])
        self.assertFalse(self.evaluate([low], entry(scopes=["closure"]))["passed"])

    def test_image_audits_still_require_the_archive_scan(self):
        directory, _ = self.receipt("closure-only")
        path = self.private / "empty.json"
        path.write_text(json.dumps({"schemaVersion": 1, "exceptions": []}))
        with self.assertRaises(ValueError):
            gate["judge"](directory, path, TODAY)
        self.assertNotIn("archiveSha256", gate["judge"](directory, path, TODAY, closure_only=True)["subject"])
        image, _ = self.receipt("image", archive_matches=())
        with self.assertRaises(ValueError):
            gate["judge"](image, path, TODAY, closure_only=True)

    def test_committed_exception_files_are_valid(self):
        files = sorted(SCAN["EXCEPTIONS"].glob("*.json"))
        self.assertTrue(files)
        for path in files:
            accepted, _ = gate["load_exceptions"](path, date.today())
            self.assertTrue(all(scope == "closure" for scope, _ in accepted), path.name)


class UnversionedComponentTest(unittest.TestCase):
    def test_only_a_named_component_may_lack_a_version(self):
        report = {"bomFormat": "CycloneDX", "components": [{"name": "local-wrapper"}]}
        with patch.dict(audit["versioned_sbom"].__globals__,
                        {"sbom_components": lambda _: [(report["components"][0], False, {STORE})]}):
            with redirect_stderr(io.StringIO()), self.assertRaises(ValueError):
                audit["versioned_sbom"](report, "root", str)
            self.assertEqual(audit["versioned_sbom"](report, "root", str, {"local-wrapper"}), ["local-wrapper"])


class FailureKindTests(unittest.TestCase):
    def test_names_the_failure_and_exit_status_but_not_the_command(self):
        kind = audit["failure_kind"]
        self.assertEqual(kind(subprocess.CalledProcessError(9, ["tool", "secret"])), "CalledProcessError 9")
        self.assertEqual(kind(subprocess.TimeoutExpired(["tool", "secret"], 300)), "TimeoutExpired")
        self.assertEqual(kind(ValueError("secret")), "ValueError")

if __name__ == "__main__":
    unittest.main()
