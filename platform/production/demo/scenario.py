# The demonstration of the full production profile (docs/production-demo.md): test.nix prepends the settings.
# Synthetic people, documents and keys only. Labels and errors carry names and counts, never values.
import contextlib
import json
import os
import re
import shlex
import time
from typing import Any

STORE = "/root/store"
ENV = f"export TERRACE_SECRETS_STORE={STORE} SOPS_AGE_KEY_FILE=/root/escrow/escrow.age TERRACE_SECRETS_SCRATCH=/dev/shm TERRACE_ESCROW_RECIPIENT={ESCROW_RECIPIENT}; "
STAGE = "/dev/shm/terrace-stage-app"
CA = "/etc/terrace-rehearsal-ca.pem"
RESTORE = "/var/lib/terrace-restore"
KNOWN_HOSTS = "/root/app_known_hosts"
SSH = f"ssh -i /root/.ssh/operator -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile={KNOWN_HOSTS} operator@app "
DEVICE = {name: f"/root/{name}-functional" for name in ["documenso", "windmill", "vaultwarden"]}
APPLICATIONS = ["terrace-documenso", "vaultwarden", "podman-terrace-windmill-server", "podman-terrace-windmill-worker"]
WRITERS = ["postgresql", "keycloak", "nginx", "terrace-cms", "terrace-web", *APPLICATIONS]

receipt: dict[str, Any] = {"schema": 1, "kind": "production-demonstration", "runId": RUN_ID, "target": "virtual-machine", "steps": [], "passed": False}


@contextlib.contextmanager
def step(name):
    started = time.monotonic()
    with subtest(name):
        yield
        # Only free memory goes back to the builder (test.nix), so empty the file caches.
        for machine in (operator, app):
            if machine.booted:
                machine.succeed("sync; echo 3 >/proc/sys/vm/drop_caches")
    receipt["steps"].append({"name": name, "seconds": round(time.monotonic() - started, 1)})


def op(command, **kwargs):
    return operator.succeed(ENV + command, **kwargs)


def state(unit, prop="ActiveState"):
    return app.succeed(f"systemctl show {unit}.service -p {prop} --value").strip()


def expect(units, wanted, label):
    actual = {unit: state(unit) for unit in units}
    assert all(value == wanted for value in actual.values()), f"{label}: {actual}"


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


def browser(service, phase, *flags):
    title = {"documenso": "Documenso functional browser", "windmill": "Windmill functional browser", "vaultwarden": "Vaultwarden browser"}[service]
    output = operator.succeed(" ".join([f"demo-{service}-browser", phase, *flags]), timeout=1200).strip()
    assert output == f"{title} phase {phase} passed."
    if service == "windmill":
        operator.succeed(f"cd {DEVICE['windmill']} && rm callback-digests.json" + (" && mv source-alumni-session.json alumni-session.json" if phase == "verify" else ""))


def use_everything(label):
    """Sign in to each service through Keycloak and open the data made earlier; Windmill also runs a new job."""
    with step(f"{label}: website and CMS, sign-in and protocol checks"):
        assert app.succeed(f"SSL_CERT_FILE={CA} python3 /etc/gateway-protocol.py content", timeout=240).strip().startswith("Imported-content checks passed")
        phase = "-" + label.replace(" ", "")
        assert app.succeed(f"SSL_CERT_FILE={CA} TERRACE_SYNTHETIC_PHASE={phase} python3 /etc/gateway-protocol.py test", timeout=400).startswith("Native HTTPS protocol checks passed: ")
    with step(f"{label}: Documenso, sign-in, original and signed documents, signature valid"):
        browser("documenso", "verify", "--signing")
    with step(f"{label}: Windmill, sign-in, earlier jobs readable, new Python job run by an operator"):
        # The restored database predates the newest session, which must therefore be refused.
        browser("windmill", "verify", "--roster", "--ce", "--source-keycloak", *(["--sessions-ended"] if label != "updated" else []))
    with step(f"{label}: Vaultwarden, sign-in, items and attachments decrypted"):
        browser("vaultwarden", "restore")


def push(count):
    out = op("terrace-secrets push app --address app --identity /root/.ssh/operator --rehearsal")
    assert f"Installed {count} encrypted secrets." in out, out


def stage_host_key():
    operator.succeed(f"rm -rf /tmp/shared/stage/app && install -d -m 0700 /tmp/shared/stage/app && cp {STAGE}/ssh_host_ed25519_key {STAGE}/ssh_host_ed25519_key.pub /tmp/shared/stage/app/")
    operator.succeed(f"echo \"app $(cut -d' ' -f1,2 {STAGE}/ssh_host_ed25519_key.pub)\" >{KNOWN_HOSTS}")


