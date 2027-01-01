#!/usr/bin/env python3
"""Tests of the pull request comparison and the trunk tracking issue.

The findings are synthetic; the exception files and the release gate that judges
them are real. Run: python3 -B tools/test_service_scan.py
"""
import datetime
import json
from pathlib import Path
import runpy
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
SCAN = runpy.run_path(str(ROOT / "service-scan.py"))
ISSUE = runpy.run_path(str(ROOT / "service-scan-issue.py"))
LOCKS = runpy.run_path(str(ROOT / "lock-scan.py"))
REPORT = runpy.run_path(str(ROOT / "trunk-scan-report.py"))
TODAY = datetime.date(2026, 12, 25)
CURL = ("CVE-2026-0001", "nix", "curl", "8.0.0")
ZLIB = ("CVE-2026-0002", "nix", "zlib", "1.3")


def exception(key):
    advisory, kind, package, version = key
    return {"advisory": advisory, "packageType": kind, "package": package, "version": version,
            "severity": "HIGH", "scopes": ["closure"], "reason": "a synthetic reason long enough to pass the gate",
            "evidence": ["synthetic evidence"], "expires": "2027-01-20"}


def judge(found, excepted=(), root="root"):
    """The real gate over these findings and an exception file."""
    gate = SCAN["GATE"]["judge"].__globals__
    real = dict(gate["audit"])
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory)
        (path / "summary.json").write_text(json.dumps({"closure": {"rootId": root}, "databaseArchiveSha256": "db"}))
        (path / "exceptions.json").write_text(json.dumps(
            {"schemaVersion": 1, "exceptions": [exception(key) for key in excepted]}))
        gate["audit"]["audited_findings"] = lambda _: (None, {"closure": {key: ("HIGH", True) for key in found}}, None)
        try:
            return SCAN["GATE"]["judge"](path, path / "exceptions.json", TODAY, closure_only=True)
        finally:
            gate["audit"].update(real)


def new(head, base):
    return SCAN["introduced"]({"web": head}, {"web": base} if base else {})


class CompareTests(unittest.TestCase):
    def test_added_vulnerable_package_fails(self):
        rows = new(judge([CURL, ZLIB]), judge([CURL]))
        self.assertEqual(rows, {"web": [("finding", "CVE-2026-0002", "nix", "zlib", "1.3")]})

    def test_database_update_passes_the_change_and_fails_trunk(self):
        # The same unchanged packages on both sides, one advisory newer.
        head, base = judge([CURL]), judge([CURL])
        self.assertEqual(new(head, base), {})
        self.assertFalse(base["passed"])

    def test_removing_a_needed_exception_fails(self):
        rows = new(judge([CURL]), judge([CURL], excepted=[CURL]))
        self.assertEqual(rows, {"web": [("finding", "CVE-2026-0001", "nix", "curl", "8.0.0")]})

    def test_fixing_a_package_but_keeping_its_exception_fails(self):
        rows = new(judge([], excepted=[CURL]), judge([CURL], excepted=[CURL]))
        self.assertEqual(rows, {"web": [("stale exception", "CVE-2026-0001", "", "curl", "8.0.0")]})

    def test_upgrade_that_loses_its_exception_fails(self):
        upgraded = (*CURL[:3], "8.0.1")
        self.assertTrue(new(judge([upgraded], excepted=[CURL]), judge([CURL], excepted=[CURL])))

    def test_swapping_one_blocked_version_for_another_fails(self):
        for version in ("8.0.1", "7.0.0"):
            with self.subTest(version=version):
                self.assertEqual(new(judge([(*CURL[:3], version)]), judge([CURL])),
                                 {"web": [("finding", "CVE-2026-0001", "nix", "curl", version)]})

    def test_changed_version_is_judged_on_its_own_findings(self):
        upgraded = (*CURL[:3], "8.0.1")
        # Its own exception covers it; the base's finding does not.
        self.assertEqual(new(judge([upgraded], excepted=[upgraded]), judge([CURL])), {})

    def test_another_blocked_version_beside_the_old_one_fails(self):
        other = (*CURL[:3], "7.0.0")
        self.assertTrue(new(judge([CURL, other]), judge([CURL])))
        self.assertTrue(new(judge([CURL, other]), judge([CURL, other], excepted=[other])))

    def test_fix_passes(self):
        self.assertEqual(new(judge([]), judge([CURL])), {})

    def test_new_service_owns_all_it_has(self):
        self.assertTrue(new(judge([CURL]), None))

    def test_unlisted_finding_is_not_hidden(self):
        odd = ("CVE-2026-0003", "nix", "odd name", "1")
        self.assertTrue(new(judge([odd]), judge([])))
        self.assertEqual(new(judge([odd]), judge([odd])), {})
        self.assertTrue(new(judge([odd], root="changed"), judge([odd])))


