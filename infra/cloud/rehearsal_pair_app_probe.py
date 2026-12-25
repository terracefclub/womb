"""Native app protocol witness executed only on an installed synthetic app host."""

import base64
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path
import re
import signal
import ssl
import stat
import subprocess
import sys
import urllib.error
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit
import urllib.request
from html.parser import HTMLParser


WEB = "https://web.terrace.invalid"
CMS = "https://cms.terrace.invalid"
IDENTITY = "https://identity.terrace.invalid"
REALM = IDENTITY + "/realms/terrace"
BACKEND = "http://127.0.0.1:8088"
ADMIN = "/run/wrappers/bin/terrace-identity-admin"
HANDOFF = Path("/run/terrace-identity-admin/handoff")
USERS = Path("/run/secrets/rehearsal/users-json")
CA = "/etc/terrace/pair-app-ca.pem"
PRIVATE_PORTS = (8088, 13048, 14294)
EDITOR = "local-editorial-editor"
MEMBER = "local-member"
GUEST = "local-unapproved"
FIXTURE_ROLES = {EDITOR: ["editorial-editor"], MEMBER: ["current-member"], GUEST: []}
SLUG = "pair-synthetic-recovery"
MEDIA = "pair-synthetic-recovery.png"
SEED_TITLE = "Synthetic pair recovery"
EDITED_TITLE = "Synthetic pair recovery edited"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGPgUbL4DwACCgFmeGgpMwAAAABJRU5ErkJggg==")
CONTENT_TYPE = "application/x-www-form-urlencoded"
MAX_RESPONSE = 2 * 1024 * 1024
RECOVERY_FILE = re.compile(r"master-(terrace-recovery-[0-9]{14}-[0-9a-f]{8})\.password")


def require(condition):
    if not condition:
        raise ValueError("app witness rejected")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def protected_file(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o077
                and info.st_nlink == 1 and 0 < info.st_size <= limit)
        content = stream.read(limit + 1)
        require(len(content) == info.st_size)
        return content


def credentials():
    # /run/secrets is the root-owned sops-nix generation link.
    values = json.loads(protected_file(USERS.resolve(strict=True), 65536))
    require(type(values) is list and len(values) == len(FIXTURE_ROLES))
    by_name = {entry["username"]: entry for entry in values}
    require(set(by_name) == set(FIXTURE_ROLES))
    for username, entry in by_name.items():
        require(set(entry) == {"username", "roles", "email", "password"} and entry["roles"] == FIXTURE_ROLES[username]
                and entry["email"] == f"{username}@terrace.invalid" and re.fullmatch(r"[0-9a-f]{64}", entry["password"]))
    require(len({entry["password"] for entry in values}) == len(values))
    return by_name


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class Client:
    """Keep HTML login and callback handling on the reviewed .invalid origins."""

    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect(), urllib.request.HTTPCookieProcessor(self.jar),
            urllib.request.HTTPSHandler(context=ssl.create_default_context(cafile=CA)),
        )

    def request(self, url, method="GET", body=None, headers=None):
        parsed = urlsplit(url)
        require(f"{parsed.scheme}://{parsed.netloc}" in (WEB, CMS, IDENTITY, BACKEND))
        request = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        try:
            response = self.opener.open(request, timeout=8)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            payload = response.read(MAX_RESPONSE + 1)
            require(len(payload) <= MAX_RESPONSE)
            return response.status, response.headers, payload

    def api(self, url, method="GET", body=None, headers=None):
        headers = dict(headers or {})
        if body is not None:
            headers["Content-Type"] = "application/json"
        status, result_headers, payload = self.request(
            url, method, json.dumps(body).encode() if body is not None else None, headers,
        )
        return status, result_headers, json.loads(payload) if payload else None


class LoginForm(HTMLParser):
    def __init__(self):
        super().__init__()
        self.action = None
        self.fields = {}
        self.inside = False

    def handle_starttag(self, tag, pairs):
        attrs = dict(pairs)
        if tag == "form" and attrs.get("id") == "kc-form-login":
            require(self.action is None)
            self.action = attrs.get("action")
            self.inside = True
        if self.inside and tag == "input" and attrs.get("type") == "hidden" and attrs.get("name"):
            self.fields[attrs["name"]] = attrs.get("value", "")

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False


