# Vaultwarden and PostgreSQL from the previous lock to the pinned release through the
# module's explicit migration, then back by restoring the pre-upgrade dump and state.
# The server is vaultwarden-test.nix's. Production sign-in is SSO only, so login here
# is the server's own API-key grant, which needs no identity provider.
{pkgs}: let
  # The last lock with an older server release than the pinned one (47 migrations). previous-nixpkgs.nix has moved past it.
  previous = import (builtins.fetchTree {
    type = "github";
    owner = "NixOS";
    repo = "nixpkgs";
    rev = "31ecbaca1bdefa45dffc409f0250bd8039ea0010";
    narHash = "sha256-dhoW6VgFWlaodSY5jrBn+CF2FLmaUvDVgM7+C7T2+NM=";
  }) {system = "x86_64-linux";};
  host = (import ./vaultwarden-test.nix {inherit pkgs;}).nodes.server;
  pinned = import ./vaultwarden/release.nix {inherit pkgs;};
  # The web vault plays no part in a schema upgrade; the packaged one avoids a source build.
  webvault = pkgs.vaultwarden.webvault;
in {
  name = "terrace-vaultwarden-upgrade";
  nodes.server = {lib, ...}: {
    imports = [host];
    system.switch.enable = true;
    terrace.vaultwarden.release = lib.mkDefault {
      pin.version = previous.vaultwarden.version;
      server = previous.vaultwarden-postgresql;
      inherit webvault;
      migrations = 47;
    };
    services.postgresql.package = lib.mkForce previous.postgresql_18;
    specialisation.upgraded.configuration = {
      terrace.vaultwarden.release =
        pinned
        // {
          inherit webvault;
          migrations = 48;
        };
      services.postgresql.package = lib.mkOverride 40 pkgs.postgresql_18;
    };
  };
  testScript = ''
    import json, shlex, urllib.parse

    CURL = "curl --silent --show-error --fail --max-time 30 --cacert /var/lib/vaultwarden-test/cert.pem --resolve vault.terrace.invalid:443:127.0.0.1 "
    URL = "https://vault.terrace.invalid"
    KEY = "syntheticupgradeproofapikey000"

    def sql(query):
        return server.succeed("runuser -u postgres -- psql -XAtw -v ON_ERROR_STOP=1 -d terrace_vaultwarden -c " + shlex.quote(query)).strip()

    def ledger():
        return sql("SELECT version FROM __diesel_schema_migrations ORDER BY version").split()

    def serve(package):
        server.succeed("systemctl start nginx.service vaultwarden.service && systemctl start terrace-vaultwarden-bootstrap.service", timeout=180)
        exe = server.succeed("readlink /proc/$(systemctl show vaultwarden.service -p MainPID --value)/exe").strip()
        # platform/security-fixes may rewrite the deployed path: same name and version, another hash.
        assert exe.split("/")[3][32:] == package.split("/")[3][32:], (exe, package)

    def token():
        form = {"grant_type": "client_credentials", "scope": "api", "client_id": "user." + account, "client_secret": KEY,
                "deviceIdentifier": "11111111-2222-3333-4444-555555555555", "deviceName": "upgrade-proof", "deviceType": "14"}
        return json.loads(server.succeed(CURL + "-d " + shlex.quote(urllib.parse.urlencode(form)) + f" {URL}/identity/connect/token"))["access_token"]

    def api(path, body=None):
        data = "" if body is None else "-H 'Content-Type: application/json' -d " + shlex.quote(json.dumps(body))
        return json.loads(server.succeed(CURL + f"-H 'Authorization: Bearer {token()}' {data} {URL}/api/{path}"))

    def note(name):
        # Opaque to the server; only its own schema and storage are under test.
        api("ciphers", {"type": 2, "name": name, "secureNote": {"type": 0}, "encryptedFor": account})

    def notes():
        return sorted(cipher["name"] for cipher in api("sync")["ciphers"])

    BEFORE = "2.YmVmb3JlYmVmb3JlYmVmbw==|YmVmb3JlYmVmb3JlYmVmbw==|YmVmb3JlYmVmb3JlYmVmb3JlYmVmb3JlYmVmb3JlYmU="
    AFTER = "2.YWZ0ZXJhZnRlcmFmdGVyYQ==|YWZ0ZXJhZnRlcmFmdGVyYQ==|YWZ0ZXJhZnRlcmFmdGVyYWZ0ZXJhZnRlcmFmdGVyYWY="

    start_all()
    server.wait_for_unit("postgresql.service")
    server.succeed("install -d -m 0700 /var/lib/vaultwarden-test && cp /etc/vaultwarden-test-certificate/* /var/lib/vaultwarden-test/ && bun --no-env-file /etc/vaultwarden-test-fixture.ts")

    with subtest("previous release: approved account signs in and stores an item"):
        server.succeed("systemctl start terrace-vaultwarden-migrate.service", timeout=180)
        serve("${previous.vaultwarden-postgresql}")
        account = sql("SELECT uuid FROM users WHERE email='approved@terrace.invalid'")
        sql(f"UPDATE users SET api_key='{KEY}' WHERE uuid='{account}'")
        note(BEFORE)
        assert notes() == [BEFORE]
        old_ledger = ledger()
        assert len(old_ledger) == 47

    with subtest("dump and state copy, then explicit upgrade"):
        server.succeed("systemctl stop nginx.service vaultwarden.service")
        server.succeed("runuser -u postgres -- pg_dump -Fc -f /var/tmp/vaultwarden-before.dump terrace_vaultwarden")
        server.succeed("umask 077; tar -C /var/lib -cf /root/vaultwarden-before.tar vaultwarden terrace-vaultwarden")
        server.succeed("/run/booted-system/specialisation/upgraded/bin/switch-to-configuration test >&2")
        server.wait_for_unit("postgresql.service")
        # The start guard refuses an unmigrated release.
        server.fail("systemctl start vaultwarden.service", timeout=180)
        assert ledger() == old_ledger
        server.succeed("systemctl reset-failed && systemctl start terrace-vaultwarden-migrate.service", timeout=180)
        assert len(ledger()) == 48 and set(old_ledger) < set(ledger())
        serve("${pinned.server}")
        assert notes() == [BEFORE]
        note(AFTER)
        assert notes() == sorted([BEFORE, AFTER])

    with subtest("the previous release refuses the newer database before its server starts"):
        server.succeed("systemctl stop nginx.service vaultwarden.service")
        newer = ledger()
        server.succeed("/run/booted-system/bin/switch-to-configuration test >&2")
        server.wait_for_unit("postgresql.service")
        server.succeed("systemctl reset-failed")
        server.fail("systemctl start terrace-vaultwarden-migrate.service", timeout=180)
        started = server.succeed("systemctl show terrace-vaultwarden-migration-server.service -p ExecMainStartTimestampMonotonic --value").strip()
        assert started == "0", f"the older server ran (started at {started})"
        server.succeed("journalctl --namespace='*' -t terrace-vaultwarden-migrate --no-pager | grep -q 'A newer release changed this database'")
        assert ledger() == newer

    with subtest("roll back by restoring the pre-upgrade dump and state"):
        server.succeed("runuser -u postgres -- dropdb terrace_vaultwarden && runuser -u postgres -- createdb -O terrace_vaultwarden terrace_vaultwarden")
        server.succeed("runuser -u postgres -- pg_restore --exit-on-error -d terrace_vaultwarden /var/tmp/vaultwarden-before.dump")
        server.succeed("rm -rf /var/lib/vaultwarden /var/lib/terrace-vaultwarden && tar -C /var/lib -xf /root/vaultwarden-before.tar")
        server.succeed("/run/booted-system/bin/switch-to-configuration test >&2")
        server.wait_for_unit("postgresql.service")
        # Database-level grants are not in the dump; the module's unit reapplies them.
        server.succeed("systemctl reset-failed && systemctl restart terrace-vaultwarden-database.service")
        assert ledger() == old_ledger
        serve("${previous.vaultwarden-postgresql}")
        assert notes() == [BEFORE]
        assert sql("SELECT uuid FROM users WHERE email='approved@terrace.invalid'") == account
  '';
}
