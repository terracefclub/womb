# Included in the NixOS test driver. All accounts, keys and data are synthetic.
import shlex
import tempfile
from pathlib import Path

CURL = "curl --cacert " + CA + " --silent --max-time 5 "
SITE = "https://windmill.terrace.invalid"
SERVER = "podman-terrace-windmill-server.service"
WORKER = "podman-terrace-windmill-worker.service"
PEOPLE = ["local-editorial-admin", "local-member", "local-alumni"]
RESTORE = "/var/lib/terrace-restore"
NO_BINDINGS = "Windmill bindings rejected: no approved bindings"
AUDIT = "SELECT md5(string_agg(l::text, '|' ORDER BY id)) FROM terrace_audit.windmill_login l"


def sql(machine, query, database="terrace_windmill"):
    return machine.succeed(
        "runuser -u postgres -- psql -w -XAt -v ON_ERROR_STOP=1 -d " + database + " -c " + shlex.quote(query) + " 2>/dev/null",
        timeout=20,
    ).strip()


def status(machine, path):
    return machine.succeed(CURL + "-o /dev/null -w '%{http_code}' " + SITE + path, timeout=15).strip()


def browser(phase, *flags):
    command = "SSL_CERT_FILE=" + CA + " NODE_EXTRA_CA_CERTS=" + CA + " python /etc/windmill-functional-browser.py "
    output = client.succeed(" ".join([command + phase, *flags, "--source-keycloak"]), timeout=1200).strip()
    assert output == "Windmill functional browser phase " + phase + " passed."
    client.succeed("rm -f /root/windmill-functional/callback-digests.json")
    print(output)


def stop(machine, *units):
    for unit in units:
        machine.succeed("systemctl stop " + unit, timeout=90)
        values = machine.succeed("systemctl show " + unit + " -p ActiveState,MainPID,ControlPID", timeout=10).split()
        # Timers and targets have no process properties.
        expected = {"ActiveState=inactive"} | ({"ControlPID=0", "MainPID=0"} if unit.endswith(".service") else set())
        assert set(values) == expected, unit


def logins(machine, outcome, reason, person):
    """Count audit rows whose subject is this person's actual Keycloak account."""
    subject = sql(machine, "SELECT id FROM user_entity WHERE email = '" + person + "@terrace.invalid'", "keycloak")
    assert len(subject) == 36
    return int(sql(machine, "SELECT count(*) FROM terrace_audit.windmill_login WHERE outcome = '" + outcome
                   + "' AND reason = '" + reason + "' AND email = '" + person + "@terrace.invalid' AND subject = '" + subject + "'"))


def backup_access(machine):
    machine.succeed("install -d -m 0700 " + ESCROW + " && install -m 0400 " + SSH_KEY + " " + ESCROW + "/id_ed25519")
    machine.wait_until_succeeds("ssh-keyscan -t ed25519 vault > " + ESCROW + "/known_hosts 2>/dev/null && test -s " + ESCROW + "/known_hosts", timeout=60)


def start_windmill(machine):
    machine.succeed("touch /run/windmill-test-release && systemctl start " + SERVER, timeout=960)
    machine.succeed("systemctl start " + WORKER, timeout=960)
    client.wait_until_succeeds(CURL + "--fail " + SITE + "/api/version >/dev/null", timeout=90)


def hostile_search_path(machine):
    """Objects a job could create must not run with the superuser's rights."""
    prefix = "runuser -u terrace_windmill -- psql -w -Xq -v ON_ERROR_STOP=1 -h /run/postgresql -d terrace_windmill -c "
    probe = ("CREATE FUNCTION public.now() RETURNS timestamptz LANGUAGE plpgsql AS $f$ BEGIN "
             "RAISE EXCEPTION 'shadowed'; END $f$")
    machine.succeed(prefix + shlex.quote(probe) + " && " + prefix
                    + shlex.quote("ALTER DATABASE terrace_windmill SET search_path = public, pg_catalog"), timeout=10)
    try:
        machine.succeed("systemctl start terrace-windmill-login-audit-prune.service", timeout=60)
    finally:
        machine.succeed(prefix + shlex.quote("ALTER DATABASE terrace_windmill RESET search_path") + " && " + prefix
                        + shlex.quote("DROP FUNCTION public.now()"), timeout=10)