def no_store(headers):
    cache = headers.get("Cache-Control", "").lower()
    require("private" in cache and "no-store" in cache and "public" not in cache)


def login(user, origin):
    """Use the gateway's actual authorization-code and PKCE flow."""
    client = Client()
    editorial = origin == CMS
    callback = origin + ("/api/editorial/callback" if editorial else "/auth/callback")
    status, headers, _ = client.request(
        origin + ("/api/editorial/login" if editorial else "/auth/login"), "POST" if editorial else "GET",
        headers={"Origin": origin},
    )
    require(status == 303)
    no_store(headers)
    authorization = headers["Location"]
    parsed = urlsplit(authorization)
    query = parse_qs(parsed.query)
    require(f"{parsed.scheme}://{parsed.netloc}" == IDENTITY
            and parsed.path == "/realms/terrace/protocol/openid-connect/auth"
            and query["redirect_uri"] == [callback] and query["code_challenge_method"] == ["S256"]
            and query.get("state") and query.get("nonce"))
    for _ in range(8):
        status, headers, body = client.request(authorization)
        if status not in (301, 302, 303):
            break
        authorization = urljoin(authorization, headers["Location"])
        require(urlsplit(authorization).netloc == "identity.terrace.invalid" and authorization.startswith(IDENTITY + "/"))
    require(status == 200)
    form = LoginForm()
    form.feed(body.decode())
    require(form.action and form.action.startswith(REALM + "/login-actions/"))
    fields = {**form.fields, "username": user["username"], "password": user["password"], "credentialId": ""}
    status, headers, _ = client.request(form.action, "POST", urlencode(fields).encode(), {"Content-Type": CONTENT_TYPE})
    require(status in (302, 303) and headers["Location"].startswith(callback + "?"))
    status, headers, _ = client.request(headers["Location"])
    no_store(headers)
    return client, status


def temporary_admin():
    require(not list(HANDOFF.glob("master-*.password")))
    subprocess.run([ADMIN, "break-glass", "begin"], timeout=110,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    files = list(HANDOFF.glob("master-*.password"))
    require(len(files) == 1)
    match = RECOVERY_FILE.fullmatch(files[0].name)
    require(match is not None)
    return files[0], match[1], protected_file(files[0], 256).decode("ascii").strip()


def password_grant(client, username, password):
    fields = {"client_id": "admin-cli", "grant_type": "password", "username": username, "password": password}
    return client.request(BACKEND + "/realms/master/protocol/openid-connect/token", "POST",
                          urlencode(fields).encode(), {"Content-Type": CONTENT_TYPE})


def seed_users(users):
    """Follow the VM's synthetic provisioning with the native temporary administrator."""
    file, username, password = temporary_admin()
    client = Client()
    status, _, body = password_grant(client, username, password)
    require(status == 200)
    auth = {"Authorization": "Bearer " + json.loads(body)["access_token"]}
    base = BACKEND + "/admin/realms/"
    try:
        for user in users.values():
            search = "users?" + urlencode({"username": user["username"], "exact": "true"})
            status, _, found = client.api(base + "terrace/" + search, headers=auth)
            require(status == 200 and found == [])
            status, _, _ = client.request(base + "terrace/users", "POST", json.dumps({
                "username": user["username"], "enabled": True, "emailVerified": True,
                "email": user["email"], "firstName": "Synthetic", "lastName": "Recovery",
                "credentials": [{"type": "password", "value": user["password"], "temporary": False}],
            }).encode(), {**auth, "Content-Type": "application/json"})
            require(status == 201)
            status, _, found = client.api(base + "terrace/" + search, headers=auth)
            require(status == 200 and len(found) == 1 and found[0]["emailVerified"] is True)
            user_id = found[0]["id"]
            require(re.fullmatch(r"[0-9a-f-]{36}", user_id))
            for role in user["roles"]:
                status, _, definition = client.api(base + "terrace/roles/" + quote(role, safe=""), headers=auth)
                require(status == 200 and definition["name"] == role)
                status, _, _ = client.request(base + f"terrace/users/{user_id}/role-mappings/realm", "POST",
                                              json.dumps([definition]).encode(), {**auth, "Content-Type": "application/json"})
                require(status == 204)
    finally:
        status, _, found = client.api(base + "master/users?" + urlencode({"username": username, "exact": "true"}), headers=auth)
        require(status == 200 and len(found) == 1 and found[0]["username"] == username
                and re.fullmatch(r"[0-9a-f-]{36}", found[0]["id"]))
        status, _, _ = client.request(base + "master/users/" + found[0]["id"], "DELETE", headers=auth)
        require(status == 204 and password_grant(client, username, password)[0] in (400, 401))
        file.unlink()


def event_document(title, slug=SLUG):
    return {"slug": slug, "title": title, "summary": "Disposable recovery fixture", "category": "music",
            "startsAt": "2030-01-18T23:00:00.000Z", "locationName": "Synthetic", "_status": "draft"}


def upload(editor):
    boundary = "terrace-pair-native-application-probe"
    metadata = json.dumps({"alt": "Synthetic private recovery image", "public": False}).encode()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"_payload\"\r\n\r\n".encode() + metadata
            + f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{MEDIA}\"\r\n"
              "Content-Type: image/png\r\n\r\n".encode() + PNG + f"\r\n--{boundary}--\r\n".encode())
    status, headers, data = editor.request(CMS + "/api/media", "POST", body, {
        "Origin": CMS, "Content-Type": f"multipart/form-data; boundary={boundary}",
    })
    no_store(headers)
    require(status == 201 and json.loads(data)["doc"]["filename"] == MEDIA)


