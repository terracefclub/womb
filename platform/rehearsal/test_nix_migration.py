"""Offline checks for the official-to-Nix migration rehearsal. No VM or database."""
import ast
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PLATFORM = Path(__file__).resolve().parents[1]
for directory in ['rehearsal', 'nix-migration', 'windmill-functional', 'windmill']:
    sys.path.insert(0, str(PLATFORM / directory))

import full  # noqa: E402
import nix_migration  # noqa: E402
import rollback  # noqa: E402
import sessions  # noqa: E402
import upgrade  # noqa: E402
from host import create_run, write_json  # noqa: E402

SCENARIO = (PLATFORM / 'nix-migration' / 'scenario.py').read_text()
PASSED = {
    'scope': 'terrace-disposable-synthetic', 'kind': 'nix-migration', 'checks': {'allGuestsStopped': True},
    'steps': [{'service': name} for name in ['platform', 'documenso', 'windmill', 'vaultwarden']],
    'guests': [{'role': role, 'absent': True} for role in ['original', 'replacement', 'offsite', 'device']],
}


class Acceptance(unittest.TestCase):
    def test_complete_scenario_passes(self):
        self.assertEqual(len(nix_migration.accepted(PASSED)), 4)

    def test_missing_service_guest_or_failed_run_is_rejected(self):
        for change in [
            lambda value: value['steps'].pop(),
            lambda value: value['guests'].pop(),
            lambda value: value['guests'][0].update(absent=False),
            lambda value: value['checks'].clear(),
            lambda value: value.update(failed=True),
            lambda value: value.update(kind='other'),
        ]:
            value = copy.deepcopy(PASSED)
            change(value)
            with self.assertRaises(RuntimeError):
                nix_migration.accepted(value)

    def test_every_service_has_each_stage(self):
        stages = {}
        for node in ast.walk(ast.parse(SCENARIO)):
            if isinstance(node, ast.Call) and getattr(node.func, 'id', '') == 'step' and isinstance(node.args[1], ast.Constant):
                stages.setdefault(node.args[0].value, set()).add(node.args[1].value.split(':')[0])
        for service in ['documenso', 'windmill', 'vaultwarden']:
            self.assertLessEqual({'official', 'migration', 'rollback'}, stages[service])
        for label in ['migrated', 'recovered', 'rolled back']:
            self.assertIn(f"verify_services('{label}')", SCENARIO)


