"""Subject bindings: reviewed proposals, rebinding and replacement-host install."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

PROGRAMS = Path(__file__).resolve().parents[2] / 'platform/windmill'
sys.path.insert(0, str(PROGRAMS))
spec = importlib.util.spec_from_file_location('windmill_bindings', PROGRAMS / 'bindings.py')
bindings = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bindings)

ISSUER = 'https://identity.terrace.invalid/realms/terrace'
OWNER = os.getuid()
ADMIN, OPERATOR = 'admin@terrace.invalid', 'operator@terrace.invalid'


class Database:
    """Answers the three fixed queries from memory."""

    def __init__(self, identities, tokens=0):
        self.identities, self.tokens, self.revoked = identities, tokens, None

    def __call__(self, statement, emails, database):
        if statement == bindings.KEYCLOAK_QUERY:
            assert database == 'keycloak'
            return json.dumps([{'email': email, 'subject': subject}
                               for email, subject in self.identities if email in emails])
        assert database == 'terrace_windmill'
        if statement == bindings.REVOKE_QUERY:
            self.revoked, self.tokens = set(emails), 0
            return ''
        assert statement == bindings.SESSIONS_QUERY
        return str(self.tokens)


class Bindings(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.inputs, self.runtime = self.root / 'inputs', self.root / 'runtime'
        self.inputs.mkdir(mode=0o700)
        self.users([ADMIN, OPERATOR])

    def users(self, emails, issuer=ISSUER):
        path = self.inputs / 'bootstrap.json'
        path.unlink(missing_ok=True)
        path.write_text(json.dumps({
            'adminPassword': 'p' * 40, 'issuer': issuer,
            'approvedUsers': [{'email': email, 'name': 'x', 'role': 'admin'} for email in emails],
        }))
        path.chmod(0o400)

    def propose(self, database):
        text = bindings.propose(self.inputs, database, OWNER)
        body = (self.inputs / bindings.PROPOSED).read_bytes()
        self.assertIn(hashlib.sha256(body).hexdigest(), text)
        self.assertNotIn('@', text)
        return hashlib.sha256(body).hexdigest()

    def approve(self, digest, database, stopped=True):
        return bindings.approve(self.inputs, digest, database, lambda: stopped, OWNER)

    def install(self):
        return bindings.install(self.inputs, self.runtime, os.getgid(), OWNER)

    def installed(self):
        path = self.runtime / 'subjects.json'
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o440)
        return bindings.parse(path.read_bytes())[1]

    def rejected(self, pattern, call, *args, **kwargs):
        with self.assertRaisesRegex(bindings.Rejected, pattern):
            call(*args, **kwargs)

    def provision(self):
        database = Database([(ADMIN, 'subject-a'), (OPERATOR, 'subject-b')])
        self.approve(self.propose(database), database)
        self.install()

    def test_first_install(self):
        self.provision()
        self.assertEqual(self.installed(), {ADMIN: 'subject-a', OPERATOR: 'subject-b'})
        self.assertFalse((self.inputs / bindings.PROPOSED).exists())
        self.assertEqual(stat.S_IMODE((self.inputs / bindings.APPROVED).stat().st_mode), 0o400)

    def test_unenrolled_or_duplicate_identity_is_never_proposed(self):
        self.rejected('1 approved', bindings.propose, self.inputs, Database([(ADMIN, 'subject-a')]), OWNER)
        duplicate = Database([(ADMIN, 'a'), (ADMIN, 'c'), (OPERATOR, 'b')])
        self.rejected('more than one', bindings.propose, self.inputs, duplicate, OWNER)
        shared = Database([(ADMIN, 'a'), (OPERATOR, 'a')])
        self.rejected('not valid', bindings.propose, self.inputs, shared, OWNER)
        self.assertFalse((self.inputs / bindings.PROPOSED).exists())

    def test_only_the_reviewed_proposal_is_approved(self):
        database = Database([(ADMIN, 'subject-a'), (OPERATOR, 'subject-b')])
        self.rejected('no proposal', self.approve, '0' * 64, database)
        digest = self.propose(database)
        self.rejected('digest', self.approve, '0' * 64, database)
        self.users([ADMIN])
        self.rejected('changed after', self.approve, digest, database)

    def test_rebinding_always_needs_a_stopped_server_and_revokes(self):
        self.provision()
        # No live session is needed: a sign-in or an MCP refresh could still make one.
        database = Database([(ADMIN, 'subject-new'), (OPERATOR, 'subject-b')])
        digest = self.propose(database)
        self.rejected('stop the Windmill server', self.approve, digest, database, stopped=False)
        self.assertIsNone(database.revoked)
        self.approve(digest, database)
        self.assertEqual(database.revoked, {ADMIN})
        self.install()
        self.assertEqual(self.installed()[ADMIN], 'subject-new')

    def test_a_server_started_during_approval_keeps_the_previous_bindings(self):
        self.provision()
        database = Database([(ADMIN, 'subject-new'), (OPERATOR, 'subject-b')])
        digest, states = self.propose(database), iter([True, False])
        self.rejected('started during', bindings.approve, self.inputs, digest, database, lambda: next(states), OWNER)
        approved = bindings.parse((self.inputs / bindings.APPROVED).read_bytes())[1]
        self.assertEqual(approved[ADMIN], 'subject-a')

    def test_sessions_without_an_approved_baseline_are_revoked(self):
        database = Database([(ADMIN, 'subject-a'), (OPERATOR, 'subject-b')], tokens=2)
        digest = self.propose(database)
        self.rejected('stop the Windmill server', self.approve, digest, database, stopped=False)
        self.approve(digest, database)
        self.assertEqual(database.revoked, {ADMIN, OPERATOR})

    def test_unchanged_bindings_keep_their_sessions(self):
        self.provision()
        self.users([ADMIN])
        database = Database([(ADMIN, 'subject-a')], tokens=2)
        self.approve(self.propose(database), database, stopped=False)
        self.assertIsNone(database.revoked)

    def test_replacement_host_installs_the_restored_file(self):
        self.provision()
        self.runtime = self.root / 'replacement'
        self.install()
        self.assertEqual(self.installed(), {ADMIN: 'subject-a', OPERATOR: 'subject-b'})

    def test_removed_approval_withdraws_the_binding(self):
        self.provision()
        self.users([ADMIN])
        self.install()
        self.assertEqual(self.installed(), {ADMIN: 'subject-a'})

    def test_invalid_input_disables_sign_in(self):
        for change, pattern in (
            (lambda: (self.inputs / bindings.APPROVED).unlink(), 'no approved'),
            (lambda: (self.inputs / bindings.APPROVED).chmod(0o440), 'mode 0400'),
            (lambda: self.users([ADMIN, OPERATOR, 'new@terrace.invalid']), 'no binding'),
            (lambda: self.users([ADMIN, OPERATOR], 'https://other.invalid/realms/terrace'), 'different issuer'),
        ):
            with self.subTest(pattern):
                (self.inputs / bindings.APPROVED).unlink(missing_ok=True)
                self.users([ADMIN, OPERATOR])
                self.provision()
                change()
                self.rejected(pattern, self.install)
                self.assertFalse((self.runtime / 'subjects.json').exists())


if __name__ == '__main__':
    unittest.main()
