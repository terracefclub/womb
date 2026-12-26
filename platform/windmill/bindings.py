"""Provision Windmill's approved Keycloak subjects without printing identities.

propose           pair every approved user with their Keycloak subject for review
approve DIGEST    accept exactly the reviewed proposal
install           deliver the approved bindings to the server's runtime directory

The approved file lives in the backed-up bindings directory (the inputs directory
unless the host keeps them apart). A replacement host installs it from there
after a restore. Nothing derives it again.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

import recovery


APPROVED = 'subjects.json'
PROPOSED = 'subjects.proposed.json'
LIMIT = 16384
SERVER = 'podman-terrace-windmill-server.service'
EMAIL = re.compile(r'[a-z0-9._+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+')
SUBJECT = re.compile(r'[\x21-\x7e]{1,255}')
KEYCLOAK_QUERY = """SELECT coalesce(json_agg(json_build_object('email', lower(u.email), 'subject', u.id)), '[]')
FROM public.user_entity u JOIN public.realm r ON r.id = u.realm_id
WHERE r.name = 'terrace' AND u.enabled AND u.email_verified
AND lower(u.email) IN (SELECT json_array_elements_text(:'emails'::json))"""
# MCP grants outlive their access tokens and can mint new ones.
SESSIONS_QUERY = """SELECT (SELECT count(*) FROM public.token WHERE email IN %(emails)s)
+ (SELECT count(*) FROM public.mcp_oauth_refresh_token WHERE user_email IN %(emails)s)
+ (SELECT count(*) FROM public.mcp_oauth_server_code WHERE user_email IN %(emails)s)""" % {
    'emails': "(SELECT json_array_elements_text(:'emails'::json))"}
REVOKE_QUERY = """BEGIN;
DELETE FROM public.token WHERE email IN (SELECT json_array_elements_text(:'emails'::json));
DELETE FROM public.mcp_oauth_refresh_token WHERE user_email IN (SELECT json_array_elements_text(:'emails'::json));
DELETE FROM public.mcp_oauth_server_code WHERE user_email IN (SELECT json_array_elements_text(:'emails'::json));
COMMIT"""


class Rejected(Exception):
    """A fixed explanation that is safe to show."""


def require(condition, message):
    if not condition:
        raise Rejected(message)


def encode(issuer, accounts):
    rows = [{'email': email, 'subject': accounts[email]} for email in sorted(accounts)]
    return (json.dumps({'issuer': issuer, 'accounts': rows}, indent=1) + '\n').encode()


def parse(body):
    """Return issuer and accounts, using the same limits as the sign-in handler."""
    try:
        value = json.loads(body)
        assert isinstance(value, dict) and set(value) == {'issuer', 'accounts'}
        assert isinstance(value['issuer'], str) and isinstance(value['accounts'], list)
        accounts = {}
        for row in value['accounts']:
            assert isinstance(row, dict) and set(row) == {'email', 'subject'}
            email, subject = row['email'], row['subject']
            assert isinstance(email, str) and len(email) <= 254 and EMAIL.fullmatch(email)
            assert email != 'admin@windmill.dev' and email not in accounts
            assert isinstance(subject, str) and SUBJECT.fullmatch(subject) and subject not in accounts.values()
            accounts[email] = subject
        assert 1 <= len(accounts) <= 10
        return value['issuer'], accounts
    except (AssertionError, KeyError, TypeError, ValueError):
        raise Rejected('the binding file is not valid') from None


def read(path, owner=0):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise Rejected('the binding file cannot be read') from None
    with os.fdopen(fd, 'rb') as source:
        info = os.fstat(source.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == owner and stat.S_IMODE(info.st_mode) == 0o400,
                'binding files must be root-owned with mode 0400')
        body = source.read(LIMIT + 1)
    require(0 < len(body) <= LIMIT, 'the binding file has an invalid size')
    return body


def replace(directory, name, body, mode=0o400, gid=None):
    fd, temporary = tempfile.mkstemp(dir=directory, prefix='.' + name + '.')
    try:
        with os.fdopen(fd, 'wb') as output:
            if gid is not None:
                os.fchown(output.fileno(), -1, gid)
            os.fchmod(output.fileno(), mode)
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, Path(directory) / name)
    finally:
        Path(temporary).unlink(missing_ok=True)


def approvals(inputs, owner=0):
    """The issuer and approved addresses from the protected bootstrap input."""
    try:
        _, users = recovery.protected_input(inputs, owner)
        with open(Path(inputs) / 'bootstrap.json', 'rb') as source:
            issuer = json.load(source)['issuer']
        assert isinstance(issuer, str)
    except Exception:
        raise Rejected('the protected bootstrap input is not valid') from None
    return issuer, {user['email'] for user in users}


def query(statement, emails, database):
    # Worker jobs share the owner of Windmill's tables and could attach triggers
    # to them. Use that same role there, never the PostgreSQL superuser.
    # Its triggers need the ordinary search path. Superuser queries do not.
    role, options = ('terrace_windmill', '') if database == 'terrace_windmill' else ('postgres', '-c search_path=pg_catalog')
    try:
        result = subprocess.run(
            ['runuser', '-u', role, '--', 'psql', '-w', '-XqAt', '-v', 'ON_ERROR_STOP=1', '-h', '/run/postgresql',
             '-v', 'emails=' + json.dumps(sorted(emails)), '-d', database],
            env={**os.environ, 'PGOPTIONS': options}, input=statement.encode(), capture_output=True, timeout=15, check=True,
        )
    except (OSError, subprocess.SubprocessError):
        raise Rejected('the local ' + database + ' database query failed') from None
    require(len(result.stdout) <= LIMIT, 'the database returned too much data')
    return result.stdout.decode().strip()


def server_stopped():
    """A server that is still starting may already have read the previous bindings."""
    state = subprocess.run(['systemctl', 'show', '--property=ActiveState', '--value', SERVER],
                           capture_output=True, timeout=10, check=True).stdout.strip()
    return state in (b'inactive', b'failed')


def propose(inputs, run=query, owner=0, bindings=None):
    bindings = bindings or inputs
    issuer, wanted = approvals(inputs, owner)
    rows = json.loads(run(KEYCLOAK_QUERY, wanted, 'keycloak'))
    found = {}
    for row in rows:
        require(row['email'] not in found, 'Keycloak has more than one account for an approved address')
        found[row['email']] = row['subject']
    require(set(found) == wanted,
            f'{len(wanted - set(found))} approved address(es) have no enabled, verified Keycloak account')
    body = encode(issuer, found)
    parse(body)
    replace(bindings, PROPOSED, body)
    current = read(Path(bindings) / APPROVED, owner)
    before = parse(current)[1] if current else {}
    return (f'Proposed {len(found)} bindings: {len(set(found) - set(before))} new, '
            f'{sum(before.get(email, subject) != subject for email, subject in found.items())} with a changed subject, '
            f'{len(set(before) - set(found))} removed.\n'
            f'Review {Path(bindings) / PROPOSED} and approve SHA-256 {hashlib.sha256(body).hexdigest()}')


def approve(inputs, digest, run=query, stopped=server_stopped, owner=0, bindings=None):
    bindings = bindings or inputs
    body = read(Path(bindings) / PROPOSED, owner)
    require(body is not None, 'there is no proposal to approve')
    require(re.fullmatch('[0-9a-f]{64}', digest) and hashlib.sha256(body).hexdigest() == digest,
            'the digest does not match the current proposal')
    issuer, accounts = parse(body)
    expected, wanted = approvals(inputs, owner)
    require(issuer == expected and set(accounts) == wanted, 'the approved users changed after this proposal')
    current = read(Path(bindings) / APPROVED, owner)
    before = parse(current)[1] if current else {}
    # A different subject is a different person, and without an approved binding
    # nothing shows who holds existing sessions. End them while the server cannot
    # accept a sign-in under the previous bindings. The next start installs these.
    affected = {email for email, subject in accounts.items() if before.get(email) != subject}
    if affected:
        require(stopped(), 'stop the Windmill server before adding or changing a binding')
        run(REVOKE_QUERY, affected, 'terrace_windmill')
        require(run(SESSIONS_QUERY, affected, 'terrace_windmill') == '0', 'previous sessions remain')
        require(stopped(), 'the Windmill server started during approval; stop it and approve again')
    replace(bindings, APPROVED, body)
    (Path(bindings) / PROPOSED).unlink()
    return f'Approved {len(accounts)} bindings. The next server start installs them.'


def install(inputs, runtime, gid, owner=0, bindings=None):
    bindings = bindings or inputs
    runtime = Path(runtime)
    runtime.mkdir(mode=0o750, exist_ok=True)
    info = runtime.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == owner, 'the runtime binding directory is not protected')
    os.chown(runtime, -1, gid)
    runtime.chmod(0o750)
    try:
        body = read(Path(bindings) / APPROVED, owner)
        require(body is not None, 'no approved bindings; restore their directory or propose and approve them')
        issuer, accounts = parse(body)
        expected, wanted = approvals(inputs, owner)
        require(issuer == expected, 'the bindings belong to a different issuer')
        require(wanted <= set(accounts), 'an approved user has no binding')
        # Removing an approval also withdraws its binding.
        body = encode(issuer, {email: accounts[email] for email in wanted})
        replace(runtime, 'subjects.json', body, 0o440, gid)
    except BaseException:
        # Without a valid file the server offers no sign-in.
        (runtime / 'subjects.json').unlink(missing_ok=True)
        raise
    return f'Installed {len(wanted)} bindings.'


def main(args):
    inputs, bindings, runtime, gid, *command = args
    require(os.geteuid() == 0, 'run this command as root')
    if command == ['propose']:
        return propose(inputs, bindings=bindings)
    if len(command) == 2 and command[0] == 'approve':
        return approve(inputs, command[1], bindings=bindings)
    if command == ['install']:
        return install(inputs, runtime, int(gid), bindings=bindings)
    raise Rejected('use propose, approve DIGEST or install')


if __name__ == '__main__':
    os.umask(0o077)
    try:
        print(main(sys.argv[1:]))
    except Rejected as error:
        print('Windmill bindings rejected: ' + str(error) + '.', file=sys.stderr)
        raise SystemExit(1)
    except Exception:
        print('Windmill bindings failed; diagnostics suppressed.', file=sys.stderr)
        raise SystemExit(1)
