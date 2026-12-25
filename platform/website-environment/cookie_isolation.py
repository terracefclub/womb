"""Can a hostile sandbox page plant cookies on staging's or production's Keycloak? In a real browser.

Usage: cookie_isolation.py SETTINGS, a private JSON file with `sandbox` (a web host of the sandbox domain), `sibling`
(a name below the environments' domain, where sandboxes would be without their own), `environments` ({name: hostnames})
and `account` (a synthetic staging sign-in). Prints no cookie and no credential.
"""
import json
import os
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

# Keycloak's own cookies cannot carry `__Host-`, so only the browser's domain rule protects them.
NAMES = ["AUTH_SESSION_ID", "KC_AUTH_SESSION_HASH", "KC_RESTART", "KEYCLOAK_IDENTITY", "KEYCLOAK_SESSION"]
stage = "start"


def plant(page, origin, parents):
    """All a hostile page and its server can do: script cookies and Set-Cookie for every parent domain."""
    cookies = [f"{name}=planted; Domain={parent}; Path={path}; Secure" for name in NAMES for parent in parents for path in ("/", "/realms/terrace/")]
    page.route(origin + "/plant", lambda route: route.fulfill(status=200, content_type="text/html", body="planted",
                                                             headers={"Set-Cookie": "\n".join(cookie + "; HttpOnly" for cookie in cookies)}))
    page.goto(origin + "/plant")
    page.evaluate("cookies => { for (const cookie of cookies) document.cookie = cookie }", cookies)


def planted(context, hosts):
    return sum(cookie["value"] == "planted" for host in hosts for cookie in context.cookies(f"https://{host}/realms/terrace/"))


def main(settings):
    global stage
    environments, account = settings["environments"], settings["account"]
    hosts = [host for names in environments.values() for host in names.values()]
    domain = settings["sibling"].split(".", 1)[1]
    parents = [domain, *(f"{name}.{domain}" for name in environments), *hosts]
    with sync_playwright() as playwright:
        # Certificates are checked elsewhere (test-trust.nix); cookies behave the same here.
        browser = playwright.chromium.launch(executable_path=os.environ["TERRACE_BROWSER_BINARY"], headless=True, args=["--no-sandbox"])
        try:
            def context():
                made = browser.new_context(ignore_https_errors=True)
                made.set_default_timeout(60000)
                return made

            stage = "control"
            control = context()
            plant(control.new_page(), "https://" + settings["sibling"], parents)
            reached = planted(control, [names["identity"] for names in environments.values()])
            assert reached >= len(NAMES) * len(environments), "a name below the shared domain must be able to plant, or this proves nothing"
            control.close()

            stage = "sandbox plants before sign-in"
            victim = context()
            page = victim.new_page()
            assert page.goto(f"https://{settings['sandbox']}/").ok
            plant(page, "https://" + settings["sandbox"], parents)
            assert planted(victim, hosts) == 0, "the sandbox planted a cookie"
            stage = "sign-in afterwards"
            web = "https://" + environments["staging"]["web"]
            page.goto(web + "/auth/login")
            page.locator("#username").fill(account["username"])
            page.locator("#password").fill(account["password"])
            page.locator("#kc-login").click()
            page.wait_for_url(web + "/members/**")
            stage = "sandbox plants during a session"
            identity = f"https://{environments['staging']['identity']}/realms/terrace/"
            before = sorted((cookie["name"], cookie["value"]) for cookie in victim.cookies(identity))
            assert any(name == "KEYCLOAK_IDENTITY" for name, _ in before)
            plant(page, "https://" + settings["sandbox"], parents)
            seen = " ".join(cookie["name"] for cookie in victim.cookies("https://" + settings["sandbox"])) + page.evaluate("() => document.cookie")
            assert not any(name in seen for name in NAMES), "the sandbox sees a Keycloak cookie"
            assert planted(victim, hosts) == 0 and before == sorted((cookie["name"], cookie["value"]) for cookie in victim.cookies(identity))
        finally:
            browser.close()
    print(f"Sandbox cookie isolation passed: a sibling name would have planted {reached} Keycloak cookies, the sandbox domain planted none.")


try:
    main(json.loads(Path(sys.argv[1]).read_text()))
except BaseException as error:
    # Browser errors can contain callback URLs, so only our own assertions are shown.
    print(f"Sandbox cookie isolation failed at {stage}: {error if isinstance(error, AssertionError) else type(error).__name__}.", file=sys.stderr)
    sys.exit(1)
