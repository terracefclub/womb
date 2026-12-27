{
  pkgs,
  contract,
  sourceCandidate ? null,
  # The source candidate to upgrade to from the published image and roll back from.
  upgradeTo ? null,
}: let
  withCandidate = pkgs.lib.optionalString (sourceCandidate != null);
  withUpgrade = pkgs.lib.optionalString (upgradeTo != null);
  upgrade = import ./documenso/upgrade-phase.nix {inherit pkgs;};
  directory = "/var/lib/terrace-gateway-test";
  inputs = "/var/lib/terrace-documenso-inputs";
  fixture = import ./documenso/fixture-package.nix {inherit pkgs contract;};
  # Synthetic, with a random build-time key. Clients reference this store path (curl
  # --cacert, SSL_CERT_FILE, NODE_EXTRA_CA_CERTS, the browser's NSS database) and nothing
  # cached copies it (no security.pki). Documenso's identityCaFile is the copy the input
  # service makes at boot in this run (../test-trust.nix).
  certificate = pkgs.runCommand "terrace-documenso-functional-proof-certificate" {nativeBuildInputs = [pkgs.openssl];} ''
    mkdir -p $out
    openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes \
      -keyout $out/key.pem -out $out/cert.pem -subj '/CN=documents.terrace.invalid' \
      -addext 'subjectAltName=DNS:documents.terrace.invalid,DNS:identity.terrace.invalid' 2>/dev/null
  '';