class ExternalTarget(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.identity = Path(self.directory.name) / 'identity'
        self.identity.write_text('synthetic key')
        self.identity.chmod(0o600)
        self.value = {'host': '192.0.2.10', 'port': 22, 'user': 'tr-app-w-01234567', 'repository': 'repository/app',
                      'hostKey': 'ssh-ed25519 ' + 'A' * 68, 'identityFile': str(self.identity)}

    def read(self, **changes):
        path = Path(self.directory.name) / 'target.json'
        path.unlink(missing_ok=True)
        write_json(path, {**self.value, **changes})
        return nix_migration.offsite_target(path)

    def test_only_the_public_half_leaves_the_controller(self):
        public, identity = self.read()
        self.assertEqual(identity, b'synthetic key')
        self.assertEqual(set(public), {'host', 'port', 'user', 'repository', 'hostKey'})

    def test_unsafe_target_is_rejected(self):
        for changes in [{'host': 'store.example'}, {'port': '22'}, {'user': 'a b'}, {'repository': '/etc'},
                        {'hostKey': 'ssh-rsa AAAA'}, {'extra': 1}]:
            with self.assertRaises(ValueError):
                self.read(**changes)
        self.identity.chmod(0o644)
        with self.assertRaises(ValueError):
            self.read()


class Purge(unittest.TestCase):
    def test_failed_run_loses_disks_and_keeps_logs(self):
        with tempfile.TemporaryDirectory() as parent:
            os.chmod(parent, 0o700)
            run, run_id = create_run(parent)
            write_json(run / 'controller.json', {'runId': run_id, 'controllerPid': os.getpid(), 'controllerStart': 'live'})
            (run / 'state' / 'apps.qcow2').write_text('disk')
            (run / 'escrow' / 'offsite-identity').write_text('synthetic key')
            (run / 'driver.log').write_text('kept')
            with patch.object(full, 'unit_off', return_value=True), patch.object(full, 'owned_guests', return_value={}), \
                 patch.object(full, 'fingerprint', return_value='live'):
                nix_migration.discard(run)
            self.assertEqual(list((run / 'state').iterdir()) + list((run / 'escrow').iterdir()), [])
            self.assertEqual((run / 'driver.log').read_text(), 'kept')
            self.assertTrue(json.loads((run / 'receipt.json').read_text())['purgedIncomplete'])

    def test_running_guest_keeps_the_disks(self):
        with tempfile.TemporaryDirectory() as parent:
            os.chmod(parent, 0o700)
            run, _ = create_run(parent)
            (run / 'state' / 'apps.qcow2').write_text('disk')
            with patch.object(full, 'unit_off', return_value=True), patch.object(full, 'owned_guests', return_value={1: 'x'}):
                with self.assertRaises(full.Refused):
                    nix_migration.discard(run)
            self.assertTrue((run / 'state' / 'apps.qcow2').exists())


class Rollback(unittest.TestCase):
    def test_only_a_final_success_line_counts_as_reconciled(self):
        self.assertTrue(rollback.reconciled('OK database x\nRECONCILIATION OK\n'))
        for report in ['', 'RECONCILIATION OK\nMISMATCH: x\n', 'RECONCILIATION FAILED: 1 mismatch(es)\n']:
            self.assertFalse(rollback.reconciled(report))

    def test_unmarked_host_is_refused_before_any_database_command(self):
        with patch.object(upgrade, 'MARKER', Path('/nonexistent/marker')), patch.object(upgrade, 'command') as command:
            with self.assertRaises((OSError, RuntimeError)):
                rollback.rollback()
            command.assert_not_called()

    def test_unreconciled_snapshot_never_drops_the_database(self):
        with tempfile.TemporaryDirectory() as directory:
            restored = Path(directory)
            (restored / 'reconciliation.txt').write_text('RECONCILIATION FAILED: 1 mismatch(es)\n')
            with patch.object(upgrade, 'disposable_guest'), patch.object(rollback, 'require_stopped'), \
                 patch.object(rollback.ce_recovery, 'require_version'), patch.object(rollback, 'RESTORED', restored), \
                 patch.object(upgrade, 'destructive_sql') as drop:
                with self.assertRaises(AssertionError):
                    rollback.rollback()
                drop.assert_not_called()


class Sessions(unittest.TestCase):
    def database(self, counts, delete=True):
        def run(statement):
            if 'to_regclass' in statement:
                return 't' if statement.split("public.")[1].split("'")[0] in counts else 'f'
            if statement.startswith('BEGIN'):
                self.deleted = statement
                if delete:
                    counts.update(dict.fromkeys(counts, 0))
                return ''
            return str(sum(counts[name] for name in counts if 'public.' + name + ')' in statement))
        return run

    def test_every_existing_table_is_emptied(self):
        self.assertEqual(sessions.end(self.database({'token': 3, 'mcp_oauth_server_code': 1}), lambda: True), 4)
        self.assertIn('DELETE FROM public.token;', self.deleted)
        self.assertNotIn('refresh', self.deleted)

    def test_running_server_unknown_schema_or_leftover_is_refused(self):
        self.deleted = None
        for database, stopped in [(self.database({'token': 1}), False), (self.database({}), True),
                                  (self.database({'token': 1}, delete=False), True)]:
            with self.assertRaises(sessions.Rejected):
                sessions.end(database, lambda stopped=stopped: stopped)

    def test_start_during_the_change_is_refused(self):
        states = iter([True, False])
        with self.assertRaises(sessions.Rejected):
            sessions.end(self.database({'token': 1}), lambda: next(states))

    def test_rollback_refuses_a_snapshot_without_sessions(self):
        with patch.object(upgrade, 'sql', return_value='0'), patch.object(upgrade, 'command') as command:
            with self.assertRaises(AssertionError):
                rollback.end_sessions()
            command.assert_not_called()


class GatewayLeakCheck(unittest.TestCase):
    '''The real shell pipeline against a synthetic journal.'''

    def count(self, lines, status=0):
        [function] = [node for node in ast.parse(SCENARIO).body if getattr(node, 'name', '') == 'gateway_code_lines']
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'journal').write_text('\n'.join(lines) + '\n')
            journalctl = root / 'journalctl'
            journalctl.write_text('#!/bin/sh\ncase "$*" in *--namespace*) cat ' + str(root / 'journal') + ';; esac\nexit ' + str(status) + '\n')
            journalctl.chmod(0o700)

            class Apps:
                def succeed(self, command, timeout):
                    return subprocess.run(['bash', '-c', command.replace('/run/', directory + '/')], timeout=timeout, check=True, text=True,
                                          capture_output=True, env={**os.environ, 'PATH': directory + ':' + os.environ['PATH']}).stdout

            scope = {'apps': Apps(), 'PLANTED': 'terrace-planted-0'}
            exec(compile(ast.Module([function], []), 'scenario', 'exec'), scope)
            return scope['gateway_code_lines']()

    def test_real_and_planted_codes_are_counted_apart(self):
        self.assertEqual(self.count(['started']), (0, 0))
        self.assertEqual(self.count(['referrer: "https://x/cb?code=terrace-planted-0"']), (0, 1))
        self.assertEqual(self.count(['GET /cb?state=1&code=real', 'x?code=terrace-planted-0', 'encode=1']), (1, 1))

    def test_unreadable_journal_fails_instead_of_counting_zero(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.count(['x?code=real'], status=1)


if __name__ == '__main__':
    unittest.main()
