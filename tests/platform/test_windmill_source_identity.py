"""Exercise source-Windmill fixture and journal gates offline with synthetic values."""
import hashlib
import json
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import quote
import uuid


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'platform/windmill-functional'), str(ROOT / 'platform/windmill')]

import source_callback_logs as callback_logs
import source_subjects as subjects


class SubjectBindings(unittest.TestCase):
    def setUp(self):
        self.operator = 'operator@terrace.invalid'
        self.approved = [{'email': email} for email in (subjects.REVIEWED, self.operator)]
        self.identity = [
            {'email': email, 'subject': str(uuid.uuid5(uuid.NAMESPACE_OID, email))}
            for email in (subjects.REVIEWED, self.operator, subjects.DISTINCT)
        ]

    def test_only_the_expected_subject_of_one_approved_account_changes(self):
        original, mismatch = subjects.binding_sets(self.approved, self.identity)
        self.assertEqual(original['issuer'], subjects.ISSUER)
        self.assertEqual(mismatch['issuer'], subjects.ISSUER)
        self.assertEqual(original['accounts'], self.identity[:2])
        self.assertEqual(mismatch['accounts'], [
            {**self.identity[0], 'subject': self.identity[-1]['subject']},
            self.identity[1],
        ])

    def test_inconsistent_enrollment_or_approval_fails_closed(self):
        changes = {
            'duplicate address': (self.approved, self.identity + [self.identity[0]]),
            'duplicate subject': (self.approved, self.identity[:2] + [
                {**self.identity[-1], 'subject': self.identity[0]['subject']},
            ]),
            'invalid subject': (self.approved, [dict(self.identity[0], subject='invalid'), *self.identity[1:]]),
            'missing enrolled subject': (self.approved, self.identity[1:]),
            'missing alternate subject': (self.approved, self.identity[:-1]),
            'duplicate approval': (self.approved + [self.approved[0]], self.identity),
            'approval of alternate subject': (self.approved + [{'email': subjects.DISTINCT}], self.identity),
            'oversized enrollment': (self.approved, self.identity * 34),
            'unexpected field': (self.approved, [dict(self.identity[0], enabled=True), *self.identity[1:]]),
        }
        for name, (approved, identity) in changes.items():
            with self.subTest(name=name), self.assertRaises((AssertionError, ValueError)):
                subjects.binding_sets(approved, identity)

    def test_fixture_output_is_exclusive_and_owner_only(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'subject-map.json'
            name = Path(directory) / 'redirected.json'
            original, _ = subjects.binding_sets(self.approved, self.identity)
            subjects.write_private(path, original)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o400)
            self.assertEqual(json.loads(path.read_bytes()), original)
            with self.assertRaises(FileExistsError):
                subjects.write_private(path, {})
            name.symlink_to(path)
            with self.assertRaises(OSError):
                subjects.write_private(name, {})
            self.assertEqual(json.loads(path.read_bytes()), original)

    def test_no_guest_proof_means_no_enrollment_readback(self):
        with patch.object(subjects.upgrade, 'disposable_guest', side_effect=AssertionError), \
                patch.object(subjects, 'prepare') as prepare:
            for phase in ('prepare', 'missing', 'mismatch', 'original', 'cleanup'):
                with self.subTest(phase=phase), self.assertRaises(AssertionError):
                    subjects.main([phase])
            prepare.assert_not_called()


class CallbackJournal(unittest.TestCase):
    def test_checks_exact_received_code_and_callback_queries(self):
        value = b'00000000-0000-0000-0000-000000000001.00000000-0000-0000-0000-000000000002'
        codes = {hashlib.sha256(value).hexdigest()}
        for line in (
            b'exchange failed ' + value,
            b'{"code":"' + value + b'"}',
            b'https://windmill.terrace.invalid/user/login_callback/keycloak?state=fixture',
            quote('/api/oauth/login_callback/keycloak?code=fixture', safe='').encode('ascii'),
        ):
            self.assertTrue(callback_logs.contains_callback_material(line, codes))
        for line in (b'login_callback served', b'/api/oauth/login_callback/keycloak HTTP 401',
                     b'different value ' + value[:-1] + b'3'):
            self.assertFalse(callback_logs.contains_callback_material(line, codes))

    def test_checks_private_gateway_and_default_journals(self):
        for scope in ('default', 'private', 'neither'):
            with self.subTest(scope=scope):
                def read(options):
                    self.assertIn('--unit=nginx.service', options)
                    self.assertIn('--unit=keycloak.service', options)
                    private = '--namespace=terrace-apps' in options
                    if scope == ('private' if private else 'default'):
                        return b'Windmill approved-user bootstrap completed\n/user/login_callback/keycloak?code=fixture'
                    return b'Windmill approved-user bootstrap completed' if private else b''

                with patch.object(callback_logs.upgrade, 'disposable_guest'), \
                        patch.object(callback_logs, 'expected_codes', return_value=set()), \
                        patch.object(callback_logs, 'journal', side_effect=read) as journal, \
                        patch('builtins.print') as verdict:
                    if scope == 'neither':
                        callback_logs.main(['synthetic'])
                        verdict.assert_called_once_with('Windmill callback journal check passed.')
                    else:
                        with self.assertRaises(AssertionError):
                            callback_logs.main(['synthetic'])
                        verdict.assert_not_called()
                    self.assertEqual(journal.call_count, 2)


if __name__ == '__main__':
    unittest.main()
