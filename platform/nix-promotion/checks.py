"""Sign in to one service as a person would, then write and read one synthetic record.

The host talks to its own gateway with the public names and full certificate
verification. The identity provider sees an ordinary sign-in by the test account.
Nothing here prints a response, an address or a credential.
"""
import base64
import hashlib
import http.client
import http.cookiejar
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import recovery

LIMIT = 2 * 1024 * 1024
# Lets this program, and nothing else on the host, through a closed gateway. Set for each attempt.
PASS = ''
DEVICE = uuid.uuid5(uuid.NAMESPACE_URL, 'https://terracefclub.org/promotion-check')


class CheckFailed(Exception):
    """A fixed explanation that is safe to show."""


def require(condition, message):
    if not condition:
        raise CheckFailed(message)


def canary(path, owner=0):
    """The test account: a root-only file with username, password and email."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as source:
            info = os.fstat(source.fileno())
            assert stat.S_ISREG(info.st_mode) and info.st_uid == owner and stat.S_IMODE(info.st_mode) == 0o400
            value = json.loads(source.read(4097))
        assert set(value) == {'username', 'password', 'email'}
        assert all(isinstance(item, str) and item for item in value.values())
        return value
    except (OSError, ValueError, AssertionError, TypeError):
        raise CheckFailed(f'the test account file {path} is missing, not root-only (mode 0400) or not valid') from None


class LoginForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.action, self.fields, self.inside = None, {}, False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'form' and attrs.get('id') == 'kc-form-login':
            self.action, self.inside = attrs.get('action'), True
        if self.inside and tag == 'input' and attrs.get('name') and attrs.get('type') == 'hidden':
            self.fields[attrs['name']] = attrs.get('value') or ''

    def handle_endtag(self, tag):
        if tag == 'form':
            self.inside = False


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def connection(addresses):
    class Connection(http.client.HTTPSConnection):
        # Certificate and name checks stay those of the public name.
        def connect(self):
            raw = socket.create_connection((addresses.get(self.host, self.host), self.port), self.timeout)
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
    return Connection


class Browser:
    def __init__(self, hosts, addresses, authority):
        context = ssl.create_default_context(cafile=authority)
        connect = connection(addresses)

        class Local(urllib.request.HTTPSHandler):
            def https_open(self, request):
                return self.do_open(connect, request, context=context)

        self.hosts, self.cookies = hosts, http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect(), Local(context=context),
            urllib.request.HTTPCookieProcessor(self.cookies))

    def request(self, url, method='GET', data=None, headers=None):
        parts = urllib.parse.urlsplit(url)
        require(parts.scheme == 'https' and parts.netloc in self.hosts, 'a page led to an unexpected address')
        headers = {**(headers or {}), **({'X-Terrace-Promotion': PASS} if PASS else {})}
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            response = self.opener.open(request, timeout=20)
        except urllib.error.HTTPError as error:
            response = error
        except (OSError, http.client.HTTPException):
            raise CheckFailed('the gateway did not answer') from None
        with response:
            body = response.read(LIMIT + 1)
            require(len(body) <= LIMIT, 'an answer was too large')
            return response.status, response.headers, body

    def json(self, url, method='GET', data=None, headers=None):
        headers = {**(headers or {}), **({'Content-Type': 'application/json'} if data is not None else {})}
        status, _, body = self.request(url, method, None if data is None else json.dumps(data).encode(), headers)
        try:
            return status, json.loads(body) if body else None
        except ValueError:
            return status, body.decode('utf-8', 'replace')

    def form(self, url, fields, headers=None):
        return self.request(url, 'POST', urllib.parse.urlencode(fields).encode(),
                            {**(headers or {}), 'Content-Type': 'application/x-www-form-urlencoded'})

    def identity_sign_in(self, url, identity, account, callback):
        """Follow the redirect to the identity provider and return its answer for `callback`."""
        for _ in range(8):
            status, headers, body = self.request(url)
            if status not in (301, 302, 303, 307):
                break
            url = urllib.parse.urljoin(url, headers['Location'])
        page = LoginForm()
        page.feed(body.decode('utf-8', 'replace'))
        require(status == 200 and page.action and page.action.startswith(f'https://{identity}/realms/terrace/'),
                'the identity provider showed no sign-in form')
        status, headers, _ = self.form(page.action, {**page.fields, 'username': account['username'],
                                                     'password': account['password'], 'credentialId': ''})
        location = headers.get('Location') or ''
        require(status in (302, 303) and location.startswith(callback + '?'),
                'the identity provider did not accept the test account (wrong password, or it asks for another step)')
        return location


def challenge():
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b'=').decode()


def rpc(browser, origin, name, value=None, query=False, team=None):
    """One call of Documenso's own API, as its pages make it."""
    headers = {'Origin': origin, **({'x-team-id': str(team)} if team is not None else {})}
    body = {'json': value} if value is not None else {'json': None, 'meta': {'values': ['undefined']}}
    url = f'{origin}/api/trpc/{name}'
    if query:
        status, answer = browser.json(url + '?input=' + urllib.parse.quote(json.dumps(body)), headers=headers)
    else:
        status, answer = browser.json(url, 'POST', body, headers)
    require(status == 200 and isinstance(answer, dict), f'Documenso refused {name}')
    return answer['result']['data'].get('json')