def seed_content(editor):
    status, _, result = editor.api(CMS + "/api/events", "POST", event_document(SEED_TITLE), {"Origin": CMS})
    require(status == 201 and type(result["doc"]["id"]) is int)
    event = result["doc"]["id"]
    status, _, result = editor.api(CMS + f"/api/events/{event}", "PATCH",
                                    {"title": EDITED_TITLE, "_status": "published"}, {"Origin": CMS})
    require(status == 200 and result["doc"]["title"] == EDITED_TITLE and result["doc"]["_status"] == "published")
    upload(editor)


def read_content(editor, anonymous):
    query = urlencode({"where[slug][equals]": SLUG, "limit": "2", "depth": "0"})
    status, headers, body = editor.api(CMS + "/api/events?" + query)
    no_store(headers)
    require(status == 200 and body["totalDocs"] == 1 and len(body["docs"]) == 1)
    event = body["docs"][0]
    require(event["slug"] == SLUG and event["title"] == EDITED_TITLE and event["_status"] == "published")
    status, headers, body = anonymous.request(WEB + "/events/" + SLUG + "/")
    no_store(headers)
    require(status == 200 and EDITED_TITLE.encode() in body)
    status, headers, body = editor.request(CMS + "/api/media/file/" + MEDIA)
    no_store(headers)
    require(status == 200 and headers.get("Content-Type", "").startswith("image/") and body == PNG)
    status, headers, denied = anonymous.request(CMS + "/api/media/file/" + MEDIA)
    no_store(headers)
    require(status != 200 and denied != body and not headers.get("Content-Type", "").startswith("image/"))
    return digest({key: event[key] for key in ("id", "slug", "title", "summary", "_status")}), hashlib.sha256(body).hexdigest()


