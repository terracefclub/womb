# What the demonstration does with the running services, on virtual machines (scenario.py) and on a rented server
# (infra/nixos/lease_host_steps.py). The harness provides: `app` and `operator`, whose succeed, fail, execute and
# wait_until_succeeds run a root shell command on the server and on the people's device; step(name); hand_over(source,
# target), a file from the server to the device; start_work(name, command) and work_ended(name), a command that keeps
# running on the device with its output in /root/NAME.log; and the settings CA (its path on both), LOAD_MINUTES, DECLARED_MIB, DISK_GIB and
# CLOSURE_MIB (the system, when it is not on the measured disk).
# Labels and errors carry names and counts, never values.
import json
import re
import shlex
import time

RESTORE = "/var/lib/terrace-restore"
DEVICE = {name: f"/root/{name}-functional" for name in ["documenso", "windmill", "vaultwarden"]}
APPLICATIONS = ["terrace-documenso", "vaultwarden", "podman-terrace-windmill-server", "podman-terrace-windmill-worker"]


def sql(query, database):
    return app.succeed(f"runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -d {database} -c {shlex.quote(query)} 2>/dev/null").strip()


def witness():
    """One-way digests of what every stage must keep. Values never leave the guest."""
    def rows(query, database):
        return sql(f"select count(*) || ':' || md5(coalesce(string_agg(r::text, chr(10) order by r::text), '')) from ({query}) r", database)

    return {
        "keycloak people": rows("select id, username, email, enabled from user_entity", "keycloak"),
        "keycloak credentials": rows("select id, user_id, secret_data from credential", "keycloak"),
        "website content": rows("select id, title, slug from events where slug not like 'gateway-synthetic-event-%'", "terrace_cms"),
        "website media": rows("select id, filename, filesize from media", "terrace_cms"),
        "website migrations": rows("select name from payload_migrations", "terrace_cms"),
        "documenso people": rows('select id, email, disabled, roles, "twoFactorSecret" from "User"', "terrace_documenso"),
        "documenso envelopes": rows('select id, status, title, "completedAt" from "Envelope"', "terrace_documenso"),
        "documenso documents": rows('select id, type, md5(data), md5("initialData") from "DocumentData"', "terrace_documenso"),
        "windmill scripts": rows("select path, hash, content, lock, language from script where workspace_id = 'terrace'", "terrace_windmill"),
        "windmill variables": rows("select path, value, is_secret from variable where workspace_id = 'terrace'", "terrace_windmill"),
        "vaultwarden people": rows("select uuid, email, akey, private_key from users", "terrace_vaultwarden"),
        "vaultwarden items": rows("select uuid, user_uuid, name, data from ciphers", "terrace_vaultwarden"),
        "vaultwarden files": app.succeed("cd /var/lib/vaultwarden && find attachments rsa_key.pem -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum").split()[0],
    }


LEDGERS = {"documenso": "_prisma_migrations", "windmill": "_sqlx_migrations", "vaultwarden": "__diesel_schema_migrations"}


def ledgers():
    """How many schema changes each application has recorded."""
    return {name: int(sql(f"select count(*) from {table}", "terrace_" + name)) for name, table in LEDGERS.items()}


def kept(before, label):
    after = witness()
    changed = [name for name in before if after[name] != before[name]]
    assert not changed, f"{label}: changed {changed}"


def add_content():
    app.succeed("cd /var/lib/terrace-cms-media && echo 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGPgUbL4DwACCgFmeGgpMwAAAABJRU5ErkJggg==' | base64 -d >private.png && cp private.png public.png && chown terrace_cms:terrace_cms *.png")
    sql("insert into media(alt,public,filename,mime_type,filesize,width,height) values ('Synthetic private',false,'private.png','image/png',70,1,1),('Synthetic public',true,'public.png','image/png',70,1,1)", "terrace_cms")
    app.succeed("runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -d terrace_cms -f /etc/gateway-content.sql >/dev/null 2>&1")


def open_windmill():
    """Its first apply stops until the operator approves which Keycloak accounts may sign in."""
    assert "terrace-windmill-bindings propose" in applications("windmill", status=3)
    proposal = app.succeed("terrace-windmill-bindings propose")
    assert "3 new, 0 with a changed subject, 0 removed" in proposal and "@" not in proposal
    app.succeed("terrace-windmill-bindings approve " + proposal.split()[-1])
    applications("windmill")


def browser(service, phase, *flags):
    title = {"documenso": "Documenso functional browser", "windmill": "Windmill functional browser", "vaultwarden": "Vaultwarden browser"}[service]
    output = operator.succeed(" ".join([f"demo-{service}-browser", phase, *flags]), timeout=1200).strip()
    assert output == f"{title} phase {phase} passed."
    if service == "windmill":
        operator.succeed(f"cd {DEVICE['windmill']} && rm callback-digests.json" + (" && mv source-alumni-session.json alumni-session.json" if phase == "verify" else ""))


