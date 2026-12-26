#!/usr/bin/env python3
"""tools/scan-secrets refuses a Windmill key coming back. Needs gitleaks: PATH or first argument."""
import os
import pathlib
import secrets
import shutil
import string
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
GITLEAKS = sys.argv.pop(1) if len(sys.argv) > 1 and not sys.argv[1].startswith("-") else shutil.which("gitleaks")


def synthetic():
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(64))


@unittest.skipUnless(GITLEAKS, "gitleaks is not installed")
class ScanSecrets(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = pathlib.Path(temporary.name)
        self.git("init", "-q")
        # A developer's setting that makes gitleaks report truncated paths.
        self.git("config", "diff.noprefix", "true")
        shutil.copy(ROOT / ".gitleaks.toml", self.repo)
        self.git("add", "-A")
        self.commit()

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def commit(self):
        self.git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=/dev/null", "commit", "-qm", "t", "--allow-empty")

    def scan(self, mode, value=None):
        result = subprocess.run(["bash", str(ROOT / "tools/scan-secrets"), mode], cwd=self.repo, text=True,
                                capture_output=True, env={**os.environ, "GITLEAKS": GITLEAKS})
        if value:
            self.assertNotIn(value, result.stdout + result.stderr)
        return result.returncode

    def add(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        self.git("add", "-f", path)

    def test_clean_repository_passes(self):
        self.add("windmill/wmill.yaml", "includeKey: false\n")
        self.assertEqual(self.scan("staged"), 0)
        self.commit()
        self.assertEqual(self.scan("all"), 0)

    def test_key_and_export_settings_are_refused(self):
        key = synthetic()
        for path, text, value in (
            ("windmill/encryption_key.yaml", key + "\n", key),
            ("encryption_key.json", "{}\n", None),
            ("notes.yaml", f"encryption_key: {key}\n", key),
            ("windmill/wmill.yaml", "includeKey: true\n", None),
            ("windmill/settings.yaml", "include_type:\n  - key\n", None),
        ):
            with self.subTest(path=path):
                self.add(path, text)
                self.assertNotEqual(self.scan("staged", value), 0)
                self.commit()
                self.assertNotEqual(self.scan("all", value), 0)
                self.git("reset", "-q", "--hard", "HEAD~1")

    def test_key_removed_again_is_still_refused(self):
        for path in ("windmill/encryption_key.yaml", "encryption_key.yaml", ".env", "kubeconfig"):
            with self.subTest(path=path):
                self.add(path, synthetic() + "\n")
                self.commit()
                self.git("rm", "-q", path)
                self.commit()
                self.assertNotEqual(self.scan("all"), 0)
                self.git("reset", "-q", "--hard", "HEAD~2")


if __name__ == "__main__":
    unittest.main()
