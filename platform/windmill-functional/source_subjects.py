"""Prepare source-Windmill subject bindings inside the disposable test guest."""
import json
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys
import tempfile
import uuid

import recovery
import upgrade


ROOT = Path('/var/lib/terrace-windmill-source-subjects')
ACTIVE = ROOT / 'active'
INPUTS = '/var/lib/terrace-windmill-inputs'
ISSUER = 'https://identity.terrace.invalid/realms/terrace'
REVIEWED = 'local-editorial-admin@terrace.invalid'
DISTINCT = 'local-unapproved@terrace.invalid'
QUERY = """
SELECT json_agg(json_build_object('email', u.email, 'subject', u.id))
FROM user_entity u JOIN realm r ON r.id = u.realm_id
WHERE r.name = 'terrace' AND u.enabled AND u.email_verified
"""


def binding_sets(approved, identity):
    assert isinstance(identity, list) and 1 <= len(identity) <= 100
    subjects = {}
    for account in identity:
        assert set(account) == {'email', 'subject'}
        email, subject = account['email'], account['subject']
        assert isinstance(email, str) and email.endswith('@terrace.invalid') and email not in subjects
        assert str(uuid.UUID(subject)) == subject and subject not in subjects.values()
        subjects[email] = subject
    emails = {account['email'] for account in approved}
    assert len(emails) == len(approved) and 1 <= len(emails) <= 10
    assert emails <= subjects.keys()
    assert REVIEWED in emails and DISTINCT not in emails and DISTINCT in subjects
    accounts = [{'email': email, 'subject': subjects[email]} for email in sorted(emails)]
    original = {'issuer': ISSUER, 'accounts': accounts}
    mismatch = {'issuer': ISSUER, 'accounts': [
        {**account, 'subject': subjects[DISTINCT]} if account['email'] == REVIEWED else account
        for account in accounts
    ]}
    return original, mismatch


def write_private(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    with os.fdopen(fd, 'w') as output:
        json.dump(value, output, separators=(',', ':'))


def select(name, gid):
    assert ROOT.lstat().st_uid == 0 and ROOT.lstat().st_mode == stat.S_IFDIR | 0o700
    assert ACTIVE.lstat().st_uid == 0 and ACTIVE.lstat().st_gid == gid
    assert ACTIVE.lstat().st_mode == stat.S_IFDIR | 0o750
    path = ROOT / (name + '.json')
    assert path.lstat().st_uid == 0 and path.lstat().st_mode == stat.S_IFREG | 0o400
    assert 0 < path.stat().st_size <= 16384
    fd, temp = tempfile.mkstemp(dir=ACTIVE)
    try:
        with os.fdopen(fd, 'wb') as output:
            os.fchown(output.fileno(), 0, gid)
            os.fchmod(output.fileno(), 0o440)
            output.write(path.read_bytes())
        os.replace(temp, ACTIVE / 'subjects.json')
    finally:
        Path(temp).unlink(missing_ok=True)


def prepare(gid):
    _, approved = recovery.protected_input(INPUTS)
    result = subprocess.run(
        ['runuser', '-u', 'postgres', '--', 'psql', '-w', '-XAt',
         '-v', 'ON_ERROR_STOP=1', '-d', 'keycloak', '-c', QUERY],
        capture_output=True, timeout=8, check=True,
    )
    assert 0 < len(result.stdout) <= 16384
    original, mismatch = binding_sets(approved, json.loads(result.stdout))
    ROOT.mkdir(mode=0o700)
    ACTIVE.mkdir(mode=0o750)
    ACTIVE.chmod(0o750)
    os.chown(ACTIVE, 0, gid)
    write_private(ROOT / 'original.json', original)
    write_private(ROOT / 'mismatch.json', mismatch)
    select('original', gid)


def main(args):
    assert len(args) == 1 and args[0] in ('prepare', 'missing', 'mismatch', 'original', 'cleanup')
    upgrade.disposable_guest()
    user = pwd.getpwnam('terrace_windmill')
    assert user.pw_uid == user.pw_gid and user.pw_uid >= 10000
    if args[0] == 'prepare':
        prepare(user.pw_gid)
    elif args[0] == 'missing':
        assert ACTIVE.lstat().st_uid == 0 and ACTIVE.lstat().st_mode == stat.S_IFDIR | 0o750
        path = ACTIVE / 'subjects.json'
        assert path.lstat().st_uid == 0 and path.lstat().st_mode == stat.S_IFREG | 0o440
        path.unlink()
    elif args[0] == 'cleanup':
        for path in (ACTIVE / 'subjects.json', ROOT / 'mismatch.json', ROOT / 'original.json'):
            path.unlink()
        ACTIVE.rmdir()
        ROOT.rmdir()
    else:
        select(args[0], user.pw_gid)
    print('Windmill synthetic subject configuration passed.')


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except Exception:
        print('Windmill synthetic subject configuration failed; diagnostics suppressed.', file=sys.stderr)
        raise SystemExit(1)