def boot_empty_host(count):
    app.start()
    app.wait_for_unit("multi-user.target")
    operator.succeed("rm -rf /tmp/shared/stage/app")
    op("terrace-secrets host unstage app")
    push(count)
    app.succeed("terrace-secrets verify")
    expect(WRITERS, "inactive", "before adoption")


def applications(names, status=0):
    code, out = app.execute(f"terrace-applications apply {names} 2>&1", timeout=1800)
    assert code == status, f"terrace-applications apply {names}: exit {code}: {out.strip()[-600:]}"
    return out


def adopt(mode):
    app.succeed(f"terrace-production adopt {mode}", timeout=600)
    app.wait_for_unit("keycloak.service", timeout=360)


def start_website():
    app.succeed("systemctl start terrace-cms-migrate.service && systemctl start terrace-cms.service terrace-web.service", timeout=300)


def deploy(system):
    op(f"terrace-deploy --key /root/signing/deploy.sec --address app --identity /root/.ssh/operator --known-hosts {KNOWN_HOSTS} {system}", timeout=1800)
    # A switch while the copy's user session is still ending reports a failed user activation.
    app.wait_until_succeeds("test \"$(systemctl show user@$(id -u operator).service -p ActiveState --value)\" = inactive", timeout=120)
    app.succeed(f"terrace-production activate {system} 2>&1", timeout=900)
    assert app.succeed("readlink -f /run/current-system").strip() == system


def health(label):
    app.wait_until_succeeds("systemctl start terrace-identity-health.service", timeout=120)
    code, out = app.execute("terrace-production health 2>&1")
    assert code == 0, f"{label}: health exit {code}: {out.strip()[-800:]}"


def newest_snapshot():
    snapshots = json.loads(app.succeed("terrace-backup restic primary snapshots --json 2>/dev/null"))
    return max(snapshots, key=lambda item: item["time"])["id"]


def backup():
    app.succeed("systemctl start terrace-backup.service", timeout=900)
    return newest_snapshot()


def no_secret_on_disk(label):
    """Search the raw disk, files and journal for every delivered secret, with a planted control the same search must find."""
    app.succeed("rm -rf /run/demo-scan && install -d -m 0700 /run/demo-scan && "
                "rehearsal-patterns /run/demo-scan/values --directory \"$(readlink /run/secrets)\" >/dev/null && "
                "rehearsal-patterns /run/demo-scan/disk --exclude-database --directory \"$(readlink /run/secrets)\" >/dev/null")
    control = "terrace-demo-control-" + os.urandom(16).hex()
    app.succeed(f"echo {control} >/run/demo-scan/control && echo {control} >/var/tmp/demo-control && logger {control} && sync && systemd-run --quiet --unit=demo-scan-control /bin/sh -c '/run/current-system/sw/bin/sleep 1200; :' {control}")
    files = "find / -xdev \\( -path /nix -o -path /var/lib/postgresql \\) -prune -o -type f -print0 | xargs -0r sh -c 'grep -lF -D skip -f \"$0\" -- \"$@\"; test $? -le 1 || exit 255' {} | wc -l"
    # A read that fails must fail the step: only grep's "nothing found" is an accepted failure (the driver sets pipefail).
    for where, command in {
        "files": files,
        "raw disk": "dd if=/dev/vda iflag=direct bs=4M status=none | tr '\\0' '\\n' | { grep -acF -f {} || test $? -eq 1; }",
        "journal": "journalctl --namespace='*' -o export --no-pager 2>/dev/null | { grep -acF -f {} || test $? -eq 1; }",
        "process arguments": "(cat /proc/[0-9]*/cmdline 2>/dev/null || true) | tr '\\0' '\\n' | { grep -acF -f {} || test $? -eq 1; }",
    }.items():
        # Keycloak keeps the applications' client secrets in its database, so the raw disk holds those by design.
        values = "disk" if where == "raw disk" else "values"
        assert int(app.succeed(command.replace("{}", "/run/demo-scan/control"), timeout=1800)) > 0, f"{label}: the {where} search is blind"
        hits = app.succeed(command.replace("{}", f"/run/demo-scan/{values}"), timeout=1800).strip()
        assert hits == "0", f"{label}: {hits} secret values in {where}"
    app.succeed("systemctl stop demo-scan-control.service; rm -rf /run/demo-scan /var/tmp/demo-control")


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
    "vaultwarden": "demo-vaultwarden-browser restore",
}