def create_everything():
    with step("Documenso: sign-in, a document sent, signed by its recipient and sealed; mail only in the local sink"):
        app.succeed("systemctl start documenso-test-mailpit.service")
        app.wait_until_succeeds("curl --fail --silent --max-time 2 http://127.0.0.1:8025/api/v1/info >/dev/null", timeout=30)
        browser("documenso", "create", "--signing")
        app.succeed("python3 /etc/documenso-signing-proof.py mail", timeout=120)
        hand_over("/var/lib/terrace-documenso-mail-test/recipient.json", DEVICE["documenso"] + "/recipient.json")
        app.succeed("rm -r /var/lib/terrace-documenso-mail-test")
        browser("documenso", "sign")
        app.succeed("systemctl stop documenso-test-mailpit.service")
        assert sql("select count(*) from \"Envelope\" where status = 'COMPLETED'", "terrace_documenso") == "1"
    with step("Windmill: sign-in, a private variable, scripts and Python 3.12 jobs run by an operator"):
        browser("windmill", "create", "--roster", "--ce", "--source-keycloak")
    with step("Vaultwarden: sign-in, items and attachments encrypted in the browser"):
        browser("vaultwarden", "create")


def use_everything(label, restored=False):
    """Sign in to each service through Keycloak and open the data made earlier; Windmill also runs a new job. RESTORED:
    the database is an older one than at the last use."""
    with step(f"{label}: website and CMS, sign-in and protocol checks"):
        assert app.succeed(f"SSL_CERT_FILE={CA} python3 /etc/gateway-protocol.py content", timeout=240).strip().startswith("Imported-content checks passed")
        phase = "-" + label.replace(" ", "")
        assert app.succeed(f"SSL_CERT_FILE={CA} TERRACE_SYNTHETIC_PHASE={phase} python3 /etc/gateway-protocol.py test", timeout=400).startswith("Native HTTPS protocol checks passed: ")
    with step(f"{label}: Documenso, sign-in, original and signed documents, signature valid"):
        browser("documenso", "verify", "--signing")
    with step(f"{label}: Windmill, sign-in, earlier jobs readable, new Python job run by an operator"):
        # A restored database predates the newest session, which must therefore be refused.
        browser("windmill", "verify", "--roster", "--ce", "--source-keycloak", *(["--sessions-ended"] if restored else []))
    with step(f"{label}: Vaultwarden, sign-in, items and attachments decrypted"):
        browser("vaultwarden", "restore")


def applications(names, status=0):
    code, out = app.execute(f"terrace-applications apply {names} 2>&1", timeout=1800)
    assert code == status, f"terrace-applications apply {names}: exit {code}: {out.strip()[-600:]}"
    return out


def expect(units, wanted, label):
    actual = {unit: app.succeed(f"systemctl show {unit}.service -p ActiveState --value").strip() for unit in units}
    assert all(value == wanted for value in actual.values()), f"{label}: {actual}"


def apply_update(before, old):
    """After the switch to newer releases: closed until each database is migrated, which keeps all earlier data."""
    expect(APPLICATIONS, "inactive", "after the update")
    assert app.succeed("terrace-applications status").count("closed until terrace-applications apply") == 3
    applications("")
    expect(APPLICATIONS, "active", "after the update was applied")
    kept(before, "update")
    new = ledgers()
    assert all(new[name] > old[name] for name in old), f"an application did not change its database: {old} to {new}"
    return new


def older_releases_refuse(before, new):
    """After the switch back: the older releases refuse the newer databases and change nothing."""
    expect(APPLICATIONS, "inactive", "after the rollback")
    applications("", status=1)
    for name in LEDGERS:
        app.succeed(f"journalctl --namespace='*' -t terrace-{name}-migrate --no-pager | grep -q 'A newer release changed this database'")
    expect(APPLICATIONS, "inactive", "after the refusal")
    assert ledgers() == new
    kept(before, "refusal")


def newest_snapshot():
    snapshots = json.loads(app.succeed("terrace-backup restic primary snapshots --json 2>/dev/null"))
    return max(snapshots, key=lambda item: item["time"])["id"]


def backup():
    app.succeed("systemctl start terrace-backup.service || { journalctl -u terrace-backup.service -n 30 --no-pager -o cat; exit 1; }", timeout=900)
    return newest_snapshot()


def public_listeners():
    """The addresses other machines can reach. Only SSH and HTTPS may be among them."""
    lines = app.succeed("ss -H -ltn | awk '{print $4}'").split()
    found = {line for line in lines if not re.match(r"(127\.0\.0\.1|\[::1\]|\[::ffff:127\.0\.0\.1\])(%\w+)?:", line)}
    assert found == {"0.0.0.0:22", "0.0.0.0:443", "[::]:22", "[::]:443"}, f"public listeners {found}"