def documenso(browser, service, identity, account, label):
    origin = f'https://{service["hostname"]}'
    status, answer = browser.json(origin + '/api/auth/oauth/authorize/oidc', 'POST', {}, {'Origin': origin})
    require(status == 200 and isinstance(answer, dict) and answer.get('redirectUrl'), 'Documenso offered no sign-in')
    location = browser.identity_sign_in(answer['redirectUrl'], identity, account, origin + '/api/auth/callback/oidc')
    browser.request(location)
    status, answer = browser.json(origin + '/api/auth/session')
    require(status == 200 and isinstance(answer, dict) and (answer.get('user') or {}).get('email') == account['email'],
            'Documenso did not sign the test account in')
    organisations = rpc(browser, origin, 'organisation.internal.getOrganisationSession', query=True)
    teams = [team['id'] for organisation in organisations for team in organisation['teams']]
    require(teams, 'the test account belongs to no Documenso team, so it cannot write a folder')
    folder = rpc(browser, origin, 'folder.createFolder', {'name': label}, team=teams[0])['id']
    try:
        found = rpc(browser, origin, 'folder.getFolders', {}, query=True, team=teams[0])['folders']
        require([row['name'] for row in found if row['id'] == folder] == [label], 'Documenso did not keep the test folder')
    finally:
        rpc(browser, origin, 'folder.deleteFolder', {'folderId': folder}, team=teams[0])


def vaultwarden(browser, service, identity, account, label):
    origin = f'https://{service["hostname"]}'
    verifier, digest = challenge()
    redirect, state = origin + '/sso-connector.html', secrets.token_urlsafe(24)
    query = urllib.parse.urlencode({'client_id': 'web', 'redirect_uri': redirect, 'response_type': 'code',
                                    'scope': 'api offline_access', 'state': state, 'code_challenge': digest,
                                    'code_challenge_method': 'S256', 'response_mode': 'query'})
    location = browser.identity_sign_in(origin + '/identity/connect/authorize?' + query, identity, account,
                                        origin + '/identity/connect/oidc-signin')
    status, headers, _ = browser.request(location)
    answer = urllib.parse.parse_qs(urllib.parse.urlsplit(headers.get('Location') or '').query)
    require(status == 307 and answer.get('state') == [state] and answer.get('code'), 'Vaultwarden did not accept the sign-in')
    status, _, body = browser.form(origin + '/identity/connect/token', {
        'grant_type': 'authorization_code', 'client_id': 'web', 'code': answer['code'][0], 'code_verifier': verifier,
        'redirect_uri': redirect, 'scope': 'api offline_access', 'deviceType': '9', 'deviceIdentifier': str(DEVICE),
        'deviceName': 'promotion-check'}, {'Bitwarden-Client-Version': '2026.11.5'})
    require(status == 200, 'Vaultwarden gave the test account no session')
    bearer = {'Authorization': 'Bearer ' + json.loads(body)['access_token']}
    # Vaultwarden only ever sees ciphertext. This has the right shape and no key.
    sealed = '2.' + '|'.join(base64.b64encode(secrets.token_bytes(size)).decode() for size in (16, 16, 32))
    status, folder = browser.json(origin + '/api/folders', 'POST', {'name': sealed}, bearer)
    require(status == 200 and isinstance(folder, dict), 'Vaultwarden did not store the test folder')
    try:
        status, found = browser.json(origin + '/api/folders/' + folder['id'], headers=bearer)
        require(status == 200 and found['name'] == sealed, 'Vaultwarden did not return the test folder')
    finally:
        status, _ = browser.json(origin + '/api/folders/' + folder['id'], 'DELETE', headers=bearer)
        require(status == 200, 'Vaultwarden did not delete the test folder')
    _, _, page = browser.request(origin + '/')
    expected = Path(service['artifacts'][0]) / 'share/vaultwarden/vault/index.html'
    require(page == expected.read_bytes(), 'the web page served is not the one from this build')