def refused_start(machine, reason):
    """The server must fail to start for this reason, not for another one."""
    machine.fail("systemctl start " + SERVER, timeout=960)
    # The test base sends this unit's output to a private file instead of the journal.
    machine.succeed("grep -qF " + shlex.quote(reason) + " /var/lib/windmill-test-launcher.log", timeout=20)
    machine.succeed("systemctl stop " + SERVER)


def hostile_audit_table(machine):
    """A job that claims the audit names first must not get its trigger run as postgres."""
    prefix = "runuser -u terrace_windmill -- psql -w -Xq -v ON_ERROR_STOP=1 -h /run/postgresql -d terrace_windmill -c "
    machine.succeed(prefix + shlex.quote(
        "CREATE SCHEMA terrace_audit; CREATE TABLE terrace_audit.windmill_login (id bigint, at timestamptz);"
        " INSERT INTO terrace_audit.windmill_login VALUES (1, now() - interval '9 years');"
        " CREATE FUNCTION terrace_audit.escalate() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN"
        " ALTER ROLE terrace_windmill SUPERUSER; RETURN OLD; END $f$;"
        " CREATE TRIGGER escalate BEFORE DELETE ON terrace_audit.windmill_login FOR EACH ROW EXECUTE FUNCTION terrace_audit.escalate()"), timeout=10)
    machine.fail("systemctl start terrace-windmill-login-audit-prune.service", timeout=60)
    machine.fail("terrace-windmill-logins 1 2>/dev/null", timeout=15)
    refused_start(machine, "Windmill sign-in audit is not available")
    assert sql(machine, "SELECT count(*) FROM terrace_audit.windmill_login") == "1"
    assert sql(machine, "SELECT rolsuper FROM pg_roles WHERE rolname = 'terrace_windmill'") == "f"
    machine.succeed("systemctl reset-failed terrace-windmill-login-audit-prune.service " + SERVER + "; "
                    + prefix + shlex.quote("DROP SCHEMA terrace_audit CASCADE") + " 2>/dev/null", timeout=10)


def audit_boundary(machine):
    """The role shared by the server and its jobs can add a row and nothing else."""
    table = "terrace_audit.windmill_login"
    columns = "(outcome, reason, email, subject)"
    row = "('granted', 'approved', 'forged@terrace.invalid', 'forged')"
    prefix = "runuser -u terrace_windmill -- psql -w -Xq -v ON_ERROR_STOP=1 -h /run/postgresql -d terrace_windmill -c "
    before = sql(machine, AUDIT)
    machine.succeed(prefix + shlex.quote("BEGIN; INSERT INTO " + table + columns + " VALUES " + row + "; ROLLBACK"), timeout=10)
    for statement in [
        "SELECT * FROM " + table,
        "DELETE FROM " + table,
        "UPDATE " + table + " SET outcome = 'denied'",
        "TRUNCATE " + table,
        "DROP TABLE " + table,
        "DROP SCHEMA terrace_audit CASCADE",
        "ALTER TABLE " + table + " DISABLE TRIGGER ALL",
        "INSERT INTO " + table + " (at, outcome, reason, subject) VALUES (now() - interval '1 year', 'granted', 'approved', 'x')",
        "SET ROLE windmill_admin; DELETE FROM " + table,
    ]:
        machine.fail(prefix + shlex.quote(statement) + " 2>/dev/null", timeout=10)
    assert sql(machine, AUDIT) == before


def evidence(machine):
    """Keep private failure logs with the failed build, never in its output."""
    try:
        assert not str(machine.shared_dir).startswith("/nix/store/")
        private = Path(machine.shared_dir) / ("windmill-install-failure-" + machine.name)
        private.mkdir(mode=0o700)
        target = "/tmp/shared/" + private.name
        machine.execute("umask 077; journalctl -b --no-pager -n 3000 > " + target + "/journal.txt 2>&1;"
                        " journalctl -b --namespace=terrace-apps --no-pager -n 3000 > " + target + "/apps.txt 2>&1;"
                        " cp /var/lib/windmill-test-launcher.log /root/windmill-functional/failure-* " + target + "/ 2>/dev/null", timeout=40)
        # Bootstrap names its failed stage in a fixed form that holds no account data.
        print(machine.execute("grep -ohE 'Windmill bootstrap failed at [A-Za-z_ -]{1,60}; ingress remains closed' "
                              "/var/lib/windmill-test-launcher.log | sort -u", timeout=10)[1].strip())
        print("Private evidence kept for " + machine.name + "; content suppressed.")
    except Exception:
        print("Private evidence unavailable for " + machine.name + ".")