in {
  name =
    if upgradeTo != null
    then "terrace-documenso-upgrade"
    else if sourceCandidate == null
    then "terrace-documenso-functional"
    else "terrace-documenso-source-functional";
  nodes = {
    ${
      if upgradeTo == null
      then null
      else "offsite"
    } =
      upgrade.offsite;
    documents = {lib, ...}: {
      imports = [./documenso.nix ./identity.nix ./documenso/mailpit-test.nix] ++ lib.optional (upgradeTo != null) upgrade.documents;
      virtualisation = {
        memorySize = 6144;
        cores = 2;
        diskSize = 12288;
      };
      virtualisation.qemu.options = lib.optionals (sourceCandidate != null) [
        "-fw_cfg"
        "name=opt/terrace-documenso-restore,string=synthetic-documenso-restore-v1"
      ];
      boot.kernelModules = lib.optional (sourceCandidate != null) "qemu_fw_cfg";
      environment.etc."documenso-source-restore.py" = lib.mkIf (sourceCandidate != null) {
        source = ./documenso/source/restore.py;
      };
      networking.hosts."127.0.0.1" = ["documents.terrace.invalid" "identity.terrace.invalid"];
      terrace.documenso = {
        enable = true;
        runtime = lib.mkIf (sourceCandidate != null) "source";
        enableSigning = true;
        hostname = "documents.terrace.invalid";
        identityHostname = "identity.terrace.invalid";
        certificateFile = "${directory}/cert.pem";
        certificateKeyFile = "${directory}/key.pem";
        identityCaFile = "${directory}/cert.pem";
      };
      terrace.identity = {
        enable = true;
        hostname = "identity.terrace.invalid";
        realmFile = "${directory}/terrace-realm.json";
        databasePasswordFile = "${directory}/db-password";
        certificateFile = "${directory}/cert.pem";
        certificateKeyFile = "${directory}/key.pem";
      };
      # Test-only bootstrap exists only on the private interface and is removed
      # after enrolling synthetic people; production input remains user-free.
      systemd.services.keycloak.serviceConfig.EnvironmentFile = "${directory}/keycloak.env";
      systemd.services.terrace-documenso.wantedBy = lib.mkForce [];
      # Test-only bounded private errors; the runtime module keeps logging off.
      virtualisation.oci-containers.containers.terrace-documenso = {
        log-driver = lib.mkForce "k8s-file";
        extraOptions = lib.mkAfter [
          "--log-opt=path=/var/lib/documenso-test-evidence/app.log"
          "--log-opt=max-size=4194304"
        ];
      };
      systemd.services.documenso-functional-inputs = {
        path = [pkgs.openssl];
        requiredBy = ["terrace-documenso-inputs.service" "keycloak.service" "keycloakPostgreSQLInit.service" "nginx.service"];
        before = ["terrace-documenso-inputs.service" "keycloak.service" "keycloakPostgreSQLInit.service" "nginx.service"];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          UMask = "0077";
          StandardOutput = "null";
          StandardError = "null";
        };
        script = ''
          ${pkgs.bun}/bin/bun ${fixture}/functional-fixture.ts
          install -d -m 0700 /var/lib/documenso-test-evidence
          install -m 0600 /dev/null /var/lib/documenso-test-evidence/app.log
          cp ${certificate}/{cert,key}.pem ${directory}/
          chmod 0400 ${directory}/{cert,key}.pem
        '';
      };
      documentation.doc.enable = false;
      environment.systemPackages = [pkgs.curl pkgs.jq pkgs.python3 pkgs.postgresql_18];
      environment.etc."gateway-protocol.py".source = ./website-gateway/protocol.py;
      environment.etc."documenso-recovery.py".source = ./documenso/recovery-auth-test.py;
      environment.etc."documenso-signing-proof.py".source = ./documenso/signing-proof.py;
      environment.etc."documenso-smtp-probe.cjs".source = ./documenso/smtp-probe.cjs;
    };
    client = {nodes, ...}: {
      virtualisation = {
        memorySize = 2048;
        cores = 1;
      };
      networking.hosts.${nodes.documents.networking.primaryIPAddress} = ["documents.terrace.invalid" "identity.terrace.invalid"];
      documentation.doc.enable = false;
      environment.systemPackages = [pkgs.curl pkgs.netcat-openbsd pkgs.nssTools pkgs.openssl (pkgs.python3.withPackages (ps: [ps.playwright]))];
      environment.variables.TERRACE_BROWSER_BINARY = "${pkgs.chromium}/bin/chromium";
      environment.etc."documenso-functional-browser.py".source = ./documenso/functional-browser.py;
      environment.etc."documenso-signing-proof.py".source = ./documenso/signing-proof.py;
    };
  };
  testScript = ''
    ${withUpgrade "UPGRADE_ARCHIVE = ${builtins.toJSON (toString upgradeTo.imageFile)}"}
    ${withUpgrade "PREVIOUS_DIGEST = ${builtins.toJSON (builtins.fromJSON (builtins.readFile ./documenso/image-previous.json)).imageDigest}"}
    ${import ./test-trust.nix {inherit pkgs;}}
    import shlex, tempfile
    from pathlib import Path
    CA = "${certificate}/cert.pem"
    CURL = "curl --cacert " + CA + " "
    ${withCandidate ''
      import json, re
      SOURCE_IMAGE = ${builtins.toJSON sourceCandidate.image}
      SOURCE_ARCHIVE = ${builtins.toJSON (toString sourceCandidate.imageFile)}
    ''}
    start_all()
    documents.wait_for_unit("keycloak.service", timeout=300)
    documents.wait_for_unit("nginx.service")
    client.wait_for_unit("multi-user.target")
    trust_consistent(client, CA, "documents.terrace.invalid:443", ["documents.terrace.invalid", "identity.terrace.invalid"], "client")
    trust_consistent(documents, CA, "127.0.0.1:443", ["documents.terrace.invalid", "identity.terrace.invalid"], "documents")
    trust_consistent(documents, "${directory}/cert.pem", "127.0.0.1:443", ["identity.terrace.invalid"], "Documenso run-time copy")
    def sql(query):
        return documents.succeed("runuser -u postgres -- psql -w -XAt -d terrace_documenso -c " + shlex.quote(query) + " 2>/dev/null", timeout=10).strip()
    def server_failure_evidence():
        try:
            for state in ["PENDING", "PROCESSING", "COMPLETED", "FAILED"]:
                count = sql(f"SELECT count(*) FROM \"BackgroundJob\" WHERE \"jobId\"='send.signing.requested.email' AND status='{state}'")
                assert count.isascii() and count.isdigit() and len(count) <= 10
                print("Synthetic signing-email job " + state + " count:", int(count))
            for task in ["send-signing-email", "update-recipient"]:
                for state in ["PENDING", "COMPLETED", "FAILED"]:
                    count = sql(f"SELECT count(*) FROM \"BackgroundJobTask\" WHERE name='{task}' AND status='{state}' AND \"jobId\" IN (SELECT id FROM \"BackgroundJob\" WHERE \"jobId\"='send.signing.requested.email')")
                    assert count.isascii() and count.isdigit() and len(count) <= 10
                    print("Synthetic signing-email task " + task + " " + state + " count:", int(count))
            assert documents.succeed("python /etc/documenso-signing-proof.py evidence", timeout=10).strip() == "Private bounded signing runtime evidence retained."
            assert not str(documents.shared_dir).startswith("/nix/store/")
            private = Path(documents.shared_dir) / "documenso-server-failure"
            private.mkdir(mode=0o700)
            documents.succeed("cp --preserve=mode /var/lib/documenso-test-evidence/runtime-copy.log /tmp/shared/" + private.name + "/runtime-copy.log", timeout=10)
            artifact = private / "runtime-copy.log"
            assert artifact.is_file() and not artifact.is_symlink() and artifact.stat().st_mode & 0o777 == 0o600
            assert artifact.stat().st_size <= 4 * 1024 * 1024
            print("Private bounded signing runtime log exported; contents suppressed.")
        except Exception:
            print("Private signing server evidence unavailable; original failure preserved.")
    ${withCandidate ''
      def check_source_image_loaded():
          archive = shlex.quote(SOURCE_ARCHIVE)
          manifest = json.loads(documents.succeed(f"tar -xOf {archive} manifest.json", timeout=60))
          assert len(manifest) == 1 and manifest[0]["RepoTags"] == [SOURCE_IMAGE]
          config_name = manifest[0]["Config"]
          assert re.fullmatch(r"[0-9a-f]{64}\.json", config_name)
          source_config_hash = config_name.removesuffix(".json")
          actual_hash = documents.succeed(
              f"set -o pipefail; tar -xOf {archive} {shlex.quote(config_name)} | sha256sum", timeout=60
          ).split()[0]
          assert actual_hash == source_config_hash
          loaded_id = documents.succeed(
              "podman image inspect --format '{{.Id}}' " + shlex.quote(SOURCE_IMAGE), timeout=10
          ).strip()
          assert loaded_id.removeprefix("sha256:") == source_config_hash
          return source_config_hash

      def check_running_image(source_config_hash):
          running_id = documents.succeed(
              "podman inspect --format '{{.Image}}' terrace-documenso", timeout=10
          ).strip()
          assert running_id.removeprefix("sha256:") == source_config_hash

      def load_source_image():
          documents.succeed("systemctl start terrace-documenso-image.service", timeout=240)
          return check_source_image_loaded()

      def check_source_markers():
          expected_marker = "nix:" + SOURCE_ARCHIVE
          for marker in ("migrated-image", "bootstrapped-image"):
              identity = documents.succeed("head -n1 /var/lib/terrace-documenso/" + marker).strip()
              assert identity == expected_marker

      def restore_source_database():
          with subtest("fresh restore of the signed candidate database"):
              documents.succeed(
                  "systemctl stop terrace-identity-health.timer terrace-identity-health.service keycloak.service "
                  "terrace-documenso-bootstrap.service terrace-documenso-migrate.service terrace-documenso-database.service",
                  timeout=90,
              )
              assert documents.succeed("python /etc/documenso-source-restore.py", timeout=270).strip() == "Fresh synthetic Documenso database restore passed."

      def check_source_restarted_identity():
          with subtest("installed identity readiness check recovers after restart"):
              documents.succeed("systemctl start terrace-identity-health.timer", timeout=10)
              documents.succeed("systemctl is-active --quiet terrace-identity-health.timer", timeout=10)
              documents.wait_until_succeeds(CURL + "--fail --silent --max-time 5 https://identity.terrace.invalid/realms/terrace/.well-known/openid-configuration >/dev/null", timeout=90)
              assert documents.succeed("systemctl show terrace-identity-health.service -p LoadState --value", timeout=10).strip() == "loaded"
              documents.succeed("systemctl start terrace-identity-health.service", timeout=15)
              assert documents.succeed("systemctl show terrace-identity-health.service -p Result --value", timeout=10).strip() == "success"
    ''}

    def start():
        documents.succeed("systemctl reset-failed terrace-documenso.service && systemctl start terrace-documenso.service", timeout=180)
        ${withCandidate "check_running_image(source_config_hash)"}
        documents.wait_until_succeeds("curl --fail --silent --max-time 5 http://127.0.0.1:13050/api/health | jq -e '.checks.database.status == \"ok\"' >/dev/null", timeout=90)
    def stop():
        documents.succeed("systemctl stop terrace-documenso.service")
        assert documents.succeed("systemctl show terrace-documenso.service -p ExecMainStatus --value").strip() in ["0", "143"]
        assert documents.succeed("systemctl show terrace-documenso.service -p ActiveState --value").strip() == "inactive"
    def browser(phase):
        # A budget for the whole phase; each browser step keeps its own 45 s limit.
        # "create" takes about 90 s on a fast host and 235 s on an I/O-loaded one.
        try:
            assert client.succeed("SSL_CERT_FILE=" + CA + " NODE_EXTRA_CA_CERTS=" + CA + " python /etc/documenso-functional-browser.py " + phase + (" --signing" if phase in ["create", "verify"] else ""), timeout=600).strip() == "Documenso functional browser phase " + phase + " passed."
        except Exception:
            try:
                for label, query in [("all team rows", 'SELECT count(*) FROM "Team"'), ("expected team rows", 'SELECT count(*) FROM "Team" WHERE url=\'rehearsal-team\' ')]:
                    count = sql(query)
                    assert count.isdigit()
                    print("Synthetic Documenso " + label + ": " + count)
                # --keep-failed retains this temporary build directory. Never use
                # copy_from_vm, which writes into the publicly substitutable $out.
                assert not str(client.shared_dir).startswith("/nix/store/")
                private = Path(client.shared_dir) / ("documenso-failure-" + phase)
                private.mkdir(mode=0o700)
                for name in ["failure-" + phase + "-labels.json", "failure-" + phase + ".png", "signed.pdf", "signing.crt"]:
                    client.execute("test ! -f /root/documenso-functional/" + name + " || (cp /root/documenso-functional/" + name + " /tmp/shared/" + private.name + "/ && chmod 0600 /tmp/shared/" + private.name + "/" + name + ")", timeout=10)
                artifacts = list(private.iterdir())
                assert all(path.is_file() and path.stat().st_mode & 0o777 == 0o600 for path in artifacts)
                if artifacts:
                    print("Private Documenso failure artifacts retained in failed-build shared directory; content suppressed.")
                else:
                    print("Private Documenso failure artifacts unavailable; no raw diagnostics emitted.")
            except Exception:
                print("Private Documenso failure evidence unavailable; original failure preserved.")
            raise
    with subtest("reviewed user-free realm, explicit provisioning and real HTTPS"):
        documents.succeed("SSL_CERT_FILE=" + CA + " python /etc/gateway-protocol.py seed", timeout=120)
        assert documents.succeed("runuser -u postgres -- psql -XAt -d keycloak -c \"select count(*) from user_entity where username='gateway-fixture-bootstrap'\" 2>/dev/null").strip() == "0"
        assert documents.succeed("runuser -u postgres -- psql -XAt -d keycloak -c \"select count(*) from user_entity where email='recovery@terrace.invalid'\" 2>/dev/null").strip() == "0"
        documents.succeed("chmod 0600 ${directory}/keycloak.env && truncate -s 0 ${directory}/keycloak.env && chmod 0400 ${directory}/keycloak.env")
        ${withCandidate "source_config_hash = load_source_image()"}
        documents.succeed("systemctl start terrace-documenso-migrate.service && systemctl start terrace-documenso-bootstrap.service", timeout=240)
        ${withCandidate "check_source_markers()"}
        start()
        assert documents.succeed("podman network inspect podman | jq -er '.[0].subnets[0].gateway'").strip() == "10.88.0.1"
        documents.succeed("systemctl start documenso-test-mailpit.service")
        documents.wait_until_succeeds("curl --fail --silent --max-time 2 http://127.0.0.1:8025/api/v1/info >/dev/null", timeout=15)
        try:
            assert documents.succeed("podman exec --interactive terrace-documenso node - </etc/documenso-smtp-probe.cjs", timeout=12).strip() == "Native container SMTP alias, protocol and image mailer verified without sending mail."
        except Exception:
            server_failure_evidence()
            raise
        assert sql('SELECT count(*) FROM "User" WHERE source=\'terrace-approved-bootstrap-v1\' ') == "4"
        client.succeed("install -d -m 0700 /root/documenso-functional /root/.pki/nssdb && certutil -N -d sql:/root/.pki/nssdb --empty-password && certutil -A -d sql:/root/.pki/nssdb -n TerraceDocumensoTest -t 'C,,' -i ${certificate}/cert.pem")
        assert not str(documents.shared_dir).startswith("/nix/store/")
        with tempfile.TemporaryDirectory(prefix="documenso-private-", dir=documents.shared_dir) as private:
            name = private.rsplit("/", 1)[-1]
            documents.succeed(f"cp ${directory}/documenso-browser.json /tmp/shared/{name}/credentials.json")
            client.succeed(f"cp /tmp/shared/{name}/credentials.json /root/documenso-functional/credentials.json")
            documents.succeed(f"cp --preserve=mode ${inputs}/signing.crt /tmp/shared/{name}/signing.crt")
            client.succeed(f"cp --preserve=mode /tmp/shared/{name}/signing.crt /root/documenso-functional/signing.crt")
        client.fail("nc -z -w 2 documents 1025")
        client.fail("nc -z -w 2 documents 8025")
    with subtest("real approved and denied OIDC, encrypted data and native unsigned PDF"):
        browser("create")
        try:
            assert documents.succeed("python /etc/documenso-signing-proof.py mail", timeout=90).strip() == "Synthetic signing request captured in the local mail sink."
            documents.wait_until_succeeds("runuser -u postgres -- psql -w -XAt -d terrace_documenso -c \"SELECT count(*) FROM \\\"BackgroundJob\\\" WHERE \\\"jobId\\\"='send.signing.requested.email' AND status='COMPLETED'\" 2>/dev/null | grep -qx 1", timeout=10)
            assert sql('SELECT count(*) FROM "BackgroundJob" WHERE "jobId"=\'send.signing.requested.email\' ') == "1"
        except Exception:
            server_failure_evidence()
            raise
        with tempfile.TemporaryDirectory(prefix="documenso-recipient-", dir=documents.shared_dir) as private:
            name = private.rsplit("/", 1)[-1]
            documents.succeed(f"cp --preserve=mode /var/lib/terrace-documenso-mail-test/recipient.json /tmp/shared/{name}/recipient.json")
            client.succeed(f"cp --preserve=mode /tmp/shared/{name}/recipient.json /root/documenso-functional/recipient.json")
        browser("sign")
        assert sql('SELECT count(*) FROM "Envelope" WHERE status=\'COMPLETED\' ') == "1"
        assert sql('SELECT count(*) FROM "User" WHERE email IN (\'local-unapproved@terrace.invalid\',\'local-editorial-editor@terrace.invalid\')') == "0"
        assert sql('SELECT count(*) FROM "User" WHERE "twoFactorEnabled" AND length("twoFactorSecret") > 80 AND length("twoFactorBackupCodes") > 80') == "1"
        before = sql('SELECT md5(string_agg(row_to_json(u)::text,\'\' ORDER BY id)) FROM "User" u')
        stop()
        ${withCandidate "restore_source_database()"}
        documents.succeed("systemctl stop keycloak.service && systemctl restart postgresql.service && systemctl start keycloak.service && systemctl start terrace-documenso-bootstrap.service", timeout=300)
        ${withCandidate "check_source_restarted_identity()"}
        assert documents.succeed("runuser -u postgres -- psql -XAt -d keycloak -c \"select count(*) from user_entity where username='gateway-fixture-bootstrap'\" 2>/dev/null").strip() == "0"
        assert sql('SELECT md5(string_agg(row_to_json(u)::text,\'\' ORDER BY id)) FROM "User" u') == before
        start()
        browser("verify")
    with subtest("scoped offboarding rejects live session and fresh OIDC"):
        stop()
        documents.succeed("jq '.approvedUsers |= map(select(.email != \"local-alumni@terrace.invalid\"))' ${inputs}/secrets.json 2>/dev/null >${inputs}/next.json && chmod 0400 ${inputs}/next.json && mv ${inputs}/next.json ${inputs}/secrets.json && systemctl restart terrace-documenso-inputs.service && systemctl start terrace-documenso-bootstrap.service", timeout=180)
        assert sql('SELECT count(*) FROM "User" WHERE email=\'local-alumni@terrace.invalid\' AND disabled') == "1"
        assert sql('SELECT count(*) FROM "Session" WHERE "userId"=(SELECT id FROM "User" WHERE email=\'local-alumni@terrace.invalid\')') == "0"
        start()
        browser("disabled")
        browser("verify")
    with subtest("identity-independent local recovery and public password denial"):
        documents.succeed("systemctl stop terrace-identity-health.timer terrace-identity-health.service keycloak.service")
        documents.fail("systemctl is-active --quiet keycloak.service")
        assert documents.succeed("python /etc/documenso-recovery.py").strip() == "Native loopback recovery administrator authenticated without identity."
        assert client.succeed(CURL + "--silent --max-time 5 -X POST -o /dev/null -w '%{http_code}' https://documents.terrace.invalid/api/auth/email-password/authorize").strip() == "403"
    ${withCandidate ''
      with subtest("local scheduler creates and completes a due cron job"):
          completed = "SELECT count(*) FROM \"BackgroundJob\" WHERE starts_with(id, 'cron_') AND status='COMPLETED'"
          before_cron = int(sql(completed))
          # Cleanup jobs are due every quarter hour. Jump to just before the next one.
          documents.succeed("date -s @$(( ($(date +%s) / 900 + 1) * 900 - 5 ))")
          documents.wait_until_succeeds(
              "test $(runuser -u postgres -- psql -w -XAt -d terrace_documenso -c " + shlex.quote(completed)
              + " 2>/dev/null) -gt " + str(before_cron), timeout=180)
    ''}
    ${withUpgrade upgrade.script}
    ${withUpgrade "upgrade_and_rollback()"}
    stop()
    documents.succeed("systemctl stop documenso-test-mailpit.service nginx.service postgresql.target postgresql.service")
    assert documents.succeed("podman ps -q").strip() == ""
    for unit in ["terrace-documenso", "keycloak", "nginx", "postgresql"]:
        documents.fail(f"systemctl is-active --quiet {unit}.service")
    documents.fail("ss -H -lnt | grep -Eq ':(443|5432|8088|9000|1025|8025) '")
    documents.fail("curl --fail --silent --max-time 2 http://127.0.0.1:13050/api/health >/dev/null")
    client.succeed("rm /root/documenso-functional/{credentials,receipt}.json")
  '';
}
