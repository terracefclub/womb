# Included in the NixOS test driver. All SQL and destructive operations run in
# the marked guest, with both generations of writers stopped.
def ce_database(phase):
    command = "python -B /etc/windmill-ce/ce_recovery.py " + phase
    assert host.succeed(command, timeout=180).strip() == "Windmill CE " + phase + " passed."


def ce_subjects(phase):
    command = "python -B /etc/windmill-ce/source_subjects.py " + phase
    assert host.succeed(command, timeout=20).strip() == "Windmill synthetic subject configuration passed."


def ce_bootstrap(unit):
    try:
        host.succeed("systemctl start " + unit, timeout=150)
    except Exception:
        # Keep all journal text in the guest. Only the existing fixed vocabulary
        # and bounded numeric readbacks are eligible for the driver log.
        command = (
            "cd /etc/windmill-ce && PYTHONPATH=/etc/windmill-evidence python -B -c '"
            "import diagnostics, source_callback_logs as logs; "
            "data = logs.journal((\"--namespace=terrace-apps\", \"--unit=terrace-ce-windmill-bootstrap.service\")); "
            "print(*diagnostics.summarize_text(data.decode(errors=\"replace\")))'"
        )
        if source_keycloak:
            status, summary = host.execute(command, timeout=15)
            if status == 0:
                print(summary.strip())
        raise


def ce_start(mode):
    name = "terrace-ce-windmill-" + mode
    unit = "podman-" + name + ".service"
    host.succeed("systemctl start " + unit, timeout=300)
    host.wait_for_unit(unit, timeout=45)
    image = "terrace/windmill:1.917.0" if source_keycloak else "ghcr.io/windmill-labs/windmill:1.917.0"
    expected = host.succeed("podman image inspect --format '{{.Id}}' " + image).strip()
    actual = host.succeed("podman container inspect --format '{{.Image}}' " + name).strip()
    assert len(expected.removeprefix("sha256:")) == 64
    assert actual.removeprefix("sha256:") == expected.removeprefix("sha256:")
    if mode != "worker":
        port = "18003" if mode == "migrate" else "18001"
        request = "curl -fsS --max-time 5 http://127.0.0.1:" + port + "/api/version"
        host.wait_until_succeeds(request + " >/dev/null", timeout=120)
        # Unauthenticated 1.917 reports only its edition. Bind the release to
        # the exact image loaded above, including for the worker.
        if not source_keycloak:
            assert host.succeed(request).strip() == "CE"
        client.fail("nc -z -w 2 host " + port, timeout=5)


def ce_stop():
    for mode in ("worker", "server"):
        stopped("podman-terrace-ce-windmill-" + mode + ".service")
    host.succeed("test ! -e /run/terrace-windmill-ready")


