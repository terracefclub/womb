# Keycloak from the previous lock to the pinned one, then back by restoring the
# pre-upgrade database dump. The host is identity-test.nix's, with packages swapped.
{
  pkgs,
  module,
}: let
  previous = import ./previous-nixpkgs.nix;
  host = (import ./identity-test.nix {inherit pkgs module;}).nodes.identity;
in {
  name = "terrace-identity-upgrade";
  nodes.identity = {lib, ...}: {
    imports = [host];
    system.switch.enable = true;
    services.keycloak.package = previous.keycloak;
    services.postgresql.package = previous.postgresql_18;
    # Test-only temporary administrator, to create the synthetic member over loopback.
    systemd.services.keycloak.environment = {
      KC_BOOTSTRAP_ADMIN_USERNAME = "upgrade-proof-admin";
      KC_BOOTSTRAP_ADMIN_PASSWORD = "synthetic-upgrade-proof-admin";
    };
    specialisation.upgraded.configuration = {
      services.keycloak.package = lib.mkForce pkgs.keycloak;
      services.postgresql.package = lib.mkForce pkgs.postgresql_18;
    };
  };
  testScript = ''
    import base64, html, json, re, shlex, urllib.parse

    CURL = "curl --silent --show-error --max-time 30 --cacert /var/lib/identity-test/cert.pem --resolve identity:443:127.0.0.1 "
    PASSWORD = "synthetic-upgrade-proof-member"
    REDIRECT = "https://website.invalid/auth/callback"
    OIDC = "https://identity/realms/terrace/protocol/openid-connect"
    ADMIN = "http://127.0.0.1:8088"

    def ready(version):
        identity.wait_for_unit("keycloak.service", timeout=300)
        identity.wait_for_unit("nginx.service")
        identity.wait_until_succeeds("curl --fail --silent --max-time 5 http://127.0.0.1:9000/health/ready | jq -e '.status == \"UP\"' >/dev/null", timeout=180)
        arguments = identity.succeed("ps -ww -eo args | grep -e '[-]Dkc.home.dir='")
        assert f"-keycloak-{version}/" in arguments, f"running server is not {version}"

    def sql(query):
        return identity.succeed("runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -d keycloak -c " + shlex.quote(query)).strip()

    def schema():
        return sql("select id from databasechangelog order by id"), sql("select version from migration_model order by update_time desc limit 1")

    def create_member(name):
        form = "client_id=admin-cli&grant_type=password&username=upgrade-proof-admin&password=synthetic-upgrade-proof-admin"
        token = json.loads(identity.succeed(f"curl --fail --silent -d '{form}' {ADMIN}/realms/master/protocol/openid-connect/token"))["access_token"]
        user = {"username": name, "email": f"{name}@terrace.invalid", "emailVerified": True, "firstName": "Synthetic", "lastName": "Member",
                "enabled": True, "credentials": [{"type": "password", "value": PASSWORD, "temporary": False}]}
        identity.succeed(f"curl --fail --silent -H 'Authorization: Bearer {token}' -H 'Content-Type: application/json' -d {shlex.quote(json.dumps(user))} {ADMIN}/admin/realms/terrace/users")

    def login(name):
        """Authorization code flow through the public HTTPS path; returns the subject."""
        identity.succeed("rm -f /tmp/jar")
        query = urllib.parse.urlencode({"client_id": "hosting-fixture", "redirect_uri": REDIRECT, "response_type": "code", "scope": "openid"})
        page = identity.succeed(CURL + "--fail -c /tmp/jar -b /tmp/jar " + shlex.quote(f"{OIDC}/auth?{query}"))
        match = re.search(r'action="([^"]+login-actions/authenticate[^"]*)"', page)
        assert match, "no login form"
        form = shlex.quote(urllib.parse.urlencode({"username": name, "password": PASSWORD}))
        location = identity.succeed(CURL + f"-c /tmp/jar -b /tmp/jar -o /dev/null -w '%{{redirect_url}}' -d {form} " + shlex.quote(html.unescape(match.group(1))))
        assert location.startswith(REDIRECT + "?"), "login did not redirect to the client"
        code = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)["code"][0]
        form = shlex.quote(urllib.parse.urlencode({"grant_type": "authorization_code", "client_id": "hosting-fixture", "redirect_uri": REDIRECT, "code": code}))
        payload = json.loads(identity.succeed(CURL + f"--fail -d {form} {OIDC}/token"))["id_token"].split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["sub"]

    start_all()
    with subtest("previous release: create a realm member and log in"):
        ready("${previous.keycloak.version}")
        create_member("member")
        subject = login("member")
        before = schema()

    with subtest("dump, then upgrade to the pinned release"):
        identity.succeed("systemctl stop keycloak.service")
        identity.succeed("runuser -u postgres -- pg_dump -Fc -f /var/tmp/keycloak-before.dump keycloak")
        identity.succeed("/run/booted-system/specialisation/upgraded/bin/switch-to-configuration test >&2")
        ready("${pkgs.keycloak.version}")
        assert login("member") == subject
        create_member("after-upgrade")
        login("after-upgrade")
        print(f"schema before {before[1]}, after {schema()[1]}; changelog entries {len(before[0].split())} -> {len(schema()[0].split())}")

    with subtest("roll back by restoring the pre-upgrade dump"):
        identity.succeed("systemctl stop keycloak.service")
        identity.succeed("runuser -u postgres -- dropdb keycloak && runuser -u postgres -- createdb -O keycloak keycloak")
        identity.succeed("runuser -u postgres -- pg_restore --exit-on-error -d keycloak /var/tmp/keycloak-before.dump")
        identity.succeed("/run/booted-system/bin/switch-to-configuration test >&2")
        ready("${previous.keycloak.version}")
        assert schema() == before
        assert login("member") == subject
        assert sql("select count(*) from user_entity where username='after-upgrade'") == "0"
  '';
}