class WebVaultTests(unittest.TestCase):
    LOCK = {"lockfileVersion": 3, "packages": {
        "": {"name": "vault"},
        "libs/common": {"version": "0.0.0"},
        "node_modules/common": {"resolved": "libs/common", "link": True},
        "node_modules/@scope/shipped": {"version": "1.0.0"},
        "node_modules/a/node_modules/@scope/shipped": {"version": "2.0.0"},
        "node_modules/build-only": {"version": "1.0.0", "dev": True},
        "node_modules/dev-optional": {"version": "1.0.0", "devOptional": True},
        **{f"node_modules/{name}": {"version": "3.0.0", "dev": True} for name in SCAN["WEBVAULT"]["SHIPPED_DEV"]},
    }}

    def test_inventory_is_what_is_not_dev_only_and_what_the_bundle_carries(self):
        expected = [("@scope/shipped", "1.0.0"), ("@scope/shipped", "2.0.0"), ("dev-optional", "1.0.0"),
                    *((name, "3.0.0") for name in SCAN["WEBVAULT"]["SHIPPED_DEV"])]
        self.assertEqual(SCAN["WEBVAULT"]["inventory"](self.LOCK), sorted(expected))

    def test_a_shipped_dev_package_that_left_the_lock_is_not_silently_dropped(self):
        packages = {path: package for path, package in self.LOCK["packages"].items() if path != "node_modules/url"}
        with self.assertRaises(KeyError):
            SCAN["WEBVAULT"]["inventory"]({**self.LOCK, "packages": packages})

    def test_scoped_names_make_valid_package_urls(self):
        component, = SCAN["WEBVAULT"]["sbom"]([("@scope/shipped", "1.0.0")])["components"]
        self.assertEqual(component["purl"], "pkg:npm/%40scope/shipped@1.0.0")

    def test_the_gate_judges_each_finding_and_stale_entries(self):
        key = ("GHSA-aaaa-bbbb-cccc", "npm", "@scope/shipped", "1.0.0")
        report = {"descriptor": {"name": "grype", "version": "1", "db": {"built": "now"}},
                  "source": {"type": "sbom-file"},
                  "matches": [{"vulnerability": {"id": key[0], "severity": "High"},
                               "artifact": {"type": key[1], "name": key[2], "version": key[3]}}]}
        for excepted, passed, stale in (([], False, 0), ([key], True, 0), ([key, CURL], False, 1)):
            with self.subTest(excepted=excepted), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                (path / "summary.json").write_text(json.dumps({"lockSha256": "lock", "databaseArchiveSha256": "db", "storePath": "/nix/store/x"}))
                (path / "grype.json").write_text(json.dumps(report))
                (path / "webvault.json").write_text(json.dumps(
                    {"schemaVersion": 1, "exceptions": [exception(entry) for entry in excepted]}))
                verdict = SCAN["evaluate"]("webvault", path, TODAY, exceptions=path)
                self.assertEqual((verdict["passed"], len(verdict["stale"])), (passed, stale))


class TrunkScanTests(unittest.TestCase):
    def test_the_trunk_scan_names_no_services_so_it_covers_the_web_vault(self):
        repository = ROOT.parent
        self.assertIn('tools/service-scan-ci "$RUNNER_TEMP/service-scan" ||',
                      (repository / ".github/workflows/trunk-scan.yml").read_text())
        self.assertIn("webvault = import ../platform/vaultwarden/web-source.nix;",
                      (repository / "tools/service-closures.nix").read_text())

    def test_a_failing_web_vault_turns_the_issue_red(self):
        self.assertIn("- webvault: finding CVE-2026-0001 curl 8.0.0", findings_of({"webvault": judge([CURL])}))


