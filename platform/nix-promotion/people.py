"""Synthetic people for the promotion test. Prints no credential.

seed      give the test account a Documenso team, leave records in every service
          and keep one signed-in Windmill session
session   print the HTTP status that the kept Windmill session gets now
session-again  sign in again and keep that session
job NAME SECONDS [wait]  queue a Windmill job that is due in SECONDS and reports NAME when it
          runs. With `wait` it first keeps the worker busy until the test lets it go.
"""
import json
import os
from pathlib import Path
import sys
import urllib.parse

import checks
import recovery

INPUTS = Path('/var/lib/terrace-gateway-test')
IDENTITY = 'identity.terrace.invalid'
KEPT = Path('/root/windmill-session.json')
SERVICES = {'documenso': 'documents.terrace.invalid', 'windmill': 'windmill.terrace.invalid', 'vaultwarden': 'vault.terrace.invalid'}


def browser(service):
    return checks.Browser({SERVICES[service], IDENTITY}, {}, '/etc/terrace-test-ca.pem')


def person(name):
    [user] = [user for user in json.loads((INPUTS / 'windmill-browser.json').read_text())['users'] if user['username'] == name]
    return user


def seed():
    member = person('local-member')
    origin, client = 'https://' + SERVICES['documenso'], browser('documenso')
    _, answer = client.json(origin + '/api/auth/oauth/authorize/oidc', 'POST', {}, {'Origin': origin})
    client.request(client.identity_sign_in(answer['redirectUrl'], IDENTITY, member, origin + '/api/auth/callback/oidc'))
    checks.rpc(client, origin, 'organisation.create', {'name': 'Synthetic organisation'})
    [organisation] = checks.rpc(client, origin, 'organisation.internal.getOrganisationSession', query=True)
    checks.rpc(client, origin, 'team.create', {'organisationId': organisation['id'], 'teamName': 'Promotion check',
                                               'teamUrl': 'promotion-check', 'inheritMembers': True})
    [organisation] = checks.rpc(client, origin, 'organisation.internal.getOrganisationSession', query=True)
    checks.rpc(client, origin, 'folder.createFolder', {'name': 'Kept folder'}, team=organisation['teams'][0]['id'])
    keep_session()


def keep_session():
    origin, client = 'https://' + SERVICES['windmill'], browser('windmill')
    location = client.identity_sign_in(origin + '/api/oauth/login/keycloak', IDENTITY, person('local-alumni'),
                                       origin + '/user/login_callback/keycloak')
    answer = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
    status, _ = client.json(origin + '/api/oauth/login_callback/keycloak', 'POST',
                                {'code': answer['code'][0], 'state': answer['state'][0]})
    assert status == 200
    [token] = [cookie.value for cookie in client.cookies if cookie.name == 'token']
    KEPT.write_text(json.dumps(token))


def session():
    origin = 'https://' + SERVICES['windmill']
    status, _ = browser('windmill').json(origin + '/api/users/whoami', headers={'Cookie': 'token=' + json.loads(KEPT.read_text())})
    print(status)


def job(name, seconds, wait=None):
    jobs = 'http://127.0.0.1:18950/'
    content = f'until curl -sf {jobs}release >/dev/null; do sleep 1; done\n' if wait else ''
    request = {'content': content + f'curl -sf -X POST {jobs}{name} >/dev/null\n', 'language': 'bash', 'args': {},
               'path': 'f/synthetic/' + name}

    def probe(call):
        # This instance stops a job after 30 s (windmill/bootstrap.ts), too soon for the one that waits.
        status, _ = call('POST', f'/w/terrace/jobs/run/preview?scheduled_in_secs={int(seconds)}&timeout=600', request)
        assert status in (200, 201), status
    recovery.inspect('/var/lib/terrace-windmill-inputs', 18001, probe)


if __name__ == '__main__':
    os.umask(0o077)
    {'seed': seed, 'session': session, 'session-again': keep_session, 'job': job}[sys.argv[1]](*sys.argv[2:])
