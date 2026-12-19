"""Synthetic, local-only integration test for rehearsal_pair_reader."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import rehearsal_pair_reader as reader


@unittest.skipUnless(shutil.which("restic"), "run in the Womb shell with restic")
class PairReaderTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.root.chmod(0o700)
        self.repo = self.root / "exported-repository"
        self.repo.mkdir(mode=0o700)
        self.password = self.root / "escrow-password"
        self.password.write_text("synthetic-only-password\n", encoding="ascii")
        self.password.chmod(0o600)
        self.source = self.root / "var/lib/terrace-backup/dumps"
        self.source.mkdir(parents=True, mode=0o700)
        (self.source / "created-at").write_text("2026-12-19T00:00:00Z\n")
        (self.source / "fixture.sha256").write_text("synthetic manifest marker\n")
        (self.source / "empty-directory").mkdir()
        for path in self.source.iterdir():
            path.chmod(0o600) if path.is_file() else path.chmod(0o700)
        self._restic("init")
        self._restic("backup", "--host", "app", "--tag", "terrace", str(self.source))
        records = json.loads(self._restic("snapshots", "--json", "--host", "app", "--tag", "terrace"))
        self.assertEqual(len(records), 1)
        self.expected = {
            "schema": 1,
            "host": "app",
            "tag": "terrace",
            "snapshotId": records[0]["id"],
            "configSha256": self._hash(self.repo / "config"),
            "escrowSha256": self._hash(self.password),
            "files": {str(path): self._hash(path) for path in self.source.iterdir() if path.is_file()},
        }
        self.output = self.root / "restored"

    def _restic(self, *args):
        result = subprocess.run(
            ["restic", "--no-cache", "--repo", str(self.repo), "--password-file", str(self.password), *args],
            cwd=self.root, env={"PATH": os.environ["PATH"], "HOME": str(self.root)},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60,
        )
        self.assertEqual(result.returncode, 0, "synthetic restic setup failed")
        return result.stdout

    @staticmethod
    def _hash(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_exact_exported_snapshot_full_read_and_restore(self):
        result = reader.readback(self.repo, self.password, self.expected, self.output, timeout=120)
        self.assertEqual((result["host"], result["tag"], result["snapshotId"], result["status"]),
                         ("app", "terrace", self.expected["snapshotId"], "verified"))
        restored = self.output / self.source.relative_to("/")
        self.assertEqual({"/" + path.relative_to(self.output).as_posix() for path in restored.iterdir() if path.is_file()},
                         set(self.expected["files"]))
        self.assertTrue((restored / "empty-directory").is_dir())
        self.assertFalse(any(path.is_symlink() for path in self.output.rglob("*")))

    def test_cli_consumes_private_authenticated_manifest(self):
        manifest = self.root / "expected.json"
        fd = os.open(manifest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(self.expected, stream)
        result = subprocess.run(
            [sys.executable, str(Path(reader.__file__)), "--repository", str(self.repo),
             "--password-file", str(self.password), "--expected", str(manifest), "--output", str(self.output)],
            cwd=self.root, env={"PATH": os.environ["PATH"], "HOME": str(self.root)},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["snapshotId"], self.expected["snapshotId"])
        self.assertTrue(self.output.is_dir())

    def test_identity_digest_and_file_drift_fail_before_publishing_output(self):
        for changed in (
            {**self.expected, "snapshotId": "0" * 64},
            {**self.expected, "host": "relay"},
            {**self.expected, "configSha256": "0" * 64},
            {**self.expected, "escrowSha256": "0" * 64},
            {**self.expected, "files": {**self.expected["files"], str(self.source / "created-at"): "0" * 64}},
        ):
            with self.subTest(change=changed):
                with self.assertRaises(reader.Refused):
                    reader.readback(self.repo, self.password, changed, self.root / ("bad-" + str(len(list(self.root.iterdir())))), timeout=120)
        self.assertFalse(any(self.root.glob("bad-*")))

    def test_interrupt_before_restic_leaves_no_output_or_scratch(self):
        with self.assertRaises(InterruptedError):
            reader.readback(self.repo, self.password, self.expected, self.output, timeout=120,
                            interrupted=lambda: True)
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.root.glob(".pair-readback-*")), [])

    def test_interrupt_after_restic_starts_terminates_child_and_cleans_scratch(self):
        real_popen = reader.subprocess.Popen
        started = False

        def tracked_popen(*args, **kwargs):
            nonlocal started
            process = real_popen(*args, **kwargs)
            started = True
            return process

        with patch.object(reader.subprocess, "Popen", side_effect=tracked_popen):
            with self.assertRaises(InterruptedError):
                reader.readback(self.repo, self.password, self.expected, self.output, timeout=120,
                                interrupted=lambda: started)
        self.assertFalse(self.output.exists())
        self.assertEqual(list(self.root.glob(".pair-readback-*")), [])

    def test_refuses_overlapping_paths_and_output_race(self):
        with self.assertRaises(reader.Refused):
            reader.readback(self.repo, self.password, self.expected, self.repo / "restore", timeout=120)
        inside_password = self.repo / "escrow-password"
        shutil.copyfile(self.password, inside_password)
        inside_password.chmod(0o600)
        expected = {**self.expected, "escrowSha256": self._hash(inside_password)}
        with self.assertRaises(reader.Refused):
            reader.readback(self.repo, inside_password, expected, self.output, timeout=120)

        real_hash = reader._hash
        count = 0

        def publish_race(path, deadline, interrupted):
            nonlocal count
            count += 1
            result = real_hash(path, deadline, interrupted)
            if count == 3:
                self.output.mkdir(mode=0o700)
            return result

        with patch.object(reader, "_hash", side_effect=publish_race):
            with self.assertRaises(reader.Refused):
                reader.readback(self.repo, self.password, self.expected, self.output, timeout=120)
        self.assertTrue(self.output.is_dir())

    def test_repository_walk_errors_fail_closed(self):
        def unreadable(*_args, **kwargs):
            kwargs["onerror"](PermissionError("synthetic unreadable subtree"))
            return iter(())

        with patch.object(reader.os, "walk", side_effect=unreadable):
            with self.assertRaises(reader.Refused):
                reader._check_tree(self.repo, time.monotonic() + 10, lambda: False)

    def test_malformed_expected_and_preexisting_empty_output_are_refused(self):
        for changed in (
            [],
            {**self.expected, "files": {"//var/lib/file": "a" * 64}},
            {**self.expected, "files": {"/": "a" * 64}},
            {**self.expected, "snapshotId": [self.expected["snapshotId"]]},
            {**self.expected, "host": []},
        ):
            with self.subTest(changed=changed), self.assertRaises(reader.Refused):
                reader._validate_expected(changed)
        self.output.mkdir(mode=0o700)
        with self.assertRaises(reader.Refused):
            reader.readback(self.repo, self.password, self.expected, self.output, timeout=120)


if __name__ == "__main__":
    unittest.main()
