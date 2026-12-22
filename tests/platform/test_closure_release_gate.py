"""Synthetic tests of the per-advisory release gate."""
from datetime import date, timedelta
import io
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_closure_sbom_audit import CompareTests  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
gate = runpy.run_path(str(ROOT / "tools/closure-release-gate.py"))
TODAY = date(2026, 12, 22)


def entry(scopes=("closure", "archive"), days=30, **changes):
    value = {"advisory": "CVE-2026-12345", "packageType": "nix", "package": "app", "version": "1.0",
             "scopes": list(scopes), "reason": "Synthetic: the fix is applied to the packaged source.",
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

    def exceptions(self, *entries, **document):
        path = self.private / "exceptions.json"
        path.write_text(json.dumps({"schemaVersion": 1, "exceptions": list(entries), **document}))
        return path

    def judge(self, *entries, today=TODAY):
        return gate["judge"](self.directory, self.exceptions(*entries), today)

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


del CompareTests

if __name__ == "__main__":
    unittest.main()