def health(label):
    app.wait_until_succeeds("systemctl start terrace-identity-health.service", timeout=120)
    code, out = app.execute("terrace-production health 2>&1")
    assert code == 0, f"{label}: health exit {code}: {out.strip()[-800:]}"


def restore_in_place(snapshot):
    """Each application's data as it was in SNAPSHOT; what was there is set aside."""
    app.succeed(f"umask 077; terrace-backup-restore --target primary --snapshot {snapshot} --dest {RESTORE} >/var/tmp/restore.log 2>&1", timeout=1800)
    code, out = app.execute(f"terrace-applications restore --snapshot {snapshot} documenso vaultwarden windmill 2>&1", timeout=1800)
    assert code == 0, f"terrace-applications restore: exit {code}: {out.strip()[-600:]}"


def discard_replaced():
    """What the restore set aside, once the older data is seen to work."""
    app.succeed(f"rm -rf {RESTORE} /var/lib/*.replaced")
    for name in LEDGERS:
        app.succeed(f"runuser -u postgres -- dropdb terrace_{name}_replaced")


def measure():
    app.succeed("systemd-run --unit=demo-measure --setenv=PATH=/run/current-system/sw/bin python3 /etc/terrace-demo-measure.py /run/demo-measure.json /run/demo-measure-stop")


def measured():
    app.fail("systemctl is-failed --quiet demo-measure.service")
    peak = json.loads(app.succeed("cat /run/demo-measure.json"))
    peak |= {"declaredMiB": DECLARED_MIB, "systemClosureMiB": CLOSURE_MIB, "containerImagesMiB": int(app.succeed("du -xsm /var/lib/containers").split()[0])}
    disk = peak["diskUsedMiB"] + CLOSURE_MIB
    assert peak["usedMiB"] * 4 <= DECLARED_MIB * 3, f"memory: {peak}"
    assert disk * 4 <= DISK_GIB * 1024 * 3, f"disk: {peak}"
    assert not peak["killed"] and app.succeed("journalctl -k --no-pager | grep -c 'Out of memory\\|oom-kill' || true").strip() == "0", f"the kernel ended a process for memory: {peak}"
    return peak


WORK = {
    "documenso": "demo-documenso-browser verify --signing",
    "windmill": "demo-windmill-browser verify --roster --ce --source-keycloak && cd /root/windmill-functional && rm callback-digests.json && mv source-alumni-session.json alumni-session.json",
    # Two sign-ins each time. Vaultwarden lets one address sign in ten times, then once a minute.
    "vaultwarden": "demo-vaultwarden-browser restore && sleep 120",
}


def busy():
    """Visitors on every service, a large script always running, somebody at work in each application, and backups."""
    start_work("load", f"python3 /etc/terrace-demo-load.py {CA} {LOAD_MINUTES * 60} 40 {DEVICE['windmill']}/alumni-session.json")
    for name, command in WORK.items():
        start_work(name, f"until grep -q '^{{' /root/load.log; do ({command}) || exit 1; sleep 20; done")
    backups = 0
    while work_ended("load") is None:
        earlier = newest_snapshot()
        assert backup() != earlier, "no backup finished under load"
        backups += 1
        pause = time.monotonic() + 420
        while time.monotonic() < pause and work_ended("load") is None:
            time.sleep(5)
    assert work_ended("load") == 0, "the visitors' program failed"
    # Not simply the last line: the device's tunnels write there too when they close.
    load = json.loads(operator.succeed("grep '^{' /root/load.log | tail -n 1"))
    load |= {"minutes": LOAD_MINUTES, "backups": backups, "browserRounds": {}}
    for name in WORK:
        deadline = time.monotonic() + 600
        while work_ended(name) is None:
            assert time.monotonic() < deadline, f"{name} did not finish after the load"
            time.sleep(5)
        log = operator.succeed(f"cat /root/{name}.log")
        facts = operator.execute(f"cat {DEVICE[name]}/failure-network.json 2>/dev/null")[1]
        assert work_ended(name) == 0, f"{name} under load: {log[-600:]} {facts}"
        load["browserRounds"][name] = log.count(" passed.")
    assert load["requests"] > 200 * LOAD_MINUTES and sum(load["failures"].values()) <= load["requests"] // 100, f"synthetic visitors: {load}"
    jobs = load["jobs"]
    assert jobs["succeeded"] >= LOAD_MINUTES and not jobs["failed"] and not jobs["unfinished"] and jobs["refused"] * 100 <= jobs["succeeded"], f"large scripts: {load}"
    return load
