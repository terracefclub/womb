# Upgrade from the previous published release to the Nix source image and back.
# The releases differ by a schema migration (EmbedSignature), so the rollback
# restores the pre-upgrade data from an encrypted off-site copy. Used by
# ../documenso-functional-test.nix on synthetic data only.
{pkgs}: let
  secrets = "/var/lib/documenso-backup-test";
in {
  offsite = {...}: {
    # Stands in for a Storage Box: SFTP only, no shell.
    services.openssh = {
      enable = true;
      extraConfig = ''
        Match User restic
          ForceCommand internal-sftp
          AllowTcpForwarding no
          PermitTTY no
      '';
    };
    users.users.restic.isNormalUser = true;
  };
  documents = {
    # Test nodes disable switching by default.
    system.switch.enable = true;
    terrace.documenso.upstreamPin = ./image-previous.json;
    # A timer that fires before the first backup leaves a failed unit, and
    # switch-to-configuration then exits non-zero.
    systemd.timers = pkgs.lib.genAttrs ["terrace-backup" "terrace-backup-check" "terrace-backup-freshness"] (_: {wantedBy = pkgs.lib.mkForce [];});
    # Two images and an isolated restore share the guest disk.
    virtualisation.diskSize = pkgs.lib.mkForce 16384;
    specialisation.source.configuration.terrace.documenso.runtime = "source";
    terrace.backup = {
      enable = true;
      targets.primary = {
        enable = true;
        repository = "sftp:restic@offsite:restic-documenso";
        passwordFile = "${secrets}/password";
        sftp = {
          identityFile = "${secrets}/id_ed25519";
          knownHostsFile = "${secrets}/known_hosts";
        };
      };
    };
  };
  # Python, defined at the top level of the test script.
  script = ''
    BACKUP = "${secrets}"
    PG = "runuser -u postgres -- psql -w -XAt -v ON_ERROR_STOP=1 -d postgres -c "
    RESTORED = "/var/tmp/documenso-offsite-restore"

    def database_fixture():
        return sql("""SELECT md5(jsonb_build_array(
            (SELECT jsonb_agg(row_to_json(u) ORDER BY id) FROM "User" u),
            (SELECT jsonb_agg(row_to_json(e) ORDER BY id) FROM "Envelope" e),
            (SELECT jsonb_agg(row_to_json(m) ORDER BY id) FROM _prisma_migrations m))::text)""")

    def accounts_and_documents():
        return sql("""SELECT md5(jsonb_build_array(
            (SELECT jsonb_agg(row_to_json(u) ORDER BY id) FROM "User" u),
            (SELECT jsonb_agg(row_to_json(e) ORDER BY id) FROM "Envelope" e))::text)""")

    # The migration that 2.21.1 adds.
    def new_schema():
        return sql("SELECT to_regclass('\"EmbedSignature\"') IS NOT NULL")

    def running_image():
        return documents.succeed("podman inspect --format '{{.Image}}' terrace-documenso", timeout=10).strip().removeprefix("sha256:")

    def switch_runtime(system, identity):
        documents.succeed(system + "/bin/switch-to-configuration test 2>&1", timeout=600)
        documents.succeed("systemctl restart terrace-documenso-image.service", timeout=300)
        documents.succeed("systemctl restart terrace-documenso-migrate.service", timeout=240)
        documents.succeed("systemctl restart terrace-documenso-bootstrap.service", timeout=240)
        for marker in ("migrated-image", "bootstrapped-image"):
            assert documents.succeed("head -n1 /var/lib/terrace-documenso/" + marker).strip() == identity

    def prepare_offsite():
        offsite.wait_for_unit("sshd.service")
        documents.succeed(f"install -d -m 0700 {BACKUP}")
        documents.succeed(f"ssh-keygen -q -t ed25519 -N \"\" -f {BACKUP}/id_ed25519")
        public = documents.succeed(f"cat {BACKUP}/id_ed25519.pub").strip()
        offsite.succeed(
            "install -d -o restic -g users -m 0700 /home/restic/.ssh"
            f" && echo '{public}' > /home/restic/.ssh/authorized_keys"
            " && chown restic:users /home/restic/.ssh/authorized_keys && chmod 0600 /home/restic/.ssh/authorized_keys"
        )
        documents.wait_until_succeeds(f"ssh-keyscan -t ed25519 offsite > {BACKUP}/known_hosts 2>/dev/null && test -s {BACKUP}/known_hosts", timeout=60)
        documents.succeed(f"umask 0377 && head -c 32 /dev/urandom | base64 > {BACKUP}/password && chmod 0400 {BACKUP}/id_ed25519")
        documents.succeed("terrace-backup init primary >/dev/null 2>&1", timeout=120)

    # The browser's one-shot "disabled" phase already ran; the account stays off.
    def assert_offboarded():
        assert sql('SELECT count(*) FROM "User" WHERE email=\'local-alumni@terrace.invalid\' AND disabled') == "1"
        assert sql('SELECT count(*) FROM "Session" WHERE "userId"=(SELECT id FROM "User" WHERE email=\'local-alumni@terrace.invalid\')') == "0"

    def upgrade_and_rollback():
        documents.succeed("systemctl start keycloak.service", timeout=300)
        documents.wait_until_succeeds(CURL + "--fail --silent --max-time 5 https://identity.terrace.invalid/realms/terrace/.well-known/openid-configuration >/dev/null", timeout=120)
        published_image = running_image()
        assert new_schema() == "f"
        with subtest("encrypted off-site copy of the published-image data"):
            stop()
            prepare_offsite()
            documents.succeed("systemctl start terrace-backup.service", timeout=300)
            before = database_fixture()
            data = accounts_and_documents()
        with subtest("upgrade the published image to the Nix source image"):
            switch_runtime("/run/current-system/specialisation/source", "nix:" + UPGRADE_ARCHIVE)
            assert new_schema() == "t"
            assert database_fixture() != before
            assert accounts_and_documents() == data
            start()
            assert running_image() != published_image
            browser("verify")
            browser("denied")
            assert_offboarded()
            stop()
        with subtest("roll back to the published image from the off-site copy"):
            documents.succeed(f"terrace-backup-restore --target primary --dest {RESTORED} >/dev/null 2>&1", timeout=300)
            documents.succeed(f"grep -qx 'RECONCILIATION OK' {RESTORED}/reconciliation.txt")
            dump = f"{RESTORED}/files/var/lib/terrace-backup/dumps/postgresql/terrace_documenso.dump"
            documents.succeed(f"test -s {dump}")
            documents.succeed("systemctl stop terrace-documenso-bootstrap.service terrace-documenso-migrate.service terrace-documenso-database.service", timeout=90)
            documents.succeed(PG + shlex.quote("ALTER DATABASE terrace_documenso RENAME TO terrace_documenso_upgraded"))
            documents.succeed(f"cat {dump} | runuser -u postgres -- pg_restore -w -e --create -d postgres >/dev/null 2>&1", timeout=120)
            switch_runtime("/run/booted-system", PREVIOUS_DIGEST)
            assert new_schema() == "f"
            assert database_fixture() == before
            start()
            assert running_image() == published_image
            browser("verify")
            browser("denied")
            assert_offboarded()
  '';
}
