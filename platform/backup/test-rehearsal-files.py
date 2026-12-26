#!/usr/bin/env python3
import hashlib
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("rehearsal-files.py")


class RehearsalFilesTest(unittest.TestCase):
    def test_paths_hashes_excludes_and_private_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve() / "var/lib/headscale"
            (root / "nested").mkdir(parents=True)
            (root / "db.sqlite").write_bytes(b"excluded")
            (root / "db.sqlite-wal").write_bytes(b"excluded")
            (root / "db.sqlite-shm").write_bytes(b"excluded")
            (root / "nested" / "key.pem").write_bytes(b"secret")
            dumps = Path(td).resolve() / "var/lib/terrace-backup/dumps/sqlite"
            dumps.mkdir(parents=True)
            (dumps / "headscale.sqlite").write_bytes(b"snapshot")
            out = Path(td).resolve() / "state/rehearsal-files.json"
            out.parent.mkdir(mode=0o700)
            run = subprocess.run(["python3", str(SCRIPT), str(out), "--root", str(root), "--root", str(dumps), "--exclude", f"{root}:db.sqlite", "--exclude", f"{root}:db.sqlite-wal", "--exclude", f"{root}:db.sqlite-shm"], capture_output=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertEqual(out.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(out.read_text()), {
                "/" + (root.resolve() / "nested/key.pem").relative_to("/").as_posix(): hashlib.sha256(b"secret").hexdigest(),
                "/" + (dumps.resolve() / "headscale.sqlite").relative_to("/").as_posix(): hashlib.sha256(b"snapshot").hexdigest(),
            })

    def test_failure_does_not_publish_and_output_is_no_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve() / "root"
            root.mkdir()
            (root / "link").symlink_to(root / "target")
            (root / "db.sqlite").write_bytes(b"live DB")
            out = Path(td).resolve() / "manifest.json"
            run = subprocess.run(["python3", str(SCRIPT), str(out), "--root", str(root), "--exclude", f"{root}:db.sqlite"], capture_output=True)
            self.assertNotEqual(run.returncode, 0)
            self.assertFalse(out.exists())

    def test_output_never_overwrites(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve() / "root"
            root.mkdir()
            out = Path(td).resolve() / "manifest.json"
            (root / "sample").write_text("fixture")
            out.write_text("old")
            run = subprocess.run(["python3", str(SCRIPT), str(out), "--root", str(root)], capture_output=True)
            self.assertNotEqual(run.returncode, 0)
            self.assertEqual(out.read_text(), "old")


    def test_aliases_special_files_and_overlapping_roots_fail(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            root = base / "source"
            (root / "nested").mkdir(parents=True)
            (root / "data").write_bytes(b"sample")
            out = base / "out"
            def rejected(*paths):
                cmd = ["python3", str(SCRIPT), str(out)]
                for path in paths:
                    cmd.extend(["--root", str(path)])
                self.assertNotEqual(subprocess.run(cmd, capture_output=True, timeout=4).returncode, 0)
                self.assertFalse(out.exists())
            rejected(root, root / "nested")
            os.link(root / "data", base / "alias")
            rejected(root)
            (base / "alias").unlink()
            (base / "alias").symlink_to(root)
            rejected(base / "alias")
            os.mkfifo(root / "pipe")
            rejected(root)

    def test_root_exclusions_do_not_hide_a_nested_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "nested").mkdir()
            (root / "nested/db.sqlite").write_bytes(b"included")
            (root / "db.sqlite").write_bytes(b"excluded")
            out = root / "out"
            subprocess.run(["python3", str(SCRIPT), str(out), "--root", str(root),
                            "--exclude", f"{root}:db.sqlite"], check=True, capture_output=True)
            self.assertEqual(list(json.loads(out.read_bytes())), [str(root / "nested/db.sqlite")])

    def test_publication_requires_opt_in_and_all_targets(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td).resolve()
            receipt = state / "rehearsal-files.json"
            pending = state / ".rehearsal-files.pending"
            source = SCRIPT.with_name("backup.sh").read_text().split('\n[[ $# -ge 1 ]] || usage')[0]
            # Exercise the production cmd_run and EXIT traps with local targets and synthetic dumps.
            driver = state / "driver"
            driver.write_text("#!" + shutil.which("bash") + "\nset -euo pipefail\n" + source + r"""
if [[ $1 == _stage ]]; then
    mkdir -p "$DUMPS"
    echo dump > "$DUMPS/fixture"
    exit 0
fi
declare -A FILESET_ROOT=([media]="$STATE/media") FILESET_EXCLUDES=([media]=db.sqlite)
flock() { :; }
die() { exit 1; }
backup_target() { [[ $1 != fail ]]; }
write_metrics() { [[ $METRICS != broken ]]; }
cmd_run primary "$1"
""")
            driver.chmod(0o700)
            (state / "media").mkdir()
            (state / "media/file").write_bytes(b"sample")
            (state / "media/db.sqlite").write_bytes(b"live")

            def run(capture, target, metrics="ok"):
                env = dict(PATH=os.environ["PATH"], STATE=str(state), METRICS=metrics, RELEASE_LOCK="",
                           TERRACE_BACKUP_CAPTURE_REHEARSAL=capture, REHEARSAL_MANIFEST_HELPER=str(SCRIPT))
                result = subprocess.run([str(driver), target], env=env, capture_output=True, timeout=6)
                self.assertFalse((state / "dumps").exists())
                return result.returncode

            receipt.write_text("old")
            pending.write_text("old")
            self.assertEqual(run("", "ok"), 0)
            self.assertEqual((receipt.read_text(), pending.read_text()), ("old", "old"))
            self.assertNotEqual(run("invalid", "ok"), 0)
            self.assertEqual(run("1", "ok"), 0)
            self.assertFalse(pending.exists())
            self.assertEqual(set(json.loads(receipt.read_bytes())), {str(state / "dumps/fixture"), str(state / "media/file")})
            for target, metrics in (("fail", "ok"), ("ok", "broken")):
                receipt.write_text("old")
                self.assertNotEqual(run("1", target, metrics), 0)
                self.assertFalse(receipt.exists())
                self.assertFalse(pending.exists())


if __name__ == "__main__":
    unittest.main()
