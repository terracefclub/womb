# The demonstration of the full production profile (docs/production-demo.md): test.nix prepends the settings and services.py.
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


def hand_over(source, target):
    operator.succeed("install -d -m 0700 /tmp/shared/hand")
    app.succeed(f"cp {source} /tmp/shared/hand/file")
    operator.succeed(f"install -m 0400 /tmp/shared/hand/file {target} && rm -r /tmp/shared/hand")


def start_work(name, command):
    operator.succeed(f"rm -f /root/{name}.*; systemd-run --unit=demo-work-{name} -p StandardOutput=file:/root/{name}.log -p StandardError=inherit --setenv=HOME=/root "
                     "--setenv=PATH=/run/current-system/sw/bin sh -c " + shlex.quote(f"({command}); echo $? >/root/{name}.code"))


def work_ended(name):
    code, out = operator.execute(f"cat /root/{name}.code")
    return int(out) if code == 0 and out.strip() else None


def state(unit, prop="ActiveState"):
    return app.succeed(f"systemctl show {unit}.service -p {prop} --value").strip()


def expect(units, wanted, label):
    actual = {unit: state(unit) for unit in units}
    assert all(value == wanted for value in actual.values()), f"{label}: {actual}"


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
        add_content()
        assert app.succeed(f"SSL_CERT_FILE={CA} python3 /etc/gateway-protocol.py test", timeout=400).startswith("Native HTTPS protocol checks passed: ")
    with step("applications closed until their release step, then migrated; Windmill waits for approved accounts"):
        expect(APPLICATIONS, "inactive", "before terrace-applications apply")
        assert app.succeed("terrace-applications status").count("closed until terrace-applications apply") == 3
        applications("documenso vaultwarden")
        open_windmill()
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

    create_everything()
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