def psql(query):
    result = subprocess.run(["runuser", "-u", "postgres", "--", "psql", "-XAt", "-w", "-v", "ON_ERROR_STOP=1",
                             "-d", "keycloak", "-c", query], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=8, check=True)
    payload = result.stdout.decode("ascii").strip()
    require(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", payload) is not None)
    return payload


def signing_identity(anonymous):
    status, _, discovery = anonymous.api(REALM + "/.well-known/openid-configuration")
    require(status == 200 and discovery["issuer"] == REALM
            and discovery["jwks_uri"] == REALM + "/protocol/openid-connect/certs")
    status, _, jwks = anonymous.api(discovery["jwks_uri"])
    require(status == 200 and type(jwks["keys"]) is list and jwks["keys"])
    keys = sorted(({key: item[key] for key in ("kid", "kty", "alg", "use", "n", "e", "x", "y", "crv") if key in item}
                   for item in jwks["keys"]), key=lambda item: item["kid"])
    require(len({key["kid"] for key in keys}) == len(keys) and any(key.get("use") == "sig" for key in keys))
    realm_id = psql("select id from realm where name='terrace'")
    return digest({"issuer": REALM, "keys": keys, "realm": realm_id})


def private_listeners():
    result = subprocess.run(["ss", "-Htln"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            timeout=8, check=True)
    listeners = {port: [] for port in PRIVATE_PORTS}
    for line in result.stdout.decode("ascii").splitlines():
        fields = line.split()
        require(len(fields) >= 5)
        address, _, port = fields[3].rpartition(":")
        if port.isdecimal() and int(port) in listeners:
            listeners[int(port)].append(address.strip("[]"))
    return all(addresses and all(address in ("127.0.0.1", "::1", "::ffff:127.0.0.1") for address in addresses)
               for addresses in listeners.values())


def run(mode):
    manifest = json.loads(Path("/etc/terrace/system.json").read_bytes())
    require(os.geteuid() == 0 and manifest["role"] == "app" and manifest["instance"] == "rehearsal"
            and manifest["hostName"] == "app" and mode in ("seed", "observe"))
    users = credentials()
    if mode == "seed":
        seed_users(users)
    anonymous = Client()
    editor, status = login(users[EDITOR], CMS)
    require(status == 303)
    status, headers, body = editor.api(CMS + "/api/users/me")
    no_store(headers)
    require(status == 200 and body["user"]["role"] == "editor" and not body.get("token"))
    if mode == "seed":
        seed_content(editor)
    content, media = read_content(editor, anonymous)
    member, status = login(users[MEMBER], WEB)
    require(status == 303)
    status, headers, body = member.request(WEB + "/members/")
    no_store(headers)
    require(status == 200 and b"Pull up a chair" in body and any(cookie.name.removeprefix("__Host-") == "terrace_member" and cookie.secure and "HttpOnly" in cookie._rest
                                  for cookie in member.jar))
    guest, status = login(users[GUEST], WEB)
    require(status == 403 and guest.request(WEB + "/members/")[0] == 303 and anonymous.request(WEB + "/members/")[0] == 303)
    denied, _ = login(users[MEMBER], CMS)
    status, headers, body = denied.api(CMS + "/api/users/me")
    no_store(headers)
    require(status == 200 and body.get("user") is None)
    status, headers, _ = editor.request(CMS + "/api/events", "POST",
                                        json.dumps(event_document("Denied synthetic edit", SLUG + "-denied")).encode(),
                                        {"Content-Type": "application/json", "Origin": "https://wrong.terrace.invalid"})
    no_store(headers)
    require(status == 403)
    require(private_listeners())
    member_id = psql("select u.id from user_entity u join realm r on r.id=u.realm_id "
                     "where r.name='terrace' and u.username='local-member' and u.email_verified and u.enabled")
    require(re.fullmatch(r"[0-9a-f-]{36}", member_id))
    state = {"cmsEdit": content, "media": media, "oidcSigningIdentity": signing_identity(anonymous),
             "memberIdentity": digest({"issuer": REALM, "subject": member_id})}
    return state


if __name__ == "__main__":
    def interrupted(_sig, _frame):
        raise InterruptedError

    for name in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(name, interrupted)
    try:
        print(json.dumps(run(sys.argv[1]), sort_keys=True))
    except BaseException as error:
        # Only report a location within this probe. Requests and command output are private.
        frame = error.__traceback__
        location = None
        while frame is not None:
            if frame.tb_frame.f_globals is globals() and frame.tb_frame.f_code is not require.__code__:
                location = frame.tb_lineno
            frame = frame.tb_next
        if location:
            print(f"terrace-probe-line {location}")
        raise SystemExit("Synthetic app witness failed") from None
