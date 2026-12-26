#!/usr/bin/env python3
"""Tests of the pull request comparison and the trunk tracking issue.

The findings are synthetic; the exception files and the release gate that judges
them are real. Run: python3 -B tools/test_service_scan.py
"""
import datetime
import json
from pathlib import Path
import runpy
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
SCAN = runpy.run_path(str(ROOT / "service-scan.py"))
ISSUE = runpy.run_path(str(ROOT / "service-scan-issue.py"))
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
        self.assertEqual(rows, {"web": [("finding", "CVE-2026-0002", "nix", "zlib", "")]})

    def test_database_update_passes_the_change_and_fails_trunk(self):
        # The same unchanged packages on both sides, one advisory newer.
        head, base = judge([CURL]), judge([CURL])
        self.assertEqual(new(head, base), {})
        self.assertFalse(base["passed"])

    def test_removing_a_needed_exception_fails(self):
        rows = new(judge([CURL]), judge([CURL], excepted=[CURL]))
        self.assertEqual(rows, {"web": [("finding", "CVE-2026-0001", "nix", "curl", "")]})

    def test_fixing_a_package_but_keeping_its_exception_fails(self):
        rows = new(judge([], excepted=[CURL]), judge([CURL], excepted=[CURL]))
        self.assertEqual(rows, {"web": [("stale exception", "CVE-2026-0001", "", "curl", "8.0.0")]})

    def test_upgrade_that_loses_its_exception_fails(self):
        upgraded = (*CURL[:3], "8.0.1")
        self.assertTrue(new(judge([upgraded], excepted=[CURL]), judge([CURL], excepted=[CURL])))

    def test_upgrade_of_an_already_blocked_package_passes(self):
        self.assertEqual(new(judge([(*CURL[:3], "8.0.1")]), judge([CURL])), {})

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
        self.assertIn("web: finding CVE-2026-0001 curl", issue["body"])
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