class LockScanTests(unittest.TestCase):
    def test_bun_lock_packages_are_read_and_workspaces_skipped(self):
        text = '{"packages": {"a": ["a@1.0.0", "",], "@s/b": ["@s/b@2.0.0"], "w": ["w@workspace:w"],},}'
        self.assertEqual(LOCKS["parse"]("web/bun.lock", text), [("npm", "@s/b", "2.0.0"), ("npm", "a", "1.0.0")])

    def test_cargo_keeps_vendored_crates_and_uv_leaves_out_the_project(self):
        cargo = '[[package]]\nname="own"\nversion="1.0.0"\n[[package]]\nname="dep"\nversion="2.0.0"\nsource="registry"\n'
        self.assertEqual(LOCKS["parse"]("Cargo.lock", cargo), [("cargo", "dep", "2.0.0"), ("cargo", "own", "1.0.0")])
        uv = ('[[package]]\nname="own"\nversion="1.0.0"\nsource={editable="."}\n'
              '[[package]]\nname="dep"\nversion="2.0.0"\nsource={registry="r"}\n')
        self.assertEqual(LOCKS["parse"]("uv.lock", uv), [("pypi", "dep", "2.0.0")])

    def test_script_locks_are_read_and_other_lines_refused(self):
        self.assertEqual(LOCKS["parse"](LOCKS["SCRIPT_LOCKS"], "# py: 3.12\nh11==0.16.0\n"), [("pypi", "h11", "0.16.0")])
        with self.assertRaises(ValueError):
            LOCKS["parse"](LOCKS["SCRIPT_LOCKS"], "# py: 3.12\nh11>=0.16\n")

    def test_every_committed_lock_file_is_a_target(self):
        tracked = subprocess.run(["git", "ls-files", "*bun.lock", "uv.lock"], cwd=ROOT.parent, check=True,
                                 capture_output=True, text=True).stdout.split()
        self.assertEqual(sorted(tracked), sorted(LOCKS["LOCAL"].values()))


class TrunkReportTests(unittest.TestCase):
    def test_a_job_that_left_nothing_is_red_and_named(self):
        with tempfile.TemporaryDirectory() as directory:
            for job in ("services", "locks", "documenso"):
                path = Path(directory) / f"result-{job}"
                path.mkdir()
                (path / "status").write_text("0\n")
                (path / "services.json").write_text("{}")
            status, verdicts = REPORT["combine"](Path(directory))
        self.assertEqual((status, list(verdicts)), (2, ["windmill"]))
        self.assertIn("- windmill: finding the scan did not complete", findings_of(verdicts))


def findings_of(summary):
    with tempfile.TemporaryDirectory() as directory:
        report = Path(directory) / "services.json"
        report.write_text(json.dumps(summary))
        return ISSUE["findings"](1, report)