def busy():
    """Visitors on every service, a large script always running, somebody at work in each application, and backups."""
    unit = "systemd-run --unit=demo-{} -p StandardOutput=file:/root/{} -p StandardError=inherit --setenv=HOME=/root --setenv=PATH=/run/current-system/sw/bin "
    operator.succeed("rm -f /root/load.json /root/load-done; " + unit.format("load", "load.json") + f"python3 /etc/terrace-demo-load.py {CA} {LOAD_MINUTES * 60} 40 {DEVICE['windmill']}/alumni-session.json")
    for name, command in WORK.items():
        operator.succeed(unit.format("work-" + name, f"work-{name}.log") + "sh -c " + shlex.quote(f"until test -e /root/load-done; do ({command}) || exit 1; sleep 20; done"))
    backups = 0
    while operator.execute("systemctl is-active --quiet demo-load.service")[0] == 0:
        earlier = newest_snapshot()
        assert backup() != earlier, "no backup finished under load"
        backups += 1
        operator.execute("timeout 420 sh -c 'while systemctl is-active --quiet demo-load.service; do sleep 5; done'", timeout=460)
    operator.succeed("touch /root/load-done")
    load = json.loads(operator.succeed("cat /root/load.json"))
    load |= {"minutes": LOAD_MINUTES, "backups": backups, "browserRounds": {}}
    for name in WORK:
        operator.wait_until_succeeds(f"! systemctl is-active --quiet demo-work-{name}.service", timeout=600)
        log = operator.succeed(f"cat /root/work-{name}.log")
        assert operator.execute(f"systemctl is-failed --quiet demo-work-{name}.service")[0] != 0, f"{name} under load: {log[-600:]}"
        load["browserRounds"][name] = log.count(" passed.")
    assert load["requests"] > 200 * LOAD_MINUTES and sum(load["failures"].values()) <= load["requests"] // 100, f"synthetic visitors: {load}"
    assert load["jobs"]["succeeded"] >= LOAD_MINUTES and not load["jobs"]["failed"], f"large scripts: {load}"
    return load


