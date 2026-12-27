{
  pkgs,
  module,
  relayModule,
}: let
  certificate = pkgs.runCommand "terrace-backup-test-certificate" {nativeBuildInputs = [pkgs.openssl];} ''
    mkdir -p $out
    openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes \
      -keyout $out/key.pem -out $out/cert.pem \
      -subj '/CN=relay' -addext 'subjectAltName=DNS:relay' 2>/dev/null
  '';
  # Throwaway secrets are generated inside the VM at test time; only their paths are configured.
  secrets = "/var/lib/backup-test-secrets";
  hybridKex = "mlkem768x25519-sha256";
  classicalKex = "curve25519-sha256";
  kexOverride = "/run/terrace-backup-test-kex.conf";
  sftpTarget = name: {
    enable = true;
    repository = "sftp:restic@target:restic-${name}";
    passwordFile = "${secrets}/${name}-password";
    sftp =
      {
        identityFile = "${secrets}/id_ed25519";
        knownHostsFile = "${secrets}/known_hosts";
      }
      // pkgs.lib.optionalAttrs (name == "primary") {requireHybridKex = true;};
  };
in {
  name = "terrace-backups";
  nodes = {
    source = {...}: {
      imports = [module relayModule];
      virtualisation.memorySize = 2048;
      terrace.relay = {
        enable = true;
        hostname = "relay";
        publicIPv4 = "192.168.1.1";
      };
      services.nginx.virtualHosts.relay = {
        enableACME = false;
        sslCertificate = "${certificate}/cert.pem";
        sslCertificateKey = "${certificate}/key.pem";
      };
      services.postgresql = {
        enable = true;
        ensureDatabases = ["cms" "community" "keycloak"];
        ensureUsers = [
          {
            name = "community";
            ensureDBOwnership = true;
          }
        ];
      };
      terrace.backup = {
        enable = true;
        releaseLock = "/run/terrace-test-release.lock";
        postgresql.databases = ["cms" "community" "keycloak"];
        media = {
          cms = "/var/lib/terrace-media/cms";
          community = "/var/lib/terrace-media/community";
        };
        targets.primary = sftpTarget "primary";
        targets.secondary = sftpTarget "secondary";
      };
      environment.systemPackages = [pkgs.jq pkgs.sqlite];
    };
    target = {...}: {
      # Stands in for a Storage Box: SFTP only, no shell.
      services.openssh = {
        enable = true;
        # Set this in extraConfig so the runtime Include can take precedence.
        settings.KexAlgorithms = null;
        extraConfig = ''
          Include ${kexOverride}
          KexAlgorithms ${hybridKex},${classicalKex}
          Match User restic
            ForceCommand internal-sftp
            AllowTcpForwarding no
            PermitTTY no
        '';
      };
      users.users.restic.isNormalUser = true;
      environment.systemPackages = [pkgs.restic pkgs.jq];
    };
    # The owner's own machine in the restore-without-us drill: no Terrace module, only public tools and the secrets CLI.
    workstation = {...}: {
      users.users.owner.isNormalUser = true;
      environment.pathsToLink = ["/share/postgresql"];
      virtualisation.memorySize = 1536;
      environment.etc."terrace-recovery-tool/terrace-secrets".source = ./production/terrace-secrets;
      environment.etc."terrace-recovery-tool/inventory.json".source = ./production/inventory.json;
      documentation.doc.enable = false;
      environment.systemPackages = [pkgs.age pkgs.openssh pkgs.openssl pkgs.postgresql_18 pkgs.python3 pkgs.restic pkgs.sops pkgs.sqlite pkgs.ssh-to-age];
    };
  };
  testScript = ''
    import json, re, shlex, time

    S = "${secrets}"
    PG = "runuser -u postgres -- psql -X -A -t -d"
    RESTORED_PG = "runuser -u terrace-restore -- psql -X -A -t -U postgres -h {sock} -d {db}"
    DB_TABLES = {
        "cms": ["pages", "media_refs"],
        "community": ["members", "stories"],
        "keycloak": ["user_entity"],
    }
    MEDIA = {"cms": "/var/lib/terrace-media/cms", "community": "/var/lib/terrace-media/community"}
    MARKER_DB = "TERRACE-SYNTHETIC-DB-MARKER"
    MARKER_FILE = "TERRACE-SYNTHETIC-MEDIA-MARKER"

    def sql_sig(machine, db, restore_sock=None, psql=None):
        parts = []
        for table in DB_TABLES[db]:
            q = f"select '{table}:' || count(*) || ':' || coalesce(md5(string_agg(x::text, ',' order by x::text)), 'none') from {table} x"
            if psql:
                cmd = f"{psql} -d {db}"
            elif restore_sock:
                cmd = RESTORED_PG.format(sock=restore_sock, db=db)
            else:
                cmd = f"{PG} {db}"
            parts.append(machine.succeed(f"{cmd} -c \"{q}\"").strip())
        return parts

    def media_sig(machine, directory):
        return machine.succeed(
            f"cd {directory} && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum"
        ).strip()

    def key_sig(machine, base):
        return machine.succeed(
            f"cd {base} && sha256sum noise_private.key derp_server_private.key"
        ).strip()

    def hs_users(machine, db):
        return machine.succeed(f"sqlite3 {db} 'select name from users order by name'").split()

    def signature():
        return {
            "db": {db: sql_sig(source, db) for db in DB_TABLES},
            "media": {n: media_sig(source, p) for n, p in MEDIA.items()},
            "keys": key_sig(source, "/var/lib/headscale"),
            "hs_users": hs_users(source, "/var/lib/headscale/db.sqlite"),
        }

    def restored_signature(dest):
        sock = f"{dest}/pgsock"
        return {
            "db": {db: sql_sig(source, db, sock) for db in DB_TABLES},
            "media": {n: media_sig(source, f"{dest}/files{p}") for n, p in MEDIA.items()},
            "keys": key_sig(source, f"{dest}/files/var/lib/headscale"),
            "hs_users": hs_users(source, f"{dest}/files/var/lib/terrace-backup/dumps/sqlite/headscale.sqlite"),
        }

    def prom(target, metric):
        out = source.succeed("cat /var/lib/terrace-backup/metrics/terrace_backup.prom")
        m = re.search(r"^" + metric + r"\{target=\"" + target + r"\"\} (\S+)$", out, re.M)
        assert m, f"metric {metric} for {target} missing:\n{out}"
        return float(m.group(1))

    def snapshots(target):
        out = source.succeed(f"terrace-backup restic {target} snapshots --json")
        return sorted(json.loads(out), key=lambda s: s["time"])

    def timed_run(unit):
        start = time.time()
        source.succeed(f"systemctl start {unit}")
        return time.time() - start

    start_all()
    t0 = time.time()
    # The target includes postgresql-setup, which creates the ensured roles after the server is up.
    source.wait_for_unit("postgresql.target")
    source.wait_for_unit("headscale.service")
    target.wait_for_unit("sshd.service")
    target.wait_for_open_port(22)

    with subtest("seed synthetic database rows, media files and Headscale state"):
        source.succeed("""runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d cms <<'EOF'
    CREATE TABLE pages (id serial PRIMARY KEY, slug text NOT NULL, body text NOT NULL);
    INSERT INTO pages (slug, body) SELECT 'page-' || g, 'TERRACE-SYNTHETIC-DB-MARKER ' || md5(g::text) FROM generate_series(1, 200) g;
    CREATE TABLE media_refs (id serial PRIMARY KEY, page_id int REFERENCES pages (id), filename text);
    INSERT INTO media_refs (page_id, filename) SELECT g, 'upload-' || g || '.bin' FROM generate_series(1, 40) g;
    EOF""")
        source.succeed("""runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d community <<'EOF'
    SET ROLE community;
    CREATE TABLE members (id serial PRIMARY KEY, handle text NOT NULL);
    INSERT INTO members (handle) SELECT 'synthetic-member-' || g FROM generate_series(1, 50) g;
    CREATE TABLE stories (id serial PRIMARY KEY, member_id int NOT NULL REFERENCES members (id), body text);
    INSERT INTO stories (member_id, body) SELECT 1 + (g % 50), 'synthetic story ' || g FROM generate_series(1, 120) g;
    EOF""")
        source.succeed("""runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d keycloak <<'EOF'
    CREATE TABLE user_entity (id serial PRIMARY KEY, username text NOT NULL);
    INSERT INTO user_entity (username) SELECT 'synthetic-user-' || g FROM generate_series(1, 30) g;
    EOF""")
        for name, path in MEDIA.items():
            source.succeed(f"mkdir -p {path}/nested/deeper")
            for i in range(1, 41 if name == "cms" else 11):
                source.succeed(f"head -c {1000 + i * 977} /dev/urandom > {path}/nested/file-{i}.bin")
            source.succeed(f"echo '{MARKER_FILE} {name}' > {path}/nested/deeper/marker.txt")
        source.succeed("headscale users create seed-user >/dev/null 2>&1")
        source.succeed("test -s /var/lib/headscale/noise_private.key")
        sig_a = signature()

    with subtest("secrets are throwaway, outside the store, and permissions are enforced"):
        source.succeed(f"install -d -m 0700 {S}")
        source.succeed(f"ssh-keygen -q -t ed25519 -N \"\" -f {S}/id_ed25519")
        pub = source.succeed(f"cat {S}/id_ed25519.pub").strip()
        target.succeed(
            "install -d -o restic -g users -m 0700 /home/restic/.ssh"
            f" && echo '{pub}' > /home/restic/.ssh/authorized_keys"
            " && chown restic:users /home/restic/.ssh/authorized_keys && chmod 0600 /home/restic/.ssh/authorized_keys"
        )
        source.succeed(f"ssh-keyscan -t ed25519 target > {S}/known_hosts 2>/dev/null")
        for n in ["primary", "secondary"]:
            source.succeed(f"head -c 32 /dev/urandom | base64 > {S}/{n}-password")
        source.succeed(f"chmod 0400 {S}/id_ed25519 {S}/primary-password {S}/secondary-password")
        # A group/other readable secret must be refused.
        source.succeed(f"chmod 0644 {S}/primary-password")
        out = source.fail("terrace-backup init primary 2>&1")
        assert "must not be accessible by group or others" in out, out
        source.succeed(f"chmod 0400 {S}/primary-password")
        # Without a repository nothing may be reported as backed up.
        source.fail("systemctl start terrace-backup.service")
        source.fail("terrace-backup age")
        assert prom("primary", "terrace_backup_last_run_ok") == 0
        assert prom("primary", "terrace_backup_last_success_timestamp_seconds") == 0
        source.fail("test -e /var/lib/terrace-backup/dumps")
        # A check that runs before init fails, but must not keep a new host red after its first backup.
        source.fail("systemctl start terrace-backup-check.service")
        source.succeed("terrace-backup init primary >/dev/null 2>&1")
        source.succeed("terrace-backup init secondary >/dev/null 2>&1")

    with subtest("strict SFTP refuses a classical-only peer while the default target still works"):
        def check_kex(expected):
            algorithms = target.succeed(
                "set -o pipefail; ${pkgs.openssh}/bin/sshd -T -f /etc/ssh/sshd_config "
                "| awk 'tolower($1) == \"kexalgorithms\" { print $2 }'"
            ).strip()
            assert algorithms == expected, f"unexpected SSH exchange policy {algorithms!r}"

        check_kex("${hybridKex},${classicalKex}")
        try:
            target.succeed("printf '%s\n' 'KexAlgorithms ${classicalKex}' > ${kexOverride}")
            target.succeed("systemctl restart sshd.service")
            target.wait_for_open_port(22)
            check_kex("${classicalKex}")
            source.fail("timeout 15 terrace-backup restic primary snapshots --json 2>&1")
            # restic can exit before it relays ssh's message, so read the server's record.
            # It shows that the client offered only the hybrid exchange.
            target.wait_until_succeeds(
                "journalctl -b -t sshd-session --no-pager "
                "| grep -F 'no matching key exchange method found. Their offer: ${hybridKex},ext-info-c'",
                timeout=15,
            )
            assert snapshots("secondary") == []
        finally:
            target.succeed("rm -f ${kexOverride} && systemctl restart sshd.service")
            target.wait_for_open_port(22)
        check_kex("${hybridKex},${classicalKex}")
        assert snapshots("primary") == []

    with subtest("timers, resource bounds and monitoring units are declared"):
        timers = source.succeed("systemctl list-timers --all --no-legend")
        for t in ["terrace-backup.timer", "terrace-backup-check.timer", "terrace-backup-freshness.timer"]:
            assert t in timers, timers
        for unit in ["terrace-backup.service", "terrace-backup-check.service"]:
            show = lambda p: source.succeed(f"systemctl show {unit} -P {p}").strip()
            assert show("MemoryMax") == str(768 * 1024 * 1024), show("MemoryMax")
            assert show("MemoryHigh") == str(640 * 1024 * 1024), show("MemoryHigh")
            assert show("CPUQuotaPerSecUSec") == "500ms", show("CPUQuotaPerSecUSec")
            assert show("IOWeight") == "20", show("IOWeight")
            assert show("TasksMax") == "256", show("TasksMax")
        assert "OnCalendar=*-*-* 03:15:00" in source.succeed("systemctl cat terrace-backup.timer")

    with subtest("first backup run: both targets succeed, age signal updates"):
        d1 = timed_run("terrace-backup.service")
        ts1 = prom("primary", "terrace_backup_last_success_timestamp_seconds")
        assert ts1 > 0 and prom("secondary", "terrace_backup_last_success_timestamp_seconds") > 0
        assert prom("primary", "terrace_backup_last_run_ok") == 1
        assert prom("primary", "terrace_backup_repository_bytes") > 0
        source.succeed("terrace-backup age")
        source.succeed("systemctl start terrace-backup-freshness.service")
        source.fail("test -e /var/lib/terrace-backup/dumps")  # plaintext staging is removed
        peak = source.succeed("systemctl show terrace-backup.service -P MemoryPeak").strip()
        print(f"first backup run took {d1:.1f}s, cgroup MemoryPeak {peak} bytes")
        snap_a = snapshots("primary")[-1]["id"]
        assert len(snapshots("primary")) == 1 and len(snapshots("secondary")) == 1

    with subtest("age signal moves only on success and flags staleness"):
        time.sleep(2)
        source.fail("TERRACE_BACKUP_MAX_AGE=1 terrace-backup age")
        # An extra run on the same day. The default policy keeps every recent run,
        # so this one must survive the later pruning.
        # Typed by hand it waits, like the unit, for a tool that migrates applications, and holds that lock while it runs.
        source.succeed("systemd-run --quiet --unit=release-step flock /run/terrace-test-release.lock /run/current-system/sw/bin/sleep 600")
        source.wait_until_fails("flock -n /run/terrace-test-release.lock true", timeout=30)
        source.succeed("systemd-run --quiet --unit=hand-backup --property=RemainAfterExit=yes /run/current-system/sw/bin/terrace-backup run primary")
        source.succeed("sleep 5; test ! -e /var/lib/terrace-backup/dumps && test \"$(systemctl show hand-backup.service -p SubState --value)\" = running")
        source.succeed("systemctl stop release-step.service")
        source.succeed("until test -e /var/lib/terrace-backup/dumps; do sleep 0.02; done; ! flock -n /run/terrace-test-release.lock true", timeout=60)
        source.wait_until_succeeds("test \"$(systemctl show hand-backup.service -p SubState --value)\" = exited", timeout=300)
        source.succeed("systemctl stop hand-backup.service && flock -n /run/terrace-test-release.lock true")
        snap_intermediate = snapshots("primary")[-1]["id"]
        # Mutate to state B, then back up again.
        source.succeed("""runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d cms <<'EOF'
    INSERT INTO pages (slug, body) SELECT 'page-b-' || g, 'state-b ' || g FROM generate_series(1, 20) g;
    DELETE FROM media_refs WHERE id > 35;
    EOF""")
        m = MEDIA["cms"]
        source.succeed(f"head -c 4321 /dev/urandom > {m}/nested/new-b.bin && rm {m}/nested/file-3.bin && echo more >> {m}/nested/file-4.bin")
        source.succeed("headscale users create state-b-user >/dev/null 2>&1")
        sig_b = signature()
        timed_run("terrace-backup.service")
        ts2 = prom("primary", "terrace_backup_last_success_timestamp_seconds")
        assert ts2 > ts1, (ts1, ts2)
        snap_b = [s["id"] for s in snapshots("primary")][-1]
        source.succeed("terrace-backup age")

    with subtest("a failing target does not advance its signal and does not block the other"):
        sec_before = prom("secondary", "terrace_backup_last_success_timestamp_seconds")
        pri_before = prom("primary", "terrace_backup_last_success_timestamp_seconds")
        time.sleep(1)
        source.succeed(f"chmod 0644 {S}/secondary-password")
        source.fail("systemctl start terrace-backup.service")
        assert prom("secondary", "terrace_backup_last_success_timestamp_seconds") == sec_before
        assert prom("secondary", "terrace_backup_last_run_ok") == 0
        assert prom("primary", "terrace_backup_last_success_timestamp_seconds") > pri_before
        assert prom("primary", "terrace_backup_last_run_ok") == 1
        source.succeed(f"chmod 0400 {S}/secondary-password")

    with subtest("recent same-day runs are all kept and the repository check passes"):
        d = MEDIA["community"]
        source.succeed("""runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d cms <<'EOF'
    UPDATE pages SET body = 'changed ' || body WHERE id <= 10;
    EOF""")
        source.succeed("""runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d community <<'EOF'
    DELETE FROM stories WHERE id <= 5;
    EOF""")
        source.succeed(f"head -c 999 /dev/urandom > {d}/nested/new-d.bin")
        source.succeed("headscale users create state-d-user >/dev/null 2>&1")
        sig_d = signature()
        assert sig_d != sig_b and sig_b != sig_a
        timed_run("terrace-backup.service")
        primary = [s["id"] for s in snapshots("primary")]
        assert len(primary) == 5 and {snap_a, snap_intermediate, snap_b} <= set(primary), primary
        assert len(snapshots("secondary")) == 3
        source.succeed("systemctl start terrace-backup-check.service")
        assert prom("primary", "terrace_backup_check_last_ok") == 1
        assert prom("secondary", "terrace_backup_check_last_success_timestamp_seconds") > 0

    with subtest("missed, failed and overdue verification all raise the age signal"):
        status = "/var/lib/terrace-backup/status/primary.env"
        source.succeed("terrace-backup age")
        # Overdue: the last passing check is older than the limit.
        out = source.fail("sleep 2; TERRACE_BACKUP_MAX_CHECK_AGE=1 terrace-backup age")
        assert "VERIFICATION OVERDUE" in out, out
        source.succeed(f"cp {status} /root/status.bak")
        # Never checked: the grace period runs from the first successful backup.
        source.succeed(f"sed -i '/^check_last/d' {status}")
        source.succeed("terrace-backup age")
        source.succeed(f"sed -i 's/^backup_first_success=.*/backup_first_success=1000000000/' {status}")
        out = source.fail("terrace-backup age")
        assert "VERIFICATION OVERDUE" in out, out
        source.succeed(f"cp /root/status.bak {status}")
        # A repository that fails its check is reported even while backups are fresh.
        source.succeed(f"chmod 0644 {S}/primary-password")
        source.fail("systemctl start terrace-backup-check.service")
        out = source.fail("terrace-backup age")
        assert "VERIFICATION FAILED" in out, out
        source.fail("systemctl start terrace-backup-freshness.service")
        source.succeed(f"chmod 0400 {S}/primary-password")
        source.succeed("systemctl start terrace-backup-check.service")
        source.succeed("terrace-backup age && systemctl reset-failed && systemctl start terrace-backup-freshness.service")
        # A failed latest run is reported even while an earlier success is recent.
        source.succeed(f"chmod 0644 {S}/secondary-password")
        source.fail("terrace-backup run secondary")
        out = source.fail("terrace-backup age")
        assert "target secondary: LAST RUN FAILED" in out, out
        source.succeed(f"chmod 0400 {S}/secondary-password")
        source.succeed("terrace-backup run secondary && terrace-backup age")

    with subtest("the configured defaults: schedule, retention and recovery targets"):
        script = source.succeed("cat $(command -v terrace-backup)")
        configured = dict(re.findall(r"^(KEEP_[A-Z_]+|MAX_AGE|RESTORE_TARGET)='?(\d+)'?$", script, re.M))
        assert configured == {
            "KEEP_LAST": "3", "KEEP_WITHIN_DAYS": "7", "KEEP_DAILY": "30", "KEEP_WEEKLY": "12", "KEEP_MONTHLY": "12",
            "MAX_AGE": str(26 * 3600), "RESTORE_TARGET": "300",
        }, configured

    with subtest("the retention policy keeps exactly the expected synthetic history"):
        # A separate host name is a separate retention group, so the expected set does
        # not depend on the snapshots the earlier subtests made today.
        # Two years: one a month through 2025, then daily from January to 10 March 2026.
        days = [f"{y}-{m:02d}-15 12:00:00" for y in (2024, 2025) for m in range(1, 13)]
        days += [f"2026-{m:02d}-{d:02d} 12:00:00" for m, last in ((1, 31), (2, 28), (3, 10)) for d in range(1, last + 1)]
        days += ["2026-03-10 13:00:00", "2026-03-10 14:00:00"]
        source.succeed("mkdir -p /root/retention-drill && echo synthetic > /root/retention-drill/file")
        for when in days:
            source.succeed(
                "terrace-backup restic primary backup --quiet --tag terrace --host retention-drill"
                f" --time '{when}' /root/retention-drill"
            )

        def drill():
            found = snapshots("primary")
            return sorted(s["time"][:16].replace("T", " ") for s in found if s["hostname"] == "retention-drill")

        others = sorted(s["id"] for s in snapshots("primary") if s["hostname"] != "retention-drill")
        source.succeed("terrace-backup retention primary")  # preview only
        assert len(drill()) == len(days), drill()
        source.fail("terrace-backup retention primary --delete-everything")
        source.succeed("terrace-backup retention primary --apply")
        expected = sorted(
            # monthly: April to December 2025 and January 2026
            [f"2025-{m:02d}-15 12:00" for m in range(4, 13)]
            + ["2026-01-31 12:00"]
            # weekly: the Sundays before the daily window
            + [f"2026-{d} 12:00" for d in ("01-04", "01-11", "01-18", "01-25", "02-01", "02-08")]
            # daily: the last 30 days
            + [f"2026-02-{d:02d} 12:00" for d in range(9, 29)]
            + [f"2026-03-{d:02d} 12:00" for d in range(1, 11)]
            # recent: every run of the last 7 days, including the same-day ones
            + ["2026-03-10 13:00", "2026-03-10 14:00"]
        )
        assert drill() == expected, drill()
        assert sorted(s["id"] for s in snapshots("primary") if s["hostname"] != "retention-drill") == others
        source.succeed("systemctl start terrace-backup-check.service")

    with subtest("repository is encrypted"):
        # Positive control: the markers exist in the plaintext source.
        source.succeed(f"grep -rqF {MARKER_FILE} {MEDIA['cms']}")
        source.succeed(f"runuser -u postgres -- psql -X -A -t -d cms -c \"select 1 from pages where body like '%{MARKER_DB}%' limit 1\" | grep -qx 1")
        for repo in ["restic-primary", "restic-secondary"]:
            assert int(target.succeed(f"find /home/restic/{repo}/data -type f | wc -l")) > 0
            target.fail(f"grep -rqF TERRACE-SYNTHETIC /home/restic/{repo}")
            target.fail(f"grep -rqaF 'synthetic-member' /home/restic/{repo}")
            target.fail(f"jq . /home/restic/{repo}/config")
            target.fail(f"RESTIC_PASSWORD=wrong restic -r /home/restic/{repo} snapshots")
            target.fail(f"restic -r /home/restic/{repo} snapshots </dev/null")

    with subtest("a damaged dump fails closed, stops the isolated database and protects diagnostics"):
        # Deliberately corrupt a separate tagged snapshot, never a normal backup.
        dumps = "/var/lib/terrace-backup/dumps"
        source.succeed("terrace-backup _stage")
        source.succeed(f"echo invalid-dump > {dumps}/postgresql/broken.dump")
        source.succeed(f"terrace-backup restic primary backup --tag corrupt-restore --quiet {dumps}")
        broken = json.loads(source.succeed("terrace-backup restic primary snapshots --tag corrupt-restore --json"))[0]["id"]
        source.succeed(f"rm -rf {dumps}")
        for flag, dest in [("", "/var/tmp/restore-failed"), ("--keep-running", "/var/tmp/restore-failed-keep")]:
            out = source.fail(f"terrace-backup-restore --target primary --snapshot {broken} --dest {dest} {flag} 2>&1")
            assert "pg_restore failed" in out, out
            source.fail(f"test -e {dest}/pgdata/postmaster.pid")
            for private in ["globals.err", "globals-prepared.sql", "bootstrap-role.json", "restore-broken.err", "reconciliation.txt", "initdb.log"]:
                assert source.succeed(f"stat -c %a {dest}/{private}").strip() == "600"
            assert source.succeed(f"stat -c %a {dest}/files").strip() == "700"
            source.fail(f"runuser -u nobody -- cat {dest}/files{dumps}/postgresql/broken.dump")
        source.fail("pgrep -u terrace-restore postgres")
        assert signature() == sig_d  # failed restore never touches the source

    with subtest("destroy the source data"):
        source.succeed("systemctl stop headscale.service")
        for db in DB_TABLES:
            source.succeed(f"runuser -u postgres -- dropdb --force {db}")
        source.succeed("rm -rf /var/lib/terrace-media /var/lib/headscale/*")
        source.fail("test -e /var/lib/terrace-media")
        assert "cms" not in source.succeed("runuser -u postgres -- psql -X -A -t -l")
        # Source is gone: another backup run must fail loudly rather than record success.
        ts_before = prom("primary", "terrace_backup_last_success_timestamp_seconds")
        source.fail("systemctl start terrace-backup.service")
        assert prom("primary", "terrace_backup_last_success_timestamp_seconds") == ts_before

    with subtest("restore a chosen older snapshot into an isolated directory and database"):
        source.fail("terrace-backup-restore --target primary --snapshot x --dest /var/lib/terrace-media/restore")
        source.fail("terrace-backup-restore --target primary --snapshot x --dest /var/lib/headscale")
        dest = "/var/tmp/restore-b"
        t1 = time.time()
        out = source.succeed(f"terrace-backup-restore --target primary --snapshot {snap_b} --dest {dest} --keep-running 2>&1")
        restore_seconds = time.time() - t1
        assert "RECONCILIATION OK" in out, out
        assert "within the 300s target" in out and restore_seconds < 300, out
        assert source.succeed(f"stat -c %a {dest}/files").strip() == "700"
        source.fail(f"runuser -u nobody -- cat {dest}/files{MEDIA['cms']}/nested/file-4.bin")
        # Row counts, relationships and ownership survive; this is state B, not the later state D.
        sig_restored = restored_signature(dest)
        assert sig_restored == sig_b, (sig_restored, sig_b)
        assert sig_restored != sig_d
        sock = f"{dest}/pgsock"
        q = lambda db, sql: source.succeed(RESTORED_PG.format(sock=sock, db=db) + f" -c \"{sql}\"").strip()
        assert q("community", "select pg_get_userbyid(datdba) from pg_database where datname = 'community'") == "community"
        assert q("community", "select count(*) from stories s left join members m on m.id = s.member_id where m.id is null") == "0"
        assert int(q("community", "select count(*) from pg_constraint where contype = 'f'")) >= 1
        assert "state-b-user" in hs_users(source, f"{dest}/files/var/lib/terrace-backup/dumps/sqlite/headscale.sqlite")
        # Isolation: no TCP listener, source cluster untouched.
        assert source.succeed(f"sed -n 6p {dest}/pgdata/postmaster.pid").strip() == ""
        assert "cms" not in source.succeed("runuser -u postgres -- psql -X -A -t -l")
        print(f"isolated restore of snapshot B took {restore_seconds:.1f}s")

    with subtest("reconciliation detects tampering"):
        victim = f"{dest}/files{MEDIA['cms']}/nested/file-4.bin"
        source.succeed(f"echo x >> {victim}")
        out = source.fail(f"terrace-backup-restore --verify-only {dest} 2>&1")
        assert "sha256 mismatch" in out, out
        source.succeed(f"truncate -s -2 {victim}")
        source.succeed(f"terrace-backup-restore --verify-only {dest}")
        source.succeed(RESTORED_PG.format(sock=sock, db="keycloak") + " -c \"delete from user_entity where id = 1\"")
        out = source.fail(f"terrace-backup-restore --verify-only {dest} 2>&1")
        assert "row counts differ" in out, out
        source.succeed(f"terrace-backup-restore --stop {dest}")

    with subtest("restore the latest snapshot from the secondary target"):
        dest2 = "/var/tmp/restore-d"
        out = source.succeed(f"terrace-backup-restore --target secondary --dest {dest2} --keep-running 2>&1")
        assert "RECONCILIATION OK" in out, out
        assert restored_signature(dest2) == sig_d
        source.succeed(f"terrace-backup-restore --stop {dest2}")

    with subtest("a successful restore stops its database by default"):
        dest3 = "/var/tmp/restore-auto-stop"
        out = source.succeed(f"terrace-backup-restore --target secondary --dest {dest3} 2>&1")
        assert "RECONCILIATION OK" in out, out
        source.fail(f"test -e {dest3}/pgdata/postmaster.pid")
        source.fail("pgrep -u terrace-restore postgres")
        print(f"total test time {time.time() - t0:.1f}s")

    # docs/owner-recovery.md, "Get the data back without us", step by step with a synthetic owner.
    H = "/home/owner"
    TOOL = "python3 /etc/terrace-recovery-tool/terrace-secrets"

    def owner(command, key=f"{H}/escrow.age", succeed=True):
        script = (
            f"export TERRACE_SECRETS_STORE={H}/store TERRACE_SECRETS_INVENTORY=/etc/terrace-recovery-tool/inventory.json"
            f" SOPS_AGE_KEY_FILE={key}; if test -f {H}/store/escrow.recipient; then"
            f" export TERRACE_ESCROW_RECIPIENT=$(cat {H}/store/escrow.recipient); fi; {command}"
        )
        run = workstation.succeed if succeed else workstation.fail
        return run(f"runuser -u owner -- bash -euc {shlex.quote(script)} 2>&1")

    with subtest("the owner's store holds credentials for the repository"):
        owner(f"{TOOL} escrow create {H}/escrow.age")
        owner(f"{TOOL} host create app --role app --stage /dev/shm/stage && {TOOL} generate app && rm -rf /dev/shm/stage")
        owner(f"{TOOL} recovery-export app /dev/shm/enrol")
        password = workstation.succeed("cat /dev/shm/enrol/primary-password").strip()
        public = workstation.succeed("ssh-keygen -y -f /dev/shm/enrol/primary-sftp-key").strip()
        workstation.succeed("rm -rf /dev/shm/enrol")
        # Stands for the deployment: the store's password and SFTP key open the repository the host backs up to.
        source.succeed(f"umask 077; printf '%s\\n' {shlex.quote(password)} > /root/store-password")
        source.succeed("terrace-backup restic primary key add --new-password-file /root/store-password && rm /root/store-password")
        target.succeed(f"echo {shlex.quote(public)} >> /home/restic/.ssh/authorized_keys")
        # The recovery sheet's pinned host key line.
        sheet = source.succeed(f"cat {S}/known_hosts").strip()

    with subtest("restore without the maintainers: store, escrow key and recovery sheet only"):
        source.shutdown()
        R = "/dev/shm/terrace-recovery"
        out_dir = f"{H}/restored"
        owner(f"age-keygen -pq=false -o {H}/stranger.age")
        owner(f"{TOOL} recovery-export app /dev/shm/intruder", key=f"{H}/stranger.age", succeed=False)
        workstation.fail("test -e /dev/shm/intruder")
        owner(f"chmod 700 {H}/store && {TOOL} recovery-export app {R}")
        owner(f"printf '%s\\n' {shlex.quote(sheet)} > {H}/known_hosts")
        ssh_args = f"-i {R}/primary-sftp-key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile={H}/known_hosts"
        restic = f"restic -r sftp:restic@target:restic-primary --password-file {R}/primary-password -o sftp.args={shlex.quote(ssh_args)}"
        owner(f"{restic} snapshots")
        owner(f"{restic} restore latest --tag terrace --target {out_dir}")

        D = f"{out_dir}/var/lib/terrace-backup/dumps"
        W = f"{H}/pgwork"
        psql = f"psql -h {W} -U postgres"
        owner(f"mkdir -m 700 {W} && initdb -D {W}/pg -U postgres --auth=trust --no-locale -E UTF8 >/dev/null")
        owner(f"pg_ctl -D {W}/pg -o \"-k {W} -c listen_addresses=\" -l {W}/pg.log start >/dev/null")
        owner(f"{psql} -d postgres -f {D}/postgresql/globals.sql")
        owner(f"for f in {D}/postgresql/*.dump; do pg_restore --create --exit-on-error -h {W} -U postgres -d postgres $f; done")
        owner(f'cd {D} && for m in manifests/*.sha256; do test -s $m || continue; (cd {out_dir}"$(cat ''${{m%.sha256}}.root)" && sha256sum --quiet -c {D}/$m); done')

        restored_psql = f"runuser -u owner -- {psql} -X -A -t"
        assert {db: sql_sig(workstation, db, psql=restored_psql) for db in DB_TABLES} == sig_d["db"]
        assert {n: media_sig(workstation, f"{out_dir}{path}") for n, path in MEDIA.items()} == sig_d["media"]
        assert hs_users(workstation, f"{D}/sqlite/headscale.sqlite") == sig_d["hs_users"]
        owner(f"pg_ctl -D {W}/pg stop >/dev/null && rm -rf {R}")
  '';
}
