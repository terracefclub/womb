"""Synthetic native sign-in/job acceptance; private receipts, fixed public errors.

create/verify retain only stable data identities, never a login cookie, so they
can also bracket an originals-off restore. disabled separately tests old cookies.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from urllib.parse import parse_qs, urlsplit
import uuid

ORIGIN = 'https://windmill.terrace.invalid'
KEYCLOAK_CALLBACK_PAGE = '/user/login_callback/keycloak'
KEYCLOAK_CALLBACK = '/oauth/login_callback/keycloak'
KEYCLOAK_COOKIE = '__Host-terrace-windmill-oidc'
ROOT = Path('/root/windmill-functional')
ROSTER_BUNDLE = Path('/etc/windmill-roster')
SOURCE_ALUMNI_SESSION = 'source-alumni-session.json'
CALLBACK_DIGESTS = 'callback-digests.json'
stage = 'private fixture validation'

FRONTEND_PATHS = {'/', '/user/login', '/env.js', '/api/version', '/api/oauth/list_logins',
                  '/api/users/email', '/api/users/whoami', '/api/users/is_first_time_setup',
                  '/api/users/is_password_login_disabled', '/api/workspaces/users'}


def frontend_route(url):
    try:
        value = urlsplit(url)
    except ValueError:
        return 'other-origin'
    if value.scheme != 'https' or value.netloc != 'windmill.terrace.invalid':
        return 'other-origin'
    if value.path in FRONTEND_PATHS:
        return value.path
    if re.fullmatch(r'/_app/immutable/(?:entry|chunks|nodes)/[a-zA-Z0-9_.-]{1,128}\.js', value.path):
        return value.path
    if value.path.startswith('/_app/'):
        return 'other-static-asset'
    return 'other-api' if value.path.startswith('/api/') else 'other-app-path'


def network_error_kind(value):
    return value if value in ['net::ERR_ABORTED', 'net::ERR_FAILED', 'net::ERR_NAME_NOT_RESOLVED',
                              'net::ERR_CERT_AUTHORITY_INVALID', 'net::ERR_CONNECTION_REFUSED',
                              'net::ERR_CONNECTION_RESET', 'net::ERR_TIMED_OUT', 'net::ERR_INSUFFICIENT_RESOURCES'] else 'other-network-error'


def page_error_kind(value):
    for text, label in [('Failed to fetch dynamically imported module', 'dynamic-import'),
                        ('does not provide an export named', 'missing-export'),
                        ('Cannot read properties of undefined', 'undefined-property'),
                        ("Unexpected token '<'", 'html-in-script'),
                        ('Failed to resolve module specifier', 'module-resolution')]:
        if text in value:
            return label
    return 'other-page-error'


def page_error_class(value):
    return value if value in ['Error', 'TypeError', 'ReferenceError', 'SyntaxError', 'RangeError', 'EvalError', 'URIError'] else 'other-error-class'


def frontend_facts():
    return {'responses': {}, 'requestFailures': [], 'pageErrors': [], 'consoleErrorCount': 0,
            'responsesTruncated': False, 'requestFailuresTruncated': False, 'pageErrorsTruncated': False,
            'pendingTruncated': False}


def auth_facts():
    return {'providerRequestObserved': False, 'callbackStatus': None, 'pkceS256': None, 'challengePresent': None}


def callback_no_store(headers):
    directives = {value.strip().lower() for value in headers.get('cache-control', '').split(',')}
    return {'private', 'no-store'} <= directives and 'public' not in directives


def completion_facts(value, owner, expected=None):
    expected = expected if expected is not None else {'status': 'synthetic-per-user-job-ok'}
    return {'success': value.get('success') if type(value.get('success')) is bool else None,
            'resultMatches': value.get('result') == expected,
            'ownerMatches': value.get('email') == owner['email'] and value.get('created_by') == owner['username']}


def wait_for_session_denial(status, clock=time.monotonic, pause=time.sleep):
    # Native session AUTH_CACHE entries live for 120s. Keep the observation
    # bounded without pretending that deleting the DB row flushes that cache.
    start = clock()
    deadline = start + 130
    while True:
        code = status()
        now = clock()
        assert now <= deadline
        if code == 401:
            return round((now - start) * 1000)
        assert code == 200 and now < deadline
        pause(min(0.5, deadline - now))


def frontend_response(facts, url, status, kind, mime):
    route = frontend_route(url)
    assert isinstance(status, int) and 100 <= status <= 599
    truncated = route not in facts and len(facts) >= 64
    if truncated:
        facts.pop(next(iter(facts)))
    facts.pop(route, None)
    facts[route] = {'status': status, 'kind': kind if kind in ['document', 'script', 'stylesheet', 'xhr', 'fetch', 'image', 'font'] else 'other',
                    'mime': mime if mime in ['application/javascript', 'text/javascript', 'text/html', 'application/json', 'text/css', 'image/svg+xml'] else 'other'}
    return not truncated


def private_read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        assert stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0
        assert 0 < info.st_size <= 131072
        value = os.read(fd, 131073)
        assert len(value) == info.st_size
        return json.loads(value)
    finally:
        os.close(fd)


def private_write(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def validated_receipt(value):
    assert set(value) == {'workspace', 'script', 'privateVariable', 'privateDigest', 'job', 'resultDigest', 'operator', 'administrator'}
    assert value['workspace'] == 'terrace' and value['script'] == 'f/sso-rehearsal/proof'
    assert re.fullmatch(r'u/[a-zA-Z0-9_-]{1,100}/sso-private', value['privateVariable'])
    assert all(re.fullmatch('[a-f0-9]{64}', value[key]) for key in ['privateDigest', 'resultDigest'])
    uuid.UUID(value['job'])
    for key in ['operator', 'administrator']:
        assert set(value[key]) == {'username', 'email'}
        assert re.fullmatch('[a-zA-Z0-9_-]{1,100}', value[key]['username'])
        assert value[key]['email'].endswith('@terrace.invalid')
    assert value['operator'] != value['administrator']
    return value



def validated_roster_receipt(value):
    assert set(value) == {'workspace', 'script', 'scriptDigest', 'sourceDigest', 'contractDigest', 'lockDigest', 'job', 'resultDigest', 'operator'}
    assert value['workspace'] == 'terrace' and value['script'] == 'f/sso-rehearsal/roster-proof'
    for key in ['scriptDigest', 'sourceDigest', 'contractDigest', 'lockDigest', 'resultDigest']:
        assert re.fullmatch('[a-f0-9]{64}', value[key])
    uuid.UUID(value['job'])
    owner = value['operator']
    assert set(owner) == {'username', 'email'}
    assert re.fullmatch('[a-zA-Z0-9_-]{1,100}', owner['username']) and owner['email'].endswith('@terrace.invalid')
    return value


def roster_bundle():
    values = []
    for name in ['roster-job.py', 'lock.txt', 'manifest.json']:
        fd = os.open(ROSTER_BUNDLE / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            assert stat.S_ISREG(info.st_mode) and 0 < info.st_size <= 262144
            value = os.read(fd, 262145)
            assert len(value) == info.st_size
            values.append(value)
        finally:
            os.close(fd)
    content, lock, raw = values
    manifest = json.loads(raw)
    assert set(manifest) == {'schema', 'scriptDigest', 'result'} and manifest['schema'] == 1
    assert manifest['scriptDigest'] == hashlib.sha256(content).hexdigest()
    expected = manifest['result']
    assert set(expected) == {'status', 'tests', 'sourceDigest', 'contractDigest', 'lockDigest'}
    assert expected['status'] == 'synthetic-roster-contract-ok' and type(expected['tests']) is int and expected['tests'] == 11
    assert all(re.fullmatch('[a-f0-9]{64}', expected[key]) for key in ['sourceDigest', 'contractDigest', 'lockDigest'])
    assert expected['lockDigest'] == hashlib.sha256(lock).hexdigest()
    return content.decode(), lock.decode(), manifest


def verify_secret_reads(read, admin, operator, alumni, receipt, ce):
    # CE 1.917 requires the code capability even for a secret in the
    # operator's own folder. Check a positive read and both denial paths.
    if ce:
        assert read(operator).status == 403
    positive = read(admin if ce else operator)
    assert positive.status == 200 and digest(positive.json()) == receipt['privateDigest']
    assert read(alumni).status == 401


def main(mode, roster=False, ce=False, source_keycloak=False, sessions_ended=False):
    global stage
    assert mode in ['create', 'verify', 'disabled', 'subject-mismatch', 'audit-unavailable']
    assert not ce or (roster and (mode == 'verify' or (mode == 'create' and source_keycloak)))
    assert not source_keycloak or ce or mode in ['disabled', 'subject-mismatch', 'audit-unavailable']
    assert mode not in ['subject-mismatch', 'audit-unavailable'] or source_keycloak
    assert not roster or mode in ['create', 'verify']
    assert not sessions_ended or mode == 'verify'
    info = ROOT.lstat()
    assert stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and info.st_mode & 0o077 == 0
    users = {user['username']: user for user in private_read(ROOT / 'credentials.json')['users']}
    from playwright.sync_api import sync_playwright
    active_page = None
    facts = auth_facts()
    callback_digests = set()
    job_facts = {'submissionStatus': None, 'uuidValid': False, 'pollStatus': None, 'pollCount': 0, 'completed': None}
    frontend = frontend_facts()
    pending = {}
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.environ['TERRACE_BROWSER_BINARY'], headless=True, args=['--no-sandbox'])
        contexts = []
        try:
            def context(state=None):
                ctx = browser.new_context(storage_state=state, locale='en-US')
                ctx.set_default_timeout(120000)
                contexts.append(ctx)
                return ctx

            def call(ctx, method, route, data=None):
                assert route.startswith('/') and not route.startswith('//')
                response = ctx.request.fetch(ORIGIN + '/api' + route, method=method, data=data, max_redirects=0, timeout=30000)
                assert len(response.body()) <= 1048576
                return response

            def whoami(ctx, expected):
                response = call(ctx, 'GET', '/users/whoami')
                assert response.status == 200
                user = response.json()
                assert user['email'] == users[expected]['email'] and user['login_type'] == 'keycloak' and user['disabled'] is False
                response = call(ctx, 'GET', '/w/terrace/users/whoami')
                assert response.status == 200
                member = response.json()
                admin = expected == 'local-editorial-admin'
                assert member['email'] == user['email'] and member['is_admin'] is admin and member['is_super_admin'] is admin
                assert member['operator'] is (not admin) and member['disabled'] is False
                assert re.fullmatch('[a-zA-Z0-9_-]{1,100}', member['username'])
                return {'username': member['username'], 'email': member['email']}

            def login(username, denied=False, refusal=401):
                nonlocal active_page, frontend, pending, facts
                active_page = None
                facts = auth_facts()
                login_facts = facts
                current, current_pending = frontend_facts(), {}
                frontend, pending = current, current_pending
                ctx = context()
                page = ctx.new_page()
                active_page = page
                def request(value):
                    if len(current_pending) < 128:
                        current_pending[id(value)] = frontend_route(value.url)
                    else:
                        current['pendingTruncated'] = True
                def response(value):
                    current_pending.pop(id(value.request), None)
                    if source_keycloak and value.request.resource_type == 'document':
                        url = urlsplit(value.url)
                        if url.scheme == 'https' and url.netloc == 'windmill.terrace.invalid' and url.path == KEYCLOAK_CALLBACK_PAGE:
                            login_facts['callbackPageNoReferrer'] = value.headers.get('referrer-policy') == 'no-referrer'
                            login_facts['callbackPageNoStore'] = callback_no_store(value.headers)
                    if not frontend_response(current['responses'], value.url, value.status, value.request.resource_type,
                                             value.headers.get('content-type', '').split(';', 1)[0].strip()):
                        current['responsesTruncated'] = True
                def request_failed(value):
                    current_pending.pop(id(value), None)
                    if len(current['requestFailures']) < 32:
                        current['requestFailures'].append({'route': frontend_route(value.url), 'error': network_error_kind(value.failure)})
                    else:
                        current['requestFailuresTruncated'] = True
                def page_error(value):
                    if len(current['pageErrors']) < 16:
                        current['pageErrors'].append({'class': page_error_class(getattr(value, 'name', None)), 'kind': page_error_kind(str(value))})
                    else:
                        current['pageErrorsTruncated'] = True
                def console(value):
                    if value.type == 'error':
                        current['consoleErrorCount'] = min(1000, current['consoleErrorCount'] + 1)
                page.on('request', request)
                page.on('response', response)
                page.on('requestfailed', request_failed)
                page.on('pageerror', page_error)
                page.on('console', console)
                page.goto(ORIGIN + '/user/login?no_sso=1')
                with page.expect_request(lambda request: urlsplit(request.url).hostname == 'identity.terrace.invalid' and urlsplit(request.url).path.endswith('/protocol/openid-connect/auth')) as auth:
                    page.get_by_role('button', name='Continue with Keycloak', exact=True).click()
                facts['providerRequestObserved'] = True
                params = parse_qs(urlsplit(auth.value.url).query)
                facts['pkceS256'] = params.get('code_challenge_method') == ['S256']
                facts['challengePresent'] = bool(re.fullmatch('[a-zA-Z0-9_-]{43,128}', params.get('code_challenge', [''])[0]))
                assert facts['pkceS256'] and facts['challengePresent']
                assert params.get('client_id') == ['terrace-windmill'] and params.get('response_type') == ['code']
                assert params.get('redirect_uri') == [ORIGIN + '/user/login_callback/keycloak']
                negative_callbacks = []
                exercise_binding = source_keycloak and ce and username == 'local-editorial-admin'
                if source_keycloak:
                    for key in ['state', 'nonce']:
                        assert re.fullmatch('[a-zA-Z0-9_-]{22,128}', params.get(key, [''])[0])
                    [binding] = [cookie for cookie in ctx.cookies(ORIGIN) if cookie['name'] == KEYCLOAK_COOKIE]
                    assert binding['secure'] and binding['httpOnly'] and binding['path'] == '/' and binding['sameSite'] == 'Lax'
                if exercise_binding:
                    def observe_callback(route):
                        # Send the same authorization response independently
                        # of its initiating browser, then change only its state
                        # in the initiating browser. The valid exchange follows.
                        try:
                            body = route.request.post_data_json
                            assert body['state'] == params['state'][0]
                            wrong_state = ('0' if body['state'][0] != '0' else '1') + body['state'][1:]
                            negative_callbacks.append(call(anonymous, 'POST', KEYCLOAK_CALLBACK, body).status)
                            negative_callbacks.append(call(ctx, 'POST', KEYCLOAK_CALLBACK, {**body, 'state': wrong_state}).status)
                        finally:
                            route.continue_()
                    page.route(ORIGIN + '/api' + KEYCLOAK_CALLBACK, observe_callback)
                page.locator('#username').fill(username)
                page.locator('#password').fill(users[username]['password'])
                with page.expect_response(lambda response: urlsplit(response.url).hostname == 'windmill.terrace.invalid' and urlsplit(response.url).path == '/api' + KEYCLOAK_CALLBACK) as callback:
                    page.locator('#kc-login').click()
                facts['callbackStatus'] = callback.value.status
                if source_keycloak:
                    assert facts.get('callbackPageNoReferrer') is True
                    assert facts.get('callbackPageNoStore') is True and callback_no_store(callback.value.headers)
                    received_code = callback.value.request.post_data_json['code']
                    assert re.fullmatch(r'[a-zA-Z0-9._~-]{16,2048}', received_code)
                    callback_digests.add(hashlib.sha256(received_code.encode('ascii')).hexdigest())
                if denied:
                    # Authentication/approval refusal, never a server error or a
                    # successful callback followed by a misleading empty screen.
                    assert callback.value.status in ([refusal] if source_keycloak else [400, 401, 403])
                    assert call(ctx, 'GET', '/users/whoami').status == 401
                else:
                    assert callback.value.status == 200
                    if source_keycloak:
                        [session] = [cookie for cookie in ctx.cookies(ORIGIN) if cookie['name'] == 'token']
                        assert session['secure'] and session['httpOnly']
                        assert all(cookie['name'] != KEYCLOAK_COOKIE for cookie in ctx.cookies(ORIGIN))
                    if exercise_binding:
                        facts['bindingDenials'] = negative_callbacks
                        assert negative_callbacks == [401, 401]
                        replay = context({'cookies': [binding], 'origins': []})
                        assert any(cookie['name'] == KEYCLOAK_COOKIE for cookie in replay.cookies(ORIGIN))
                        facts['replayStatus'] = call(replay, 'POST', KEYCLOAK_CALLBACK, callback.value.request.post_data_json).status
                        assert facts['replayStatus'] == 401
                        assert call(replay, 'GET', '/users/whoami').status == 401
                    whoami(ctx, username)
                return ctx

            stage = 'public password and anonymous denial'
            anonymous = context()
            for route in ['/auth/login']:
                assert call(anonymous, 'POST', route, {'email': 'admin@windmill.dev', 'password': 'changeme'}).status == 403
            assert call(anonymous, 'GET', '/users/whoami').status == 401
            if mode == 'subject-mismatch':
                stage = 'verified approved email with subject mismatch'
                login('local-editorial-admin', denied=True)
                stage = 'remaining approved subject while mismatch is active'
                login('local-member')
            elif mode == 'audit-unavailable':
                stage = 'approved sign-in without a writable audit'
                login('local-member', denied=True, refusal=503)
            elif mode == 'disabled':
                stage = 'existing revoked session denial'
                session_path = ROOT / (SOURCE_ALUMNI_SESSION if source_keycloak else 'alumni-session.json')
                old = context(private_read(session_path))
                delay = wait_for_session_denial(lambda: call(old, 'GET', '/w/terrace/users/whoami').status)
                private_write(ROOT / 'revocation.json', {'deniedAfterMs': delay})
                assert call(old, 'GET', '/users/whoami').status == 401
                stage = 'fresh revoked OIDC denial'
                login('local-alumni', denied=True)
                stage = 'fresh remaining approved identities after revocation'
                admin, operator = login('local-editorial-admin'), login('local-member')
                assert whoami(admin, 'local-editorial-admin') != whoami(operator, 'local-member')
            else:
                stage = 'unknown per-user OIDC denial'
                login('local-unapproved', denied=True)
                stage = 'distinct approved administrator and operator OIDC'
                admin, operator = login('local-editorial-admin'), login('local-member')
                admin_id, operator_id = whoami(admin, 'local-editorial-admin'), whoami(operator, 'local-member')
                assert admin_id != operator_id
                stage = 'operator administration denial'
                # Native 1.861 keeps superadmin denial at 401; its workspace
                # author-capability gate uses PermissionDenied (403).
                assert call(operator, 'GET', '/users/list_as_super_admin').status == 401
                assert call(operator, 'POST', '/w/terrace/scripts/create', {'path': 'u/' + operator_id['username'] + '/forbidden', 'summary': 'Synthetic forbidden', 'content': 'true', 'language': 'bash'}).status == 403
                if mode == 'create':
                    stage = 'native private variable and executable script creation'
                    private_path = 'u/' + operator_id['username'] + '/sso-private'
                    private_value = os.urandom(32).hex()
                    assert call(admin, 'POST', '/w/terrace/variables/create', {'path': private_path, 'value': private_value, 'is_secret': True, 'description': 'Synthetic isolation proof'}).status == 201
                    assert call(admin, 'POST', '/w/terrace/folders/create', {'name': 'sso-rehearsal', 'summary': 'Synthetic SSO worker proof', 'owners': ['u/' + admin_id['username']], 'extra_perms': {'g/all': False}}).status == 200
                    result = {'status': 'synthetic-per-user-job-ok'}
                    content = "printf '%s\\n' '" + json.dumps(result, separators=(',', ':')) + "' > result.json\n"
                    assert call(admin, 'POST', '/w/terrace/scripts/create', {'path': 'f/sso-rehearsal/proof', 'summary': 'Synthetic per-user worker proof', 'content': content, 'language': 'bash', 'timeout': 20}).status == 201
                    receipt = {'workspace': 'terrace', 'script': 'f/sso-rehearsal/proof', 'privateVariable': private_path, 'privateDigest': digest(private_value), 'operator': operator_id, 'administrator': admin_id}
                else:
                    receipt = validated_receipt(private_read(ROOT / 'receipt.json'))
                    assert receipt['operator'] == operator_id and receipt['administrator'] == admin_id
                    previous = call(operator, 'GET', '/w/terrace/jobs_u/completed/get/' + receipt['job'])
                    assert previous.status == 200 and previous.json()['success'] is True
                    assert digest(previous.json()['result']) == receipt['resultDigest']
                stage = 'per-user private value isolation'
                alumni = login('local-alumni')
                verify_secret_reads(
                    lambda user: call(user, 'GET', '/w/terrace/variables/get_value/' + receipt['privateVariable']),
                    admin, operator, alumni, receipt, ce,
                )
                if mode == 'create':
                    private_write(ROOT / 'alumni-session.json', alumni.storage_state())
                    # Folder ACLs are cached per session for 120 seconds. The
                    # administrator created this folder after the first login;
                    # a fresh native session observes its actual read/run grant.
                    stage = 'fresh operator shared-folder session'
                    operator = login('local-member')
                    assert whoami(operator, 'local-member') == operator_id
                stage = 'approved operator real worker execution'
                started = call(operator, 'POST', '/w/terrace/jobs/run/p/' + receipt['script'], {})
                job_facts['submissionStatus'] = started.status
                assert started.status in [200, 201]
                job = started.text().strip().strip('"')
                uuid.UUID(job)
                job_facts['uuidValid'] = True
                deadline = time.monotonic() + 60
                while True:
                    finished = call(operator, 'GET', '/w/terrace/jobs_u/completed/get/' + job)
                    job_facts['pollStatus'] = finished.status
                    job_facts['pollCount'] = min(121, job_facts['pollCount'] + 1)
                    if finished.status == 200:
                        completed = finished.json()
                        job_facts['completed'] = completion_facts(completed, operator_id)
                        assert completed['success'] is True and completed['result'] == {'status': 'synthetic-per-user-job-ok'}
                        assert completed['email'] == operator_id['email'] and completed['created_by'] == operator_id['username']
                        break
                    assert finished.status == 404 and time.monotonic() < deadline
                    time.sleep(0.5)
                if mode == 'create':
                    receipt.update(job=job, resultDigest=digest(completed['result']))
                    private_write(ROOT / 'receipt.json', validated_receipt(receipt))
                if roster:
                    stage = 'reviewed original roster worker preparation'
                    roster_content, roster_lock, manifest = roster_bundle()
                    expected = manifest['result']
                    roster_path = 'f/sso-rehearsal/roster-proof'
                    if mode == 'create':
                        assert call(admin, 'POST', '/w/terrace/scripts/create', {'path': roster_path, 'summary': 'Synthetic original roster contract', 'content': roster_content, 'lock': roster_lock, 'language': 'python3', 'timeout': 30}).status == 201
                        roster_receipt = {'workspace': 'terrace', 'script': roster_path, 'scriptDigest': manifest['scriptDigest'],
                                          'operator': operator_id, **{key: expected[key] for key in ['sourceDigest', 'contractDigest', 'lockDigest']}}
                    else:
                        roster_receipt = validated_roster_receipt(private_read(ROOT / 'roster-receipt.json'))
                        assert roster_receipt['operator'] == operator_id and roster_receipt['scriptDigest'] == manifest['scriptDigest']
                        assert all(roster_receipt[key] == expected[key] for key in ['sourceDigest', 'contractDigest', 'lockDigest'])
                        retained = call(operator, 'GET', '/w/terrace/jobs_u/completed/get/' + roster_receipt['job'])
                        assert retained.status == 200
                        assert all(completion_facts(retained.json(), operator_id, expected).values())
                        assert digest(retained.json()['result']) == roster_receipt['resultDigest']
                    stored = call(admin, 'GET', '/w/terrace/scripts/get/p/' + roster_path)
                    assert stored.status == 200
                    stored = stored.json()
                    assert stored['content'] == roster_content and stored['lock'] == roster_lock and stored['language'] == 'python3'
                    stage = 'approved operator original roster worker execution'
                    started = call(operator, 'POST', '/w/terrace/jobs/run/p/' + roster_path, {})
                    job_facts = {'submissionStatus': started.status, 'uuidValid': False, 'pollStatus': None, 'pollCount': 0, 'completed': None}
                    assert started.status in [200, 201]
                    roster_job = started.text().strip().strip('"')
                    uuid.UUID(roster_job)
                    job_facts['uuidValid'] = True
                    deadline = time.monotonic() + 60
                    while True:
                        finished = call(operator, 'GET', '/w/terrace/jobs_u/completed/get/' + roster_job)
                        job_facts['pollStatus'] = finished.status
                        job_facts['pollCount'] = min(121, job_facts['pollCount'] + 1)
                        if finished.status == 200:
                            completed = finished.json()
                            job_facts['completed'] = completion_facts(completed, operator_id, expected)
                            assert all(job_facts['completed'].values())
                            break
                        assert finished.status == 404 and time.monotonic() < deadline
                        time.sleep(0.5)
                    if mode == 'create':
                        roster_receipt.update(job=roster_job, resultDigest=digest(completed['result']))
                        private_write(ROOT / 'roster-receipt.json', validated_roster_receipt(roster_receipt))
                if mode == 'verify':
                    # Prove this exact retained cookie is still usable after
                    # every other login/restart, immediately before removal.
                    retained_session = context(private_read(ROOT / 'alumni-session.json'))
                    if sessions_ended:
                        # Approving first bindings, or a rollback, ends every earlier session.
                        stage = 'ended earlier session denied'
                        assert call(retained_session, 'GET', '/users/whoami').status == 401
                    else:
                        stage = 'retained alumni session positive before revocation'
                        whoami(retained_session, 'local-alumni')
                    if source_keycloak or sessions_ended:
                        whoami(alumni, 'local-alumni')
                        [session] = [cookie for cookie in alumni.cookies(ORIGIN) if cookie['name'] == 'token']
                        private_write(ROOT / SOURCE_ALUMNI_SESSION, {'cookies': [session], 'origins': []})
            if source_keycloak:
                assert 1 <= len(callback_digests) <= 16
                private_write(ROOT / CALLBACK_DIGESTS, sorted(callback_digests))
            print('Windmill functional browser phase ' + mode + ' passed.')
        except Exception as error:
            # Private actual-page evidence corrects selectors without guessing.
            try:
                value = {'stage': stage, 'facts': facts, 'frontend': frontend,
                         'job': job_facts,
                         'exceptionClass': type(error).__name__ if type(error).__name__ in ['AssertionError', 'TimeoutError', 'Error', 'ValueError'] else 'other-exception'}
                frontend['pendingRoutes'] = {}
                for route in list(pending.values())[-64:]:
                    frontend['pendingRoutes'][route] = frontend['pendingRoutes'].get(route, 0) + 1
                frontend['pendingTruncated'] |= len(pending) > 64
                # Preserve bounded facts before optional renderer calls, which
                # may fail or stall when the frontend process itself is broken.
                private_write(ROOT / ('failure-' + mode + '.json'), value)
                if active_page is not None:
                    try:
                        state = active_page.evaluate("({ready:document.readyState,globalLoader:!!document.querySelector('#svelte-global-loader')})")
                        document = {'ready': state['ready'] if state['ready'] in ['loading', 'interactive', 'complete'] else 'other',
                                    'globalLoader': bool(state['globalLoader'])}
                    except Exception:
                        document = {'ready': 'unavailable', 'globalLoader': None}
                    private_write(ROOT / ('failure-' + mode + '-dom.json'), document)
                if active_page is not None:
                    active_page.screenshot(path=str(ROOT / ('failure-' + mode + '.png')), mask=[active_page.locator('input'), active_page.locator('pre')])
                    (ROOT / ('failure-' + mode + '.png')).chmod(0o600)
            except Exception:
                pass
            raise
        finally:
            for ctx in contexts:
                ctx.close()
            browser.close()


def entrypoint():
    try:
        flags = sys.argv[2:]
        assert len(sys.argv) >= 2 and flags in (
            [], ['--roster'], ['--roster', '--ce'], ['--source-keycloak'],
            ['--roster', '--ce', '--source-keycloak'], ['--roster', '--ce', '--source-keycloak', '--sessions-ended'],
            ['--roster', '--sessions-ended'],
        )
        main(sys.argv[1], roster='--roster' in flags, ce='--ce' in flags, source_keycloak='--source-keycloak' in flags,
             sessions_ended='--sessions-ended' in flags)
    except Exception:
        print('Windmill functional check failed at ' + stage + '; private diagnostics suppressed.', file=sys.stderr)
        raise SystemExit(1)


if __name__ == '__main__':
    entrypoint()