def windmill_job(label, wait=60):
    def probe(call):
        request = {'content': f"printf '%s\\n' '{{\"check\":\"{label}\"}}' > result.json\n", 'language': 'bash', 'args': {},
                   'path': 'f/synthetic/promotion-check'}
        status, body = call('POST', '/w/terrace/jobs/run/preview', request)
        require(status in (200, 201), 'Windmill did not accept the test job')
        job = str(uuid.UUID(body.decode().strip().strip('"')))
        deadline = time.monotonic() + wait
        while True:
            status, body = call('GET', '/w/terrace/jobs_u/completed/get/' + job)
            if status == 200:
                break
            require(status == 404 and time.monotonic() < deadline, 'the Windmill worker did not finish the test job')
            time.sleep(0.5)
        result = json.loads(body)
        require(result.get('success') is True and result.get('result') == {'check': label}, 'the Windmill test job failed')
    return probe


def windmill(browser, service, identity, account, label):
    origin = f'https://{service["hostname"]}'
    location = browser.identity_sign_in(origin + '/api/oauth/login/keycloak', identity, account,
                                        origin + '/user/login_callback/keycloak')
    answer = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
    status, _ = browser.json(origin + '/api/oauth/login_callback/keycloak', 'POST',
                             {'code': answer['code'][0], 'state': answer['state'][0]})
    require(status == 200, 'Windmill did not accept the sign-in')
    status, person = browser.json(origin + '/api/users/whoami')
    require(status == 200 and isinstance(person, dict) and person.get('email') == account['email'],
            'Windmill did not sign the test account in')
    status, _ = browser.json(origin + '/api/auth/logout', 'POST')
    require(status == 200, 'Windmill did not end the test session')
    # A real worker job, written and read back through the private administrator.
    try:
        recovery.inspect(service['inputs'], service['port'], windmill_job(label))
    except CheckFailed:
        raise
    except Exception:
        raise CheckFailed('Windmill refused its private administrator') from None


SIGN_IN = {'documenso': documenso, 'vaultwarden': vaultwarden, 'windmill': windmill}


def functional(name, config, service):
    account = canary(config['canaryFile'])
    browser = Browser({service['hostname'], config['identityHostname']}, config['addresses'], config['authority'])
    label = 'promotion-check-' + secrets.token_hex(6)
    try:
        SIGN_IN[name](browser, service, config['identityHostname'], account, label)
    except (KeyError, ValueError, TypeError, AttributeError, IndexError):
        raise CheckFailed('the service gave an answer this check does not understand') from None


def certificate_days(host, config):
    """Days until the certificate that the gateway serves for `host` expires."""
    context = ssl.create_default_context(cafile=config['authority'])
    try:
        with socket.create_connection((config['addresses'].get(host, host), 443), 10) as raw, \
                context.wrap_socket(raw, server_hostname=host) as secure:
            return int((ssl.cert_time_to_seconds(secure.getpeercert()['notAfter']) - time.time()) // 86400)
    except (OSError, ssl.SSLError):
        raise CheckFailed(f'no valid certificate is served for {host}') from None