def run_ce():
    bootstrap = "terrace-ce-windmill-bootstrap.service"
    approvals = "/var/lib/terrace-windmill-inputs/bootstrap.json"
    with subtest("original CE snapshot and isolated migration with closed ingress"):
        if source_keycloak:
            ce_subjects("prepare")
        ce_database("save")
        ce_start("migrate")
        assert host.succeed(CURL + "--silent --max-time 5 -o /dev/null -w '%{http_code}' https://windmill.terrace.invalid/api/version").strip() == "503"
        gate = "cd /etc/windmill-ce && python -B -c 'import ce_recovery as ce; ce.require_version(ce.CE_VERSION)'"
        host.wait_until_succeeds(gate + " 2>/dev/null", timeout=120)
        stopped("podman-terrace-ce-windmill-migrate.service")
    for stage in ("migration", "fresh restore"):
        release = "Nix-built Windmill" if source_keycloak else "official CE"
        with subtest(release + " individual OIDC and original roster job after " + stage):
            if stage == "fresh restore":
                ce_database("restore")
                if source_keycloak:
                    ce_subjects("missing")
            ce_start("server")
            if source_keycloak and stage == "fresh restore":
                with subtest("missing approval file disables Keycloak on the restored server"):
                    status = "curl -sS --max-time 5 -o /dev/null -w '%{http_code}' "
                    sessions = sql("SELECT count(*) FROM token WHERE email = 'local-editorial-admin@terrace.invalid'")
                    host.succeed("set -o pipefail; curl -fsS --max-time 5 http://127.0.0.1:18001/api/oauth/list_logins | jq -e '.oauth == []' >/dev/null", timeout=10)
                    assert host.succeed(status + "http://127.0.0.1:18001/api/oauth/login/keycloak", timeout=10).strip() == "404"
                    assert host.succeed(CURL + "--silent --max-time 5 -o /dev/null -w '%{http_code}' https://windmill.terrace.invalid/api/version", timeout=10).strip() == "503"
                    assert sql("SELECT count(*) FROM token WHERE email = 'local-editorial-admin@terrace.invalid'") == sessions
                    ce_subjects("original")
            ce_bootstrap(bootstrap)
            ce_start("worker")
            browser("verify", ce=True, source=source_keycloak)
            if stage == "fresh restore":
                if source_keycloak:
                    ce_source_subject_mismatch()
                host.succeed("cp -p " + approvals + " /root/ce-original.json")
                revoke(bootstrap, source=source_keycloak)
                client.succeed("rm /root/windmill-functional/revocation.json")
                if source_keycloak:
                    ce_source_recovery()
            if source_keycloak:
                client.succeed("rm /root/windmill-functional/source-alumni-session.json", timeout=10)
            ce_stop()
    with subtest("rollback to original CE snapshot and original approvals"):
        ce_database("rollback")
        if source_keycloak:
            ce_subjects("cleanup")
        host.succeed("cp -p /root/ce-original.json " + approvals + " && rm /root/ce-original.json")
        host.succeed("test ! -e /var/lib/terrace-windmill-ce-proof")


def ce_source_subject_mismatch():
    with subtest("approved verified address with a different subject cannot mint a session"):
        count = "SELECT count(*) FROM token WHERE email='local-editorial-admin@terrace.invalid'"
        sessions = sql(count)
        ce_subjects("mismatch")
        try:
            browser("subject-mismatch", source=True)
            assert sql(count) == sessions
        finally:
            ce_subjects("original")


def ce_source_recovery():
    with subtest("source Keycloak outage denies sign-in and permits private recovery"):
        host.succeed("systemctl stop terrace-identity-health.timer", timeout=10)
        assert host.succeed("systemctl show terrace-identity-health.timer -p ActiveState --value", timeout=10).strip() == "inactive"
        stopped("terrace-identity-health.service")
        stopped("keycloak.service")
        host.succeed("listeners=$(ss -H -ltn '( sport = :8088 or sport = :9000 )') && test -z \"$listeners\"", timeout=10)
        count = "SELECT count(*) FROM token WHERE email='admin@windmill.dev'"
        sessions = sql(count)
        password = "https://windmill.terrace.invalid/api/auth/login"
        sso = "https://windmill.terrace.invalid/api/oauth/login/keycloak"
        status = CURL + "--silent --max-time 25 -o /dev/null -w '%{http_code}' "
        assert client.succeed(status + sso, timeout=30).strip() == "503"
        assert client.succeed(status + "-X POST " + password, timeout=30).strip() == "403"
        assert host.succeed("terrace-windmill-inspect", timeout=55).strip() == "Native Windmill private admin readback passed."
        assert sql(count) == sessions
        host.succeed("systemctl start keycloak.service terrace-identity-health.timer", timeout=300)
        host.wait_until_succeeds(CURL + "--fail --silent --max-time 5 https://identity.terrace.invalid/realms/terrace/.well-known/openid-configuration >/dev/null", timeout=90)
        host.succeed("systemctl start terrace-identity-health.service", timeout=15)
        browser("disabled", source=True)
        client.succeed("rm /root/windmill-functional/revocation.json")