class UnchangedTests(unittest.TestCase):
    INPUTS = {"web": "/nix/store/a-web", "db": "/nix/store/b-db"}

    def checkouts(self, directory, **changes):
        """A base and a head checkout; changes are files that differ in the head."""
        roots = [Path(directory) / name for name in ("base", "head")]
        for root in roots:
            files = {path: "same" for path in SCAN["SHARED_INPUTS"] if path != "platform/security-fixes"}
            files["platform/security-fixes/patches/one.patch"] = "same"
            files["platform/vulnerability-exceptions/web.json"] = "same"
            if root.name == "head":
                files.update(changes)
            for path, text in files.items():
                (root / path).parent.mkdir(parents=True, exist_ok=True)
                (root / path).write_text(text)
        return roots

    def skipped(self, inputs=None, **changes):
        with tempfile.TemporaryDirectory() as directory:
            base, head = self.checkouts(directory, **changes)
            return SCAN["unchanged"](base, ["web", "db"],
                                     lambda root: inputs if inputs and root == head else self.INPUTS, head)

    def test_same_inputs_are_not_scanned(self):
        self.assertEqual(self.skipped(), {"web", "db"})

    def test_changed_closure_is_scanned(self):
        self.assertEqual(self.skipped({**self.INPUTS, "web": "/nix/store/c-web"}), {"db"})

    def test_new_service_is_scanned(self):
        with tempfile.TemporaryDirectory() as directory:
            base, head = self.checkouts(directory)
            inputs = lambda root: self.INPUTS if root == head else {"web": self.INPUTS["web"]}
            self.assertEqual(SCAN["unchanged"](base, ["web", "db"], inputs, head), {"web"})

    def test_changed_or_added_exception_file_scans_its_service(self):
        for name, skipped in (("web", {"db"}), ("db", {"web"})):
            with self.subTest(name=name):
                changes = {f"platform/vulnerability-exceptions/{name}.json": "new"}
                self.assertEqual(self.skipped(**changes), skipped)

    def test_changed_tooling_or_security_fix_scans_everything(self):
        files = [path for path in SCAN["SHARED_INPUTS"] if path != "platform/security-fixes"]
        for path in (*files, "platform/security-fixes/patches/one.patch",
                     "platform/security-fixes/patches/two.patch"):
            with self.subTest(path=path):
                self.assertEqual(self.skipped(**{path: "new"}), set())

    def test_inputs_that_cannot_be_evaluated_scan_everything(self):
        def fail(_):
            raise subprocess.CalledProcessError(1, "nix")

        with tempfile.TemporaryDirectory() as directory:
            base, head = self.checkouts(directory)
            self.assertEqual(SCAN["unchanged"](base, ["web"], fail, head), set())

    def test_shared_inputs_exist(self):
        repository = ROOT.parent
        self.assertEqual([path for path in SCAN["SHARED_INPUTS"] if not (repository / path).exists()], [])


class IssueTests(unittest.TestCase):
    def track(self, status, issues, verdict=None, **options):
        calls = []

        def run(*arguments):
            calls.append(arguments)
            # gh matches a bot's issues only by this spelling of --author.
            if arguments[1] == "list":
                self.assertEqual(arguments[arguments.index("--author") + 1], "github-actions[bot]")
            return json.dumps(issues) if arguments[1] == "list" else ""

        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "services.json"
            if verdict:
                report.write_text(json.dumps({"web": verdict}))
            ISSUE["track"](status, report, "https://example.invalid/run", run, **options)
        return calls

    def test_opens_once_then_updates_and_comments_only_on_change(self):
        calls = self.track(1, [], judge([CURL]))
        self.assertEqual([call[1] for call in calls], ["list", "create"])
        issue = {"number": 7, "title": ISSUE["TITLE"], "body": calls[1][-1]}
        self.assertIn("web: finding CVE-2026-0001 curl 8.0.0", issue["body"])
        self.assertEqual([call[1] for call in self.track(1, [issue], judge([CURL]))], ["list", "edit"])
        self.assertEqual([call[1] for call in self.track(1, [issue], judge([CURL, ZLIB]))],
                         ["list", "edit", "comment"])

    def test_a_drill_never_touches_the_real_issue(self):
        real = {"number": 7, "title": ISSUE["TITLE"], "body": ""}
        drill = f"Drill: {ISSUE['TITLE']}"
        calls = self.track(1, [real], judge([CURL]), title=drill)
        self.assertEqual([call[1] for call in calls], ["list", "create"])
        self.assertEqual(calls[1][calls[1].index("--title") + 1], drill)
        self.assertEqual([call[1] for call in self.track(0, [real], title=drill)], ["list"])

    def test_incomplete_scan_is_reported(self):
        self.assertIn("did not complete", self.track(2, [])[1][-1])

    def test_pass_closes_the_open_issue_only(self):
        self.assertEqual([call[1] for call in self.track(0, [])], ["list"])
        issue = {"number": 7, "title": ISSUE["TITLE"], "body": ""}
        self.assertEqual([call[1] for call in self.track(0, [issue])], ["list", "close"])


if __name__ == "__main__":
    unittest.main()
