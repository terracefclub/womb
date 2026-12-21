"""Offline refusal checks for the disposable source-image database restore."""
import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

HELPER = Path(__file__).resolve().parents[2] / "platform/documenso/source/restore.py"
spec = importlib.util.spec_from_file_location("documenso_source_restore", HELPER)
guest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guest)


class RestoreGuards(unittest.TestCase):
    def test_optimized_python_cannot_run_fixture(self):
        result = subprocess.run(
            [sys.executable, "-B", "-O", str(HELPER)], timeout=5,
            capture_output=True, text=True, env={"PATH": "/nonexistent"},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("safety checks must be enabled", result.stderr)

    def test_marker_required_before_commands(self):
        with patch.object(guest.os, "geteuid", return_value=0), \
                patch.object(guest, "MARKER") as marker, patch.object(guest, "command") as command:
            for invalid in (b"", b"synthetic-windmill-upgrade-v1", b"synthetic-documenso-restore-v1-extra"):
                marker.read_bytes.return_value = invalid
                with self.assertRaises(AssertionError):
                    guest.restore()
            command.assert_not_called()

    def test_live_writer_container_or_session_blocks_dump(self):
        with patch.object(guest.os, "geteuid", return_value=0), \
                patch.object(guest, "MARKER") as marker, patch.object(guest, "command") as command, \
                patch.object(guest, "sql", return_value="1"), patch.object(guest, "pg") as pg:
            marker.read_bytes.return_value = b"synthetic-documenso-restore-v1\0"
            for active in (*guest.WRITERS, "container", "session"):
                def state(program, *args, **kwargs):
                    if program == "systemctl":
                        return Mock(stdout="active" if args[1] == active else "inactive")
                    self.assertEqual((program, *args), ("podman", "ps", "-q"))
                    return Mock(stdout="running" if active == "container" else "")

                command.side_effect = state
                with self.subTest(active=active), self.assertRaises(AssertionError):
                    guest.restore()
            pg.assert_not_called()

    def test_existing_saved_database_cannot_be_replaced(self):
        with patch.object(guest, "require_guest_and_stopped_writers"), \
                patch.object(guest, "require_database"), patch.object(guest, "pg") as pg, \
                patch.object(guest, "database_oid", side_effect=["101", "102"]):
            with self.assertRaises(AssertionError):
                guest.restore()
            pg.assert_not_called()


if __name__ == "__main__":
    unittest.main()
