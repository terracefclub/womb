#!/usr/bin/env python3
"""Replace what was exposed with the hosted Windmill workspace key, and check the result. docs/owner-runbook.md 1B

    tools/windmill-rotation.py status
    tools/windmill-rotation.py snapshot FILE
    tools/windmill-rotation.py retire-git-sync
    tools/windmill-rotation.py set-google-key KEY.json
    tools/windmill-rotation.py set-smtp-password
    tools/windmill-rotation.py set-documenso-secret
    tools/windmill-rotation.py verify FILE

Asks for a Windmill admin token (or reads WINDMILL_TOKEN). No command prints a secret, and only the four commands
`retire-git-sync` and `set-*` change anything. `status`, `snapshot` and `verify` send no mail and run no script or flow.
"""
import base64
import getpass
import hashlib
import json
import os
from pathlib import Path
import secrets
import smtplib
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

WINDMILL = "https://app.windmill.dev"
WORKSPACE = "terrace-f-club"
GITLAB = "https://gitlab.com"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"
CERTS = "https://www.googleapis.com/service_accounts/v1/metadata/x509"
SMTP = ("smtp-relay.gmail.com", 587)

# SHA-256 of the workspace key that commit dd2c7e0 made public. The key itself is not repeated here.
PUBLIC_KEY_SHA256 = "7f18b9a0b31866545eac317dfe220ea9e889fac32373a009a9e28b292216e9e5"
REMOVED_ON = "2026-12-26"  # public from 2026-02-09 until this commit; only a token made after it counts as new

GOOGLE_VAR = "f/Membership/gdrive_creds"
GITLAB_VAR = "f/Membership/gitlab"
SMTP_VAR = "u/tristanschrader/smtp"
DOCUMENSO_VAR = "f/Membership/documenso_api_key_auth"
SHEET_VAR = "f/Membership/membership_spreadsheet_id"
TRIGGER = "f/Membership/documenso"
CREDENTIALS = (GOOGLE_VAR, GITLAB_VAR, SMTP_VAR, DOCUMENSO_VAR)


class Failed(Exception):
    """A message that is safe to print: it never holds a value or a response body."""


def request(method, url, headers=None, body=None, form=None):
    """Return (status, parsed JSON or text). Redirects are refused so a token never follows one."""

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args):
            return None

    headers = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
    headers.setdefault("User-Agent", "terrace-windmill-rotation")
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, data=data, headers=headers, method=method), timeout=30) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, None
    except (urllib.error.URLError, OSError):
        raise Failed(f"could not reach {urllib.parse.urlsplit(url).hostname}") from None
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw.decode(errors="replace")


class Windmill:
    def __init__(self, token):
        self.headers = {"Authorization": f"Bearer {token}"}

    def call(self, method, path, body=None, missing=False):
        status, result = request(method, f"{WINDMILL}/api/w/{WORKSPACE}/{path}", self.headers, body)
        if status == 404 and missing:
            return None
        if status >= 300:
            raise Failed(f"Windmill {method} {path.split('?')[0]}: HTTP {status}")
        return result

    def value(self, path):
        value = self.call("GET", f"variables/get_value/{path}")
        if not isinstance(value, str) or not value:
            raise Failed(f"{path}: Windmill returned no value")
        return value

    def write_secret(self, path, value):
        variable = self.call("GET", f"variables/get/{path}?decrypt_secret=false")
        if not variable.get("is_secret"):
            raise Failed(f"{path} is not marked secret; mark it secret in Windmill first, or Git sync could publish it")
        try:
            self.call("POST", f"variables/update/{path}", {"value": value})
        except Failed as error:
            raise Failed(f"{error}. {path} may or may not have changed: run this command again") from None

    def repositories(self):
        """Each Git sync destination with the types it publishes; an empty list of its own means the shared one."""
        sync = self.call("GET", "workspaces/get_settings").get("git_sync") or {}
        return [(r["git_repo_resource_path"],
                 (r.get("settings") or {}).get("include_type") or sync.get("include_type") or [])
                for r in sync.get("repositories") or []]

    def key_is_public(self):
        key = self.call("GET", "workspaces/encryption_key")["key"]
        return hashlib.sha256(key.encode()).hexdigest() == PUBLIC_KEY_SHA256


def fingerprint(value, salt):
    return hashlib.pbkdf2_hmac("sha256", value.encode(), salt, 600_000).hex()


def gitlab_token(value):
    """The token in the stored address. Anything but a gitlab.com access token is left for a person."""
    try:
        address = urllib.parse.urlsplit(value)
        host, token = address.hostname, address.password
    except ValueError:
        host = token = None
    if host != "gitlab.com" or not (token or "").startswith("glpat-"):
        raise Failed(f"{GITLAB_VAR} is not a gitlab.com access token (host: {host}); revoke it by hand where it came from")
    return token


