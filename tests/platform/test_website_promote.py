"""Unit tests of tools/website-promote with a disposable Git repository."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

LOADER = importlib.machinery.SourceFileLoader("website_promote", str(Path(__file__).resolve().parents[2] / "tools/website-promote"))
promote = importlib.util.module_from_spec(importlib.util.spec_from_loader("website_promote", LOADER))
LOADER.exec_module(promote)


class Promotion(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repository = self.root / "site"
        self.git("init", "-q", "-b", "dev", str(self.repository), at=self.root)
        migrations = self.repository / "cms/migrations"
        migrations.mkdir(parents=True)
        for name in ("20260101_000000.ts", "20260102_000000_more.ts", "20260102_000000_more.json", "index.ts"):
            (migrations / name).write_text("")
        self.base = self.commit("base")
        # The pull request branch, then a squash merge: another commit with the same tree.
        self.git("checkout", "-q", "-b", "feature")
        (self.repository / "page").write_text("new")
        self.pull_request = self.commit("feature")
        self.git("checkout", "-q", "dev")
        (self.repository / "page").write_text("new")
        self.merged = self.commit("feature (#1)")
        self.git("checkout", "-q", "-b", "other")
        (self.repository / "page").write_text("unmerged")
        self.unmerged = self.commit("other")
        self.platform = self.root / "infra/platform"
        self.platform.mkdir(parents=True)
        self.git("init", "-q", str(self.root / "infra"), at=self.root)
        for name in (promote.STAGING, promote.PROD):
            (self.platform / name).write_text('{"revision": "first"}\n')
        self.commit("first", self.root / "infra")

    def git(self, *arguments, at=None):
        command = ["git", "-c", "user.name=t", "-c", "user.email=t@terrace.invalid", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *arguments]
        return subprocess.run(command, cwd=at or self.repository, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, message, at=None):
        self.git("add", "-A", at=at)
        self.git("commit", "-q", "--allow-empty", "-m", message, at=at)
        return self.git("rev-parse", "HEAD", at=at)

    def archive(self, component, revision, node="24.22.3"):
        path = self.root / f"{component}-{revision[:7]}.tar.gz"
        data = json.dumps({"component": component, "revision": revision, "runtime": {"node": node}}).encode()
        with tarfile.open(path, "w:gz") as bundle:
            entry = tarfile.TarInfo("release.json")
            entry.size = len(data)
            bundle.addfile(entry, io.BytesIO(data))
        return str(path)

    def promote(self, *arguments):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = promote.main(list(arguments), self.platform)
        return code, output.getvalue()

    def staging(self, revision, **options):
        return self.promote("staging", self.archive("web", revision), self.archive("cms", revision, **options), str(self.repository), "--merged", "dev")

    def test_a_pull_request_build_is_promoted_unchanged_after_the_squash_merge(self):
        self.assertNotEqual(self.pull_request, self.merged)
        self.assertEqual(self.staging(self.pull_request)[0], 0)
        staged = (self.platform / promote.STAGING).read_bytes()
        pin = json.loads(staged)
        self.assertEqual(pin["revision"], self.pull_request)
        self.assertEqual(pin["migrations"], ["20260101_000000", "20260102_000000_more"])
        self.assertEqual(self.promote("prod")[0], 0)
        self.assertEqual((self.platform / promote.PROD).read_bytes(), staged)
        self.assertIn("already names", self.promote("prod")[1])

    def test_an_unmerged_or_mixed_build_is_refused(self):
        code, output = self.staging(self.unmerged)
        self.assertEqual(code, 1)
        self.assertIn("never merged", output)
        self.assertIn("different builds", self.staging(self.merged, node="24.0.0")[1])
        swapped = self.promote("staging", self.archive("cms", self.merged), self.archive("web", self.merged), str(self.repository), "--merged", "dev")
        self.assertIn("not a web release archive", swapped[1])
        self.assertIn("first", (self.platform / promote.STAGING).read_text())

    def test_rollback_returns_the_previous_production_pin(self):
        self.assertIn("already names", self.promote("rollback", "first")[1])
        self.staging(self.merged)
        self.promote("prod")
        self.commit("promote", self.root / "infra")
        self.assertIn("newest first: " + self.merged[:12] + ", first", self.promote("rollback", "unknown")[1])
        self.assertEqual(self.promote("rollback", "first")[0], 0)
        self.assertEqual((self.platform / promote.PROD).read_text(), '{"revision": "first"}\n')
        self.assertIn(self.merged, (self.platform / promote.STAGING).read_text())
        # Naming the release again never swings back to the bad one.
        self.commit("rollback", self.root / "infra")
        self.assertEqual(self.promote("rollback", "first")[0], 1)
        self.assertEqual((self.platform / promote.PROD).read_text(), '{"revision": "first"}\n')

    def test_usage(self):
        for arguments in ([], ["production"], ["staging", "a", "b"], ["prod", "x"], ["rollback"]):
            self.assertEqual(self.promote(*arguments)[0], 2)


if __name__ == "__main__":
    unittest.main()
