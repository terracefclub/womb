"""Exercise the disposable CE database phase guards without starting services."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "platform/windmill-functional"), str(ROOT / "platform/windmill")]

import ce_recovery as ce


class DisposableDatabase:
    def __init__(self):
        self.rows = {
            ce.upgrade.DATABASE: {
                "oid": "10", "identities": "a" * 32, "policy": "b" * 32,
                "ledger": "c" * 32, "version": ce.ORIGINAL_VERSION,
            },
        }
        self.next_oid = 11
        self.operations = []

    @property
    def live(self):
        return self.rows[ce.upgrade.DATABASE]

    def oid(self, name):
        return self.rows.get(name, {}).get("oid", "")

    def sql(self, query, name=ce.upgrade.DATABASE):
        database = self.rows[name]
        if query == ce.upgrade.SQLX:
            return database["version"] + ":true"
        if query == "SELECT name FROM windmill_migrations ORDER BY name":
            return "\n".join(database.get("background", sorted(ce.BACKGROUND)))
        key = {
            ce.upgrade.IDENTITIES: "identities",
            ce.upgrade.DB_POLICY: "policy",
            ce.upgrade.LEDGER: "ledger",
        }[query]
        return database[key]

    def snapshot(self, path):
        self.operations.append(("snapshot", self.live["oid"]))
        with path.open("x") as archive:
            json.dump(self.live, archive)

    def restore(self, path):
        name = ce.upgrade.DATABASE
        assert name not in self.rows
        self.operations.append(("restore", str(self.next_oid)))
        self.rows[name] = {**json.loads(path.read_bytes()), "oid": str(self.next_oid)}
        self.next_oid += 1

    def destructive_sql(self, query, oid, database=ce.upgrade.DATABASE):
        assert self.oid(database) == oid
        self.operations.append((query, oid))
        if query == f"ALTER DATABASE {ce.upgrade.DATABASE} RENAME TO {ce.upgrade.MIGRATED}":
            assert ce.upgrade.MIGRATED not in self.rows
            self.rows[ce.upgrade.MIGRATED] = self.rows.pop(database)
        elif query == f"DROP DATABASE {database}":
            del self.rows[database]
        else:
            raise AssertionError("Unexpected DDL")


class RecoveryPhases(unittest.TestCase):
    def setUp(self):
        old_mask = os.umask(0o077)
        self.addCleanup(os.umask, old_mask)
        stack = self.enterContext(ExitStack())
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        self.state = Path(directory) / "state"
        self.db = DisposableDatabase()
        stack.enter_context(patch.object(ce, "STATE", self.state))
        stack.enter_context(patch.object(ce, "STATE_OWNER", os.geteuid()))
        self.guest = stack.enter_context(patch.object(ce.upgrade, "disposable_guest"))
        self.stop = stack.enter_context(patch.object(ce, "require_stopped"))
        for name, mock in (
            ("database_oid", self.db.oid), ("sql", self.db.sql),
            ("snapshot", self.db.snapshot), ("restore", self.db.restore),
            ("destructive_sql", self.db.destructive_sql),
        ):
            stack.enter_context(patch.object(ce.upgrade, name, side_effect=mock))

    def migrated(self):
        ce.run("save")
        self.db.live.update(version=ce.CE_VERSION, ledger="d" * 32)

    def run_cli(self, args):
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            status = ce.main(args)
        return status, stdout.getvalue(), stderr.getvalue()

    def test_fresh_restore_and_rollback_preserve_the_expected_snapshots(self):
        original = dict(self.db.live)
        self.assertEqual(self.run_cli(["save"]), (0, "Windmill CE save passed.\n", ""))
        self.db.live.update(version=ce.CE_VERSION, ledger="d" * 32)
        self.assertEqual(self.run_cli(["restore"]), (0, "Windmill CE restore passed.\n", ""))
        self.assertEqual(self.db.live["oid"], "11")
        self.assertEqual(self.db.live["identities"], original["identities"])
        self.assertEqual(self.db.oid(ce.upgrade.MIGRATED), "10")
        self.db.live["identities"] = "f" * 32  # Candidate approval removal.
        self.assertEqual(self.run_cli(["rollback"]), (0, "Windmill CE rollback passed.\n", ""))
        self.assertEqual(self.db.live, {**original, "oid": "12"})
        self.assertEqual(self.db.oid(ce.upgrade.MIGRATED), "")
        self.assertFalse(self.state.exists())
        self.assertEqual(
            self.db.operations,
            [
                ("snapshot", "10"), ("snapshot", "10"),
                ("ALTER DATABASE terrace_windmill RENAME TO terrace_windmill_upgrade_saved", "10"),
                ("restore", "11"), ("DROP DATABASE terrace_windmill", "11"),
                ("restore", "12"), ("DROP DATABASE terrace_windmill_upgrade_saved", "10"),
            ],
        )

    def test_required_migrations_may_coexist_with_historical_records(self):
        self.db.live["background"] = ["historical", *ce.BACKGROUND]
        self.migrated()
        ce.run("restore")
        self.assertEqual(self.db.live["background"], ["historical", *ce.BACKGROUND])

    def assert_failed_privately(self, phase):
        status, stdout, stderr = self.run_cli([phase])
        self.assertEqual((status, stdout), (1, ""))
        self.assertRegex(stderr, rf"^Windmill CE {phase} failed at line [0-9]+\. Private diagnostics suppressed\.\n\Z")

    def test_non_guest_and_bad_arguments_never_create_state(self):
        self.guest.side_effect = RuntimeError("private marker path")
        self.assert_failed_privately("save")
        self.assertEqual(self.run_cli(["unsupported secret"]), (
            2, "", "Windmill CE recovery requires save, restore or rollback.\n",
        ))
        self.stop.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_wrong_version_identity_policy_ledger_or_oid_cannot_rename(self):
        self.migrated()
        candidate = dict(self.db.live)
        for key, bad in (
            ("version", ce.ORIGINAL_VERSION), ("identities", "f" * 32),
            ("policy", "f" * 32), ("ledger", "c" * 32), ("oid", "999"),
            ("background", sorted(ce.BACKGROUND[:-1])),
        ):
            with self.subTest(key=key):
                self.db.live[key] = bad
                with self.assertRaises(AssertionError):
                    ce.run("restore")
                self.db.rows[ce.upgrade.DATABASE] = dict(candidate)
        self.assertEqual(self.db.operations, [("snapshot", "10")])

    def test_archive_corruption_is_rejected_before_rename(self):
        self.migrated()
        with (self.state / "before.dump").open("ab") as archive:
            archive.write(b"corrupt")
        with self.assertRaises(AssertionError):
            ce.run("restore")
        self.assertEqual(self.db.operations, [("snapshot", "10")])

    def test_restore_failure_leaves_stopped_source_and_archives(self):
        self.migrated()
        ce.upgrade.restore.side_effect = RuntimeError("private data")
        self.assert_failed_privately("restore")
        self.assertEqual(self.db.oid(ce.upgrade.DATABASE), "")
        self.assertEqual(self.db.oid(ce.upgrade.MIGRATED), "10")
        self.assertEqual({path.name for path in self.state.iterdir()}, {
            "before.dump", "after.dump", "saved.json",
        })

    def test_rollback_rejects_wrong_current_or_retired_oid_and_ledger(self):
        self.migrated()
        ce.run("restore")
        for database, key, bad in (
            (ce.upgrade.DATABASE, "oid", "91"),
            (ce.upgrade.MIGRATED, "oid", "92"),
            (ce.upgrade.DATABASE, "ledger", "f" * 32),
            (ce.upgrade.MIGRATED, "identities", "f" * 32),
        ):
            with self.subTest(database=database, key=key):
                row = self.db.rows[database]
                prior = row[key]
                row[key] = bad
                with self.assertRaises(AssertionError):
                    ce.run("rollback")
                row[key] = prior
        self.assertFalse(any(query.startswith("DROP") for query, _ in self.db.operations))

    def test_concurrent_phase_cannot_take_the_state_lock(self):
        self.migrated()
        fd = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(OSError):
                ce.run("restore")
        finally:
            os.close(fd)
        self.assertEqual(self.db.operations, [("snapshot", "10")])

    def test_active_writer_prevents_phase_entry(self):
        self.stop.side_effect = AssertionError
        with self.assertRaises(AssertionError):
            ce.run("save")
        self.assertFalse(self.state.exists())
        self.assertEqual(self.db.operations, [])


class WriterGuards(unittest.TestCase):
    def test_either_bootstrap_writer_blocks_recovery(self):
        for unit in ("terrace-windmill-bootstrap.service", "terrace-ce-windmill-bootstrap.service"):
            def status(*args, **kwargs):
                value = "\n".join(sorted(ce.STOPPED))
                return Mock(stdout=value.replace("inactive", "active") if args[-1] == unit else value)

            with self.subTest(unit=unit), patch.object(ce.upgrade, "command", side_effect=status) as command:
                with self.assertRaises(AssertionError):
                    ce.require_stopped()
                self.assertEqual(command.call_args.args[-1], unit)

    def test_all_loaded_units_and_managed_containers_must_be_stopped(self):
        inactive = "\n".join(sorted(ce.STOPPED))
        for status in (inactive, inactive.replace("inactive", "active"),
                       inactive.replace("MainPID=0", "MainPID=42"),
                       inactive.replace("LoadState=loaded", "LoadState=not-found")):
            with self.subTest(status=status), patch.object(ce.upgrade, "command") as command, \
                    patch.object(ce.upgrade, "require_quiet") as quiet:
                command.side_effect = [Mock(stdout=status)] * len(ce.UNITS) + [Mock(stdout="")]
                if status != inactive:
                    with self.assertRaises(AssertionError):
                        ce.require_stopped()
                    quiet.assert_not_called()
                    continue
                ce.require_stopped()
                self.assertEqual([call.args[-1] for call in command.call_args_list[:-1]], list(ce.UNITS))
                quiet.assert_called_once()

    def test_running_candidate_container_and_active_database_each_fail_closed(self):
        inactive = "\n".join(sorted(ce.STOPPED))
        with patch.object(ce.upgrade, "command") as command, \
                patch.object(ce.upgrade, "require_quiet") as quiet:
            command.side_effect = [Mock(stdout=inactive)] * len(ce.UNITS) + [Mock(stdout=ce.CONTAINERS[-1])]
            with self.assertRaises(AssertionError):
                ce.require_stopped()
            quiet.assert_not_called()
            command.side_effect = [Mock(stdout=inactive)] * len(ce.UNITS) + [Mock(stdout="")]
            quiet.side_effect = AssertionError
            with self.assertRaises(AssertionError):
                ce.require_stopped()
            quiet.assert_called_once()


if __name__ == "__main__":
    unittest.main()