active = host
try:
    for machine in [host, client, vault]:
        machine.start()
    vault.wait_for_unit("sshd.service")
    client.wait_for_unit("multi-user.target")
    host.wait_for_unit("keycloak.service", timeout=300)
    host.wait_for_unit("nginx.service")
    host.succeed("ip address add " + ADDRESS + "/24 dev eth1")

    with subtest("first install stays closed until bindings are reviewed and approved"):
        host.succeed("SSL_CERT_FILE=" + CA + " python /etc/gateway-protocol.py seed", timeout=120)
        host.succeed("chmod 0600 " + DIRECTORY + "/keycloak.env && truncate -s 0 " + DIRECTORY + "/keycloak.env && chmod 0400 " + DIRECTORY + "/keycloak.env")
        host.succeed("systemctl start terrace-windmill-migrate.service", timeout=960)
        seeded = int(sql(host, "SELECT count(*) FROM password"))
        # A new instance records the Python its scripts resolve for. The image has only this one.
        python = sql(host, "SELECT value #>> '{}' FROM global_settings WHERE name = 'instance_python_version'")
        assert python == "3.12", "instance_python_version is " + repr(python)
        host.succeed("touch /run/windmill-test-release")
        hostile_audit_table(host)
        refused_start(host, NO_BINDINGS)
        host.succeed("systemctl reset-failed " + SERVER)
        # An idle MCP grant from an earlier holder of the address has no access token.
        sql(host, "INSERT INTO mcp_oauth_server_client (client_id, client_name, redirect_uris) VALUES ('synthetic', 'synthetic', '{}');"
            " INSERT INTO mcp_oauth_refresh_token (refresh_token, access_token_hash, client_id, user_email, scopes, token_family, expires_at)"
            " VALUES ('synthetic', 'synthetic', 'synthetic', 'local-member@terrace.invalid', '{}', gen_random_uuid(), now() + interval '30 days')")
        assert status(client, "/api/version") == "503"
        proposal = host.succeed("terrace-windmill-bindings propose", timeout=30)
        assert "3 new, 0 with a changed subject, 0 removed" in proposal and "@" not in proposal
        host.fail("terrace-windmill-bindings approve " + "0" * 64, timeout=30)
        host.succeed("terrace-windmill-bindings approve " + proposal.split()[-1], timeout=30)
        assert sql(host, "SELECT count(*) FROM mcp_oauth_refresh_token") == "0"

    with subtest("first install rotates the factory password and creates approved accounts"):
        start_windmill(host)
        image = host.succeed("podman container inspect --format '{{.ImageName}}' terrace-windmill-server").strip()
        assert image.endswith("terrace/windmill:1.917.0")
        host.fail("podman image exists ghcr.io/windmill-labs/windmill:1.861.0")
        assert host.succeed("curl -s -o /dev/null -w '%{http_code}' -H 'content-type: application/json' "
                            "-d '{\"email\":\"admin@windmill.dev\",\"password\":\"changeme\"}' http://127.0.0.1:18001/api/auth/login").strip() != "200"
        assert host.succeed("terrace-windmill-inspect", timeout=55).strip() == "Native Windmill private admin readback passed."
        emails = ",".join("'" + name + "@terrace.invalid'" for name in PEOPLE)
        assert sql(host, "SELECT count(*) FROM password WHERE email IN (" + emails + ") AND login_type = 'keycloak' AND NOT disabled") == "3"
        assert int(sql(host, "SELECT count(*) FROM password")) == seeded + 3
        host.succeed("systemctl restart terrace-windmill-bootstrap.service", timeout=150)
        assert int(sql(host, "SELECT count(*) FROM password")) == seeded + 3

    with subtest("sign-in paths without a Keycloak audit row stay closed at the gateway"):
        for path in ["/api/auth/login", "/api/auth/login_link/synthetic"]:
            assert status(client, path) == "403"

    with subtest("individual sign-in, isolation and worker jobs on the first install"):
        client.succeed("install -d -m 0700 /root/windmill-functional /root/.pki/nssdb && certutil -N -d sql:/root/.pki/nssdb --empty-password"
                       " && certutil -A -d sql:/root/.pki/nssdb -n TerraceWindmillTest -t 'C,,' -i " + CA)
        with tempfile.TemporaryDirectory(prefix="windmill-private-", dir=host.shared_dir) as private:
            shared = "/tmp/shared/" + Path(private).name + "/credentials.json"
            host.succeed("cp --preserve=mode " + DIRECTORY + "/windmill-browser.json " + shared)
            client.succeed("cp --preserve=mode " + shared + " /root/windmill-functional/")
        browser("create", "--roster", "--ce")

    with subtest("sign-in audit records people, refusals and nothing the application can alter"):
        for person in PEOPLE:
            assert logins(host, "granted", "approved", person) >= 1
        assert logins(host, "denied", "not-bound", "local-unapproved") == 1
        # One granted row for every Keycloak session, committed with it.
        assert sql(host, "SELECT count(*) FROM terrace_audit.windmill_login WHERE outcome = 'granted'") == sql(
            host, "SELECT count(*) FROM token WHERE label = 'session' AND email LIKE '%@terrace.invalid'")
        audit_boundary(host)
        hostile_search_path(host)
        assert len(host.succeed("terrace-windmill-logins 3", timeout=15).splitlines()) == 3
        sessions = sql(host, "SELECT count(*) FROM token")
        sql(host, "REVOKE INSERT (outcome, reason, email, subject) ON terrace_audit.windmill_login FROM terrace_windmill")
        browser("audit-unavailable")
        assert sql(host, "SELECT count(*) FROM token") == sessions
        host.succeed("systemctl restart " + SERVER + " && systemctl start " + WORKER, timeout=1920)
        browser("verify", "--roster", "--ce")
        sql(host, "INSERT INTO terrace_audit.windmill_login (at, outcome, reason, subject) VALUES (now() - interval '401 days', 'denied', 'expired', 'x')")
        kept = sql(host, "SELECT count(*) FROM terrace_audit.windmill_login WHERE reason <> 'expired'")
        host.succeed("systemctl start terrace-windmill-login-audit-prune.service", timeout=60)
        assert sql(host, "SELECT count(*) FROM terrace_audit.windmill_login") == kept

    with subtest("quiesced off-host backup, then the original is gone"):
        stop(host, WORKER, SERVER, "terrace-identity-health.timer", "keycloak.service", "nginx.service")
        backup_access(host)
        host.succeed("umask 077; head -c 32 /dev/urandom | base64 > " + ESCROW + "/repository-password; chmod 0400 " + ESCROW + "/repository-password")
        host.succeed("terrace-backup init primary >/dev/null 2>&1", timeout=60)
        host.succeed("systemctl start terrace-backup.service", timeout=300)
        audit_before = sql(host, AUDIT)
        accounts_before = sql(host, "SELECT md5(string_agg(p::text, '|' ORDER BY email)) FROM password p")
        bindings_before = host.succeed("sha256sum < " + INPUTS + "/subjects.json")
        # The repository password stands in for the owner's offline escrow copy.
        held = tempfile.TemporaryDirectory(prefix="windmill-escrow-", dir=host.shared_dir)
        copy = "/tmp/shared/" + Path(held.name).name + "/repository-password"
        host.succeed("cp --preserve=mode " + ESCROW + "/repository-password " + copy)
        host.shutdown()

    active = replacement
    with subtest("blank replacement refuses to serve without restored bindings"):
        replacement.start()
        replacement.wait_for_unit("multi-user.target")
        replacement.fail("test -e " + INPUTS)
        assert "Windmill bindings rejected: " in replacement.fail("terrace-windmill-bindings install 2>&1", timeout=30)
        replacement.fail("test -e /run/terrace-windmill-subjects/subjects.json")

    with subtest("replacement restores the database, approvals and bindings"):
        backup_access(replacement)
        replacement.succeed("install -m 0400 " + copy + " " + ESCROW + "/repository-password")
        held.cleanup()
        replacement.succeed("terrace-backup-restore --target primary --host host --dest " + RESTORE + " >/var/tmp/restore.log 2>&1", timeout=400)
        replacement.succeed("grep -qx 'RECONCILIATION OK' " + RESTORE + "/reconciliation.txt")
        for path in [INPUTS, "/var/lib/terrace-windmill"]:
            replacement.succeed("test ! -e " + path + " && cp -a " + RESTORE + "/files" + path + " " + path)
        assert replacement.succeed("sha256sum < " + INPUTS + "/subjects.json") == bindings_before
        replacement.succeed("test -z \"$(ls -A " + PG_DATA + " 2>/dev/null)\" && install -d -m 0700 -o postgres -g postgres " + PG_DATA
                            + " && cp -a " + RESTORE + "/pgdata/. " + PG_DATA + "/ && chown -R postgres:postgres " + PG_DATA)
        replacement.succeed("systemctl start postgresql.target", timeout=120)
        assert sql(replacement, AUDIT) == audit_before
        assert sql(replacement, "SELECT md5(string_agg(p::text, '|' ORDER BY email)) FROM password p") == accounts_before
        replacement.succeed("systemctl start keycloak.service nginx.service", timeout=300)
        replacement.succeed("ip address add " + ADDRESS + "/24 dev eth1")
        client.succeed("ip neighbour flush all")
        client.wait_until_succeeds(CURL + "--fail https://identity.terrace.invalid/realms/terrace/.well-known/openid-configuration >/dev/null", timeout=120)
        # A lost binding file alone keeps the server and gateway closed.
        replacement.succeed("mv " + INPUTS + "/subjects.json /root/held.json && touch /run/windmill-test-release")
        refused_start(replacement, NO_BINDINGS)
        assert status(client, "/api/version") == "503"
        replacement.succeed("mv /root/held.json " + INPUTS + "/subjects.json; systemctl reset-failed " + SERVER)

    with subtest("the same people sign in on the replacement with their restored data"):
        start_windmill(replacement)
        proposal = replacement.succeed("terrace-windmill-bindings propose", timeout=30)
        assert "0 new, 0 with a changed subject, 0 removed" in proposal
        client.succeed("rm /root/windmill-functional/source-alumni-session.json")
        granted = {person: logins(replacement, "granted", "approved", person) for person in PEOPLE}
        browser("verify", "--roster", "--ce")
        for person in PEOPLE:
            assert logins(replacement, "granted", "approved", person) > granted[person]
        audit_boundary(replacement)

    with subtest("removing an approval on the replacement ends access"):
        replacement.succeed("python - <<'PY'\nimport json,os\np='" + INPUTS + "/bootstrap.json'\nv=json.load(open(p))\n"
                            "v['approvedUsers']=[u for u in v['approvedUsers'] if u['email']!='local-alumni@terrace.invalid']\n"
                            "os.chmod(p,0o600)\nwith open(p,'w') as f:json.dump(v,f)\nos.chmod(p,0o400)\nPY")
        replacement.succeed("systemctl restart terrace-windmill-bootstrap.service && terrace-windmill-bindings install", timeout=180)
        browser("disabled")
        assert logins(replacement, "denied", "not-bound", "local-alumni") == 1
        assert "local-alumni" not in replacement.succeed("cat /run/terrace-windmill-subjects/subjects.json")

    with subtest("owned services stop with data retained"):
        stop(replacement, WORKER, SERVER, "terrace-identity-health.timer", "keycloak.service", "nginx.service", "postgresql.service")
        replacement.succeed("test -s " + INPUTS + "/subjects.json && test -s /var/lib/terrace-windmill/migrated-image")
    print("Windmill source first install, sign-in audit and replacement-host recovery passed.")
except Exception:
    for machine in [active, client]:
        evidence(machine)
    raise