def write_receipt():
    (app.out_dir / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print("PRODUCTION-DEMO " + json.dumps(receipt))


def demonstrate():
    operator.start()
    operator.wait_for_unit("multi-user.target")
    operator.wait_for_unit("sshd.service")
    operator.succeed("install -d -m 0700 /root/escrow /root/.ssh /root/signing /root/.pki/nssdb " + STORE + " " + " ".join(DEVICE.values()))
    operator.succeed(f"install -m 0600 {KEYS}/operator /root/.ssh/operator && install -m 0600 {KEYS}/deploy.sec /root/signing/deploy.sec")
    operator.succeed(f"install -m 0600 {KEYS}/escrow.age /root/escrow/escrow.age && install -m 0644 {KEYS}/escrow.pub {STORE}/escrow.recipient")
    operator.succeed(f"certutil -N -d sql:/root/.pki/nssdb --empty-password && certutil -A -d sql:/root/.pki/nssdb -n TerraceDemonstration -t C,, -i {CA}")

    with step("operator: host key, generated secrets, certificate, people and signing certificate"):
        op("terrace-secrets host create app --role app --feature applications && terrace-secrets generate app")
        op("demo-secrets", timeout=300)
        assert f"app: {SECRETS} secrets encrypted to exactly the host key and the pinned escrow key." in op("terrace-secrets check app --rehearsal")
        public = op("terrace-secrets public app backup/primary/sftp-key").strip()
        operator.succeed("install -d -o restic -g users -m 0700 /home/restic/.ssh /home/restic/repository && echo " + shlex.quote(public)
                         + " >/home/restic/.ssh/authorized_keys && chown restic:users /home/restic/.ssh/authorized_keys && chmod 0600 /home/restic/.ssh/authorized_keys")
        stage_host_key()

    with step("empty server: first boot, secrets delivered, nothing runs before adoption"):
        boot_empty_host(SECRETS)
    with step("adoption, enrollment of synthetic people, website and CMS"):
        app.succeed("install -d -m 0700 /run/terrace-rehearsal && install -m 0400 /run/secrets/rendered/rehearsal/keycloak-bootstrap.env /run/terrace-rehearsal/keycloak-bootstrap.env")
        if app.execute("test -L /nix/var/nix/profiles/system")[0] != 0:
            app.succeed("nix-env -p /nix/var/nix/profiles/system --set $(readlink -f /run/current-system)")
        adopt("--new")
        app.succeed(f"SSL_CERT_FILE={CA} python3 /etc/gateway-protocol.py seed && rm -rf /run/terrace-rehearsal", timeout=240)
        start_website()
        app.succeed("cd /var/lib/terrace-cms-media && echo 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGPgUbL4DwACCgFmeGgpMwAAAABJRU5ErkJggg==' | base64 -d >private.png && cp private.png public.png && chown terrace_cms:terrace_cms *.png")
        sql("insert into media(alt,public,filename,mime_type,filesize,width,height) values ('Synthetic private',false,'private.png','image/png',70,1,1),('Synthetic public',true,'public.png','image/png',70,1,1)", "terrace_cms")
        app.succeed("runuser -u postgres -- psql -XAt -v ON_ERROR_STOP=1 -d terrace_cms -f /etc/gateway-content.sql >/dev/null 2>&1")
        assert app.succeed(f"SSL_CERT_FILE={CA} python3 /etc/gateway-protocol.py test", timeout=400).startswith("Native HTTPS protocol checks passed: ")
    with step("applications closed until their release step, then migrated; Windmill waits for approved accounts"):
        expect(APPLICATIONS, "inactive", "before terrace-applications apply")
        assert app.succeed("terrace-applications status").count("closed until terrace-applications apply") == 3
        applications("documenso vaultwarden")
        assert "terrace-windmill-bindings propose" in applications("windmill", status=3)
        proposal = app.succeed("terrace-windmill-bindings propose")
        assert "3 new, 0 with a changed subject, 0 removed" in proposal and "@" not in proposal
        app.succeed("terrace-windmill-bindings approve " + proposal.split()[-1])
        applications("windmill")
        expect(WRITERS, "active", "after terrace-applications apply")
        app.succeed("terrace-backup init primary >/dev/null 2>&1")
        backup()
        health("first installation")
        measure()
    with step("only SSH and HTTPS answer from outside, on every service name"):
        listeners = {line for line in app.succeed("ss -H -ltn | awk '{print $4}'").split() if not re.match(r"(127\.0\.0\.1|\[::1\]|\[::ffff:127\.0\.0\.1\])(%\w+)?:", line)}
        assert listeners == {"0.0.0.0:22", "0.0.0.0:443", "[::]:22", "[::]:443"}, f"public listeners {listeners}"
        for port in [443, 22]:
            operator.succeed(f"timeout 5 bash -c '</dev/tcp/app/{port}'")
        for port in [80, 5432, 8088, 9000, 13048, 13050, 18001, 18222]:
            operator.fail(f"timeout 5 bash -c '</dev/tcp/app/{port}'")
        for name in NAMES:
            operator.succeed(f"curl --cacert {CA} -s -o /dev/null --max-time 20 https://{name}/")

    with step("Documenso: sign-in, a document sent, signed by its recipient and sealed; mail only in the local sink"):
        app.succeed("systemctl start documenso-test-mailpit.service")
        app.wait_until_succeeds("curl --fail --silent --max-time 2 http://127.0.0.1:8025/api/v1/info >/dev/null", timeout=30)
        browser("documenso", "create", "--signing")
        app.succeed("python3 /etc/documenso-signing-proof.py mail", timeout=120)
        operator.succeed("install -d -m 0700 /tmp/shared/mail")
        app.succeed("cp /var/lib/terrace-documenso-mail-test/recipient.json /tmp/shared/mail/ && rm -r /var/lib/terrace-documenso-mail-test")
        operator.succeed(f"install -m 0400 /tmp/shared/mail/recipient.json {DEVICE['documenso']}/recipient.json && rm -r /tmp/shared/mail")
        browser("documenso", "sign")
        app.succeed("systemctl stop documenso-test-mailpit.service")
        assert sql("select count(*) from \"Envelope\" where status = 'COMPLETED'", "terrace_documenso") == "1"
    with step("Windmill: sign-in, a private variable, scripts and Python 3.12 jobs run by an operator"):
        browser("windmill", "create", "--roster", "--ce", "--source-keycloak")
    with step("Vaultwarden: sign-in, items and attachments encrypted in the browser"):
        browser("vaultwarden", "create")

    with step("a few years of data: people, posts, pictures, signed documents, jobs and vault items"):
        print(app.succeed("python3 /etc/terrace-demo-fill.py 2>&1", timeout=1800))
    with step("backup before the update"):
        before, old = witness(), ledgers()
        snapshot = backup()
    with step("update: a signed system with the next release of each application, closed until its database is migrated"):
        deploy(NEXT)
        expect(APPLICATIONS, "inactive", "after the update")
        assert app.succeed("terrace-applications status").count("closed until terrace-applications apply") == 3
        applications("")
        expect(WRITERS, "active", "after the update was applied")
        kept(before, "update")
        new = ledgers()
        assert all(new[name] > old[name] for name in old), f"an application did not change its database: {old} to {new}"
        receipt["updates"] = {name: VERSIONS[name] | {"schemaChanges": new[name] - old[name]} for name in old}
    use_everything("updated")

    with step(f"{LOAD_MINUTES} minutes of 40 visitors, large scripts, people at work and backups"):
        load = busy()
        receipt["measured"] = measured() | {"load": load}
        expect(WRITERS, "active", "after the load")

    with step("rollback: the previous releases refuse the newer databases and change nothing"):
        after = witness()
        app.succeed("terrace-production rollback 2>&1", timeout=900)
        assert app.succeed("readlink -f /run/current-system").strip() == BASE
        expect(APPLICATIONS, "inactive", "after the rollback")
        applications("", status=1)
        for name in LEDGERS:
            app.succeed(f"journalctl --namespace='*' -t terrace-{name}-migrate --no-pager | grep -q 'A newer release changed this database'")
        expect(APPLICATIONS, "inactive", "after the refusal")
        assert ledgers() == new
        kept(after, "refusal")
    with step("the way back on the same server: the applications' data restored from the backup taken before the update"):
        app.succeed(f"umask 077; terrace-backup-restore --target primary --snapshot {snapshot} --dest {RESTORE} >/var/tmp/restore.log 2>&1", timeout=1800)
        code, out = app.execute("terrace-applications restore documenso vaultwarden windmill 2>&1", timeout=1800)
        assert code == 0, f"terrace-applications restore: exit {code}: {out.strip()[-600:]}"
        expect(WRITERS, "active", "after the restore in place")
        assert ledgers() == old
        kept(before, "restore in place")
    use_everything("rolled back")
    with step("memory and disk of the whole run"):
        receipt["measured"] = measured() | {"load": load}
        # What the restore set aside, once the older releases are seen to work.
        app.succeed(f"touch /run/demo-measure-stop; rm -rf {RESTORE} /var/lib/*.replaced")
        for name in LEDGERS:
            app.succeed(f"runuser -u postgres -- dropdb terrace_{name}_replaced")
        health("rolled back")

    with step("no secret in files, on the raw disk, in the journal or in process arguments"):
        no_secret_on_disk("first server")
    with step("the server and its disk destroyed; an empty replacement with a new key"):
        app.shutdown()
        [disk] = app.state_dir.glob("*.qcow2")
        disk.unlink()
        op("terrace-secrets host create app --role app --replace && terrace-secrets rekey app && terrace-secrets check app --rehearsal")
        stage_host_key()
        boot_empty_host(SECRETS)
        assert "delivered as a replacement" in app.fail("terrace-production adopt --new 2>&1")
    with step("restore of the backup taken before the update, reconciled, and adopted"):
        app.succeed(f"umask 077; terrace-backup-restore --target primary --snapshot {snapshot} --dest {RESTORE} >/var/tmp/restore.log 2>&1", timeout=1800)
        app.succeed(f"grep -qx 'RECONCILIATION OK' {RESTORE}/reconciliation.txt")
        for path in FILE_SETS:
            app.succeed(f"test ! -L {path} && {{ test ! -e {path} || test -z \"$(ls -A {path})\"; }} && mkdir -p {path} && cp -a {RESTORE}/files{path}/. {path}/ && chown --reference={RESTORE}/files{path} {path} && chmod --reference={RESTORE}/files{path} {path}")
        app.succeed(f"test ! -e {PG_DIRECTORY} || test -z \"$(ls -A {PG_DIRECTORY})\"")
        app.succeed(f"install -d -m 0700 -o postgres -g postgres {PG_DIRECTORY} && cp -a {RESTORE}/pgdata/. {PG_DIRECTORY}/ && chown -R postgres:postgres {PG_DIRECTORY}")
        # The adoption reads the reconciliation report; the decrypted copy goes afterwards.
        adopt("--restored")
        app.succeed(f"rm -rf {RESTORE}")
        start_website()
        # The restored release records match this system, so the applications open without a new migration.
        assert app.succeed("terrace-applications status").count(": migrated for this release") == 3
        expect(WRITERS, "active", "after the restore")
        kept(before, "restore")
    use_everything("restored")
    with step("first backup of the replacement, timers armed, health passes, no secret on its disk"):
        backup()
        app.succeed("terrace-production arm-timers && terrace-production arm-timers --in-service")
        health("replacement")
        no_secret_on_disk("replacement")
    with step("both machines off"):
        app.shutdown()
        operator.shutdown()
    receipt["passed"] = True


try:
    demonstrate()
finally:
    write_receipt()