def gitlab_self(token, method="GET"):
    status, result = request(method, f"{GITLAB}/api/v4/personal_access_tokens/self", {"PRIVATE-TOKEN": token})
    if status not in (200, 204, 401):
        raise Failed(f"GitLab {method} personal_access_tokens/self: HTTP {status}")
    return status, result


def google_key(value):
    """Plain JSON, or the base64 form that Google's API (and so the old Pulumi program) hands out."""
    try:
        text = value if value.lstrip().startswith("{") else base64.b64decode(value.strip(), validate=True).decode()
        key = json.loads(text)
        if key["type"] != "service_account" or not all(key[name] for name in ("client_email", "private_key", "private_key_id")):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise Failed("not a Google service account key in JSON form") from None
    return key


def encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def google_access(key):
    """Exchange a service account key for a read-only token. openssl signs; the key is on disk only meanwhile."""
    now = int(time.time())
    claims = {"iss": key["client_email"], "scope": "https://www.googleapis.com/auth/spreadsheets.readonly",
              "aud": GOOGLE_TOKEN, "iat": now, "exp": now + 300}
    message = f'{encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())}.{encode(json.dumps(claims).encode())}'
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "key.pem"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
            handle.write(key["private_key"])
        signed = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(path)], input=message.encode(),
                                capture_output=True)
    if signed.returncode:
        raise Failed("openssl could not sign with the Google key")
    status, result = request("POST", GOOGLE_TOKEN, form={
        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": f"{message}.{encode(signed.stdout)}"})
    if status != 200:
        raise Failed(f"Google refused the key: HTTP {status}")
    return result["access_token"]


def smtp_login(user, password):
    try:
        with smtplib.SMTP(*SMTP, timeout=30) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(user, password)
    except (smtplib.SMTPException, OSError) as error:
        raise Failed(f"mail login failed ({type(error).__name__})") from None


def smtp_auth(value):
    try:
        auth = json.loads(value)
        return auth, auth["user"], auth["password"]
    except (ValueError, KeyError, TypeError):
        raise Failed(f"{SMTP_VAR} is not JSON with user and password") from None


def status_report(windmill):
    public = windmill.key_is_public()
    print("workspace key:", "STILL THE PUBLIC ONE" if public else "replaced")
    repositories = windmill.repositories()
    for path, types in repositories:
        print("git sync:", path, "(publishes the key)" if "key" in types else "")
    if not repositories:
        print("git sync: off")
    stored = windmill.value(GOOGLE_VAR)
    key = google_key(stored)
    print(f"Google service account: {key['client_email']}, key id {key['private_key_id']}")
    if not stored.lstrip().startswith("{"):
        print(f"note: {GOOGLE_VAR} is base64, which the spreadsheet script cannot read; set-google-key stores plain JSON")
    print("secret variables (look for any this runbook does not name):")
    for variable in windmill.call("GET", "variables/list"):
        if variable.get("is_secret"):
            print("   ", variable["path"])
    print("resources:")
    for resource in windmill.call("GET", "resources/list"):
        print("   ", resource["path"], f"({resource.get('resource_type')})")


def snapshot(windmill, target):
    salt = secrets.token_bytes(16)
    record = {"salt": salt.hex(), "fingerprints": {p: fingerprint(windmill.value(p), salt) for p in CREDENTIALS},
              "google_key_id": google_key(windmill.value(GOOGLE_VAR))["private_key_id"]}
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise Failed(f"{target} already exists; it may be the record of the old values, so it is not replaced") from None
    with os.fdopen(descriptor, "w") as handle:
        json.dump(record, handle)
    print(f"wrote {target}: fingerprints only, for `verify`. Delete it afterwards.")


def retire_git_sync(windmill):
    token = gitlab_token(windmill.value(GITLAB_VAR))
    for path, _ in windmill.repositories():
        windmill.call("DELETE", "workspaces/delete_git_sync_repository", {"git_repo_resource_path": path})
        print("removed git sync to", path)
    status, _ = gitlab_self(token)
    if status == 401:
        print("GitLab already refuses the token")
        return
    status, _ = gitlab_self(token, "DELETE")
    if status != 204 or gitlab_self(token)[0] != 401:
        raise Failed("GitLab did not revoke the token; revoke it in GitLab's access token page")
    print("revoked the GitLab token; no new one is needed")


def set_google_key(windmill, source):
    text = Path(source).read_text()
    new = google_key(text)
    old = google_key(windmill.value(GOOGLE_VAR))
    if new["client_email"] != old["client_email"]:
        raise Failed("this key is for a different service account than the one in Windmill")
    if new["private_key_id"] == old["private_key_id"]:
        raise Failed("this is the key Windmill already holds")
    google_access(new)
    windmill.write_secret(GOOGLE_VAR, text)
    print(f"stored the new Google key. Delete {source}, then delete key {old['private_key_id']} in Google Cloud.")


def set_smtp_password(windmill):
    auth, user, _ = smtp_auth(windmill.value(SMTP_VAR))
    password = getpass.getpass(f"New app password for {user}: ").replace(" ", "")
    if not password:
        raise Failed("no password entered")
    smtp_login(user, password)
    windmill.write_secret(SMTP_VAR, json.dumps({**auth, "password": password}))
    print("stored the new mail password (login checked). Now delete the old app password in that Google account.")


def set_documenso_secret(windmill):
    value = secrets.token_urlsafe(48)
    windmill.write_secret(DOCUMENSO_VAR, value)
    try:
        copied = subprocess.run(["pbcopy"], input=value.encode()).returncode == 0
    except OSError:
        copied = False
    where = "It is on the clipboard" if copied else f"Copy it from Windmill's variable {DOCUMENSO_VAR}"
    print(f"stored a new webhook secret. {where}: paste it into the Documenso webhook's secret now, "
          "or signed documents are refused until you do.")


def check_webhook(windmill):
    trigger = windmill.call("GET", f"http_triggers/get/{TRIGGER}")
    if trigger.get("authentication_method") in (None, "none"):
        raise Failed("the webhook asks for no secret")
    header = windmill.call("GET", f"resources/get_value/{DOCUMENSO_VAR}")["api_key_header"]
    url = f"{WINDMILL}/api/r/{WORKSPACE}/{trigger['route_path']}"  # hosted Windmill always adds the workspace
    status, _ = request("POST", url, {header: "wrong-" + secrets.token_hex(8)}, body={})
    if status != 401:
        raise Failed(f"a wrong webhook secret got HTTP {status}, not 401")


def verify(windmill, source):
    record = json.loads(Path(source).read_text())
    salt = bytes.fromhex(record["salt"])
    failures = []

    def check(name, action):
        try:
            action()
            print("PASS", name)
        except Failed as error:
            failures.append(name)
            print("FAIL", name, "-", error)

    def require(condition, message):
        if not condition:
            raise Failed(message)

    check("the workspace key is not the public one",
          lambda: require(not windmill.key_is_public(), "still the public key"))

    def readable():
        for variable in windmill.call("GET", "variables/list"):
            if variable.get("is_secret"):
                windmill.value(variable["path"])

    check("Windmill can still read every secret", readable)
    check("git sync does not publish the key", lambda: require(
        all("key" not in types for _, types in windmill.repositories()),
        "the key is still in the synced types"))

    for path in (GOOGLE_VAR, SMTP_VAR, DOCUMENSO_VAR):  # a revoked GitLab token may stay; it is checked below
        check(f"{path} has a new value", lambda: require(
            fingerprint(windmill.value(path), salt) != record["fingerprints"][path], "unchanged since the snapshot"))

    def gitlab():
        status, result = gitlab_self(gitlab_token(windmill.value(GITLAB_VAR)))
        if status == 200:
            require(result.get("active") and result.get("created_at", "")[:10] > REMOVED_ON,
                    "Windmill still holds a live token made while the key was public")

    check("the GitLab token is revoked or new", gitlab)

    def google():
        key = google_key(windmill.value(GOOGLE_VAR))
        token = google_access(key)
        sheet = windmill.value(SHEET_VAR)
        status, _ = request("GET", f"{SHEETS}/{urllib.parse.quote(sheet, safe='')}?fields=spreadsheetId",
                            {"Authorization": f"Bearer {token}"})
        require(status == 200, f"reading the membership spreadsheet: HTTP {status}")
        status, certificates = request("GET", f"{CERTS}/{urllib.parse.quote(key['client_email'])}")
        require(status == 200, f"listing the account's keys: HTTP {status}")
        require(record["google_key_id"] not in certificates, "the old key still exists in Google Cloud")

    check("the new Google key reads the spreadsheet and the old one is deleted", google)
    check("the mail server accepts the stored password",
          lambda: smtp_login(*smtp_auth(windmill.value(SMTP_VAR))[1:]))
    check("the webhook refuses a wrong secret", lambda: check_webhook(windmill))
    print("Not checked here: that Documenso holds the new secret, and that the old mail app password is deleted.")
    return 1 if failures else 0


COMMANDS = {"status": (status_report, 0), "snapshot": (snapshot, 1), "retire-git-sync": (retire_git_sync, 0),
            "set-google-key": (set_google_key, 1), "set-smtp-password": (set_smtp_password, 0),
            "set-documenso-secret": (set_documenso_secret, 0), "verify": (verify, 1)}


def main(argv):
    if not argv or argv[0] not in COMMANDS or len(argv) - 1 != COMMANDS[argv[0]][1]:
        print(__doc__, file=sys.stderr)
        return 2
    token = os.environ.get("WINDMILL_TOKEN") or getpass.getpass("Windmill token: ")
    try:
        return COMMANDS[argv[0]][0](Windmill(token.strip()), *argv[1:]) or 0
    except Failed as error:
        print("error:", error, file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print("error: unexpected", type(error).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
