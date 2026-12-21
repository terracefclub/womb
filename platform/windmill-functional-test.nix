{
  pkgs,
  contract,
  roster ? false,
  upgradeImage ? null,
  ceProof ? false,
  sourceKeycloakImage ? null,
}: let
  sourceKeycloak = sourceKeycloakImage != null;
  nativeUpgrade = ceProof || sourceKeycloak;
  rosterFlag =
    if roster
    then "1"
    else "0";
  rosterBundle = import ./windmill-functional/roster-package.nix {inherit pkgs;};
  fixture = import ./windmill-functional/functional-fixture-package.nix {inherit pkgs contract;};
  # Synthetic CA, random build-time keys: referenced by store path only (see
  # ./windmill-test.nix and ../test-trust.nix), never copied into a cached bundle.
  certificate = pkgs.runCommand "terrace-windmill-functional-proof-ca" {nativeBuildInputs = [pkgs.openssl];} ''
    mkdir $out
    openssl req -x509 -nodes -newkey rsa:2048 -keyout ca-key.pem -out $out/ca.pem -days 3650 \
      -subj /CN=TerraceWindmillSyntheticCA -addext basicConstraints=critical,CA:TRUE \
      -addext keyUsage=critical,keyCertSign,cRLSign >/dev/null 2>&1
    openssl req -new -nodes -newkey rsa:2048 -keyout $out/key.pem -out request.pem \
      -subj /CN=windmill.terrace.invalid >/dev/null 2>&1
    cat >extensions <<'EXTENSIONS'
    basicConstraints=critical,CA:FALSE
    keyUsage=critical,digitalSignature,keyEncipherment
    extendedKeyUsage=serverAuth
    subjectAltName=DNS:windmill.terrace.invalid,DNS:identity.terrace.invalid
    EXTENSIONS
    openssl x509 -req -in request.pem -CA $out/ca.pem -CAkey ca-key.pem -CAcreateserial \
      -out $out/cert.pem -days 3650 -extfile extensions >/dev/null 2>&1
    openssl verify -purpose sslserver -verify_hostname windmill.terrace.invalid -CAfile $out/ca.pem $out/cert.pem >/dev/null
    openssl verify -purpose sslserver -verify_hostname identity.terrace.invalid -CAfile $out/ca.pem $out/cert.pem >/dev/null
  '';
  upgrade = import ./windmill-functional/upgrade-test.nix {
    inherit pkgs;
    image = upgradeImage;
  };
  base = import ./windmill-test.nix {
    inherit pkgs contract;
    fixtureProgram = "${fixture}/functional-fixture.ts";
    tlsFixture = certificate;
  };
  directory = "/var/lib/terrace-gateway-test";
  ownershipTag = "name=opt/terrace-windmill-functional,string=${builtins.hashFile "sha256" ./windmill-functional/functional-browser.py}";
  bootOptionsPresent = options:
    builtins.all (prefix: builtins.any (option: pkgs.lib.hasPrefix prefix option) options) ["-kernel " "-initrd " "-append " "-device virtio-net-pci," "-netdev vde,"]
    && builtins.any (option: pkgs.lib.hasInfix "vhost-user-fs-pci" option) options;
in
  base
  // {
    name =
      if sourceKeycloak
      then "terrace-windmill-source-keycloak"
      else if ceProof
      then "terrace-windmill-ce-upgrade"
      else if upgradeImage == null
      then "terrace-windmill-functional"
      else "terrace-windmill-upgrade";
    nodes = {
      host = {...}: {
        imports =
          [base.nodes.host]
          ++ pkgs.lib.optional (upgradeImage != null) upgrade.hostModule
          ++ pkgs.lib.optional nativeUpgrade (import ./windmill-functional/ce-host.nix {inherit sourceKeycloakImage;});
        terrace.windmill.membershipRuntime = roster;
        # Append a distinct key; replacing the option list removes direct boot,
        # shared filesystem and test-network definitions from Nixpkgs.
        virtualisation.qemu.options = ["-fw_cfg" ownershipTag];
        # Private fixture bootstrap only; seed removes the temporary IdP admin.
        systemd.services.keycloak.serviceConfig.EnvironmentFile = "${directory}/keycloak.env";
        environment.etc."gateway-protocol.py".source = ./website-gateway/protocol.py;
      };
      client = {...}: {
        imports = [base.nodes.client];
        virtualisation = {
          memorySize = 2048;
          cores = 1;
          qemu.options = ["-fw_cfg" ownershipTag];
        };
        environment.systemPackages = [pkgs.nssTools (pkgs.python3.withPackages (ps: [ps.playwright]))];
        environment.variables.TERRACE_BROWSER_BINARY = "${pkgs.chromium}/bin/chromium";
        environment.etc =
          {
            "windmill-functional-browser.py".source = ./windmill-functional/functional-browser.py;
          }
          // pkgs.lib.optionalAttrs roster {"windmill-roster".source = rosterBundle;};
      };
    };
    testScript = {nodes}:
      assert !nativeUpgrade || (upgradeImage == null && roster && !(sourceKeycloak && ceProof));
      assert pkgs.lib.assertMsg (bootOptionsPresent nodes.host.virtualisation.qemu.options && bootOptionsPresent nodes.client.virtualisation.qemu.options) "Windmill functional guests require native direct boot, shared filesystem and test network options."; ''
        ${import ./test-trust.nix {inherit pkgs;}}
        import shlex, tempfile
        roster_enabled = "${rosterFlag}" == "1"
        source_keycloak = "${builtins.toJSON sourceKeycloak}" == "true"
        CA = "${certificate}/ca.pem"
        CURL = "curl --cacert " + CA + " "
        BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
        from pathlib import Path

        def sql(query):
            return host.succeed("runuser -u postgres -- psql -w -XAt -d terrace_windmill -c " + shlex.quote(query) + " 2>/dev/null", timeout=10).strip()

        def browser(phase, ce=False, source=False):
            try:
                assert client.succeed("SSL_CERT_FILE=" + CA + " NODE_EXTRA_CA_CERTS=" + CA + " python /etc/windmill-functional-browser.py " + phase + (roster_enabled and phase in ["create", "verify"] and " --roster" or "") + (" --ce" if ce else "") + (" --source-keycloak" if source else ""), timeout=360).strip() == "Windmill functional browser phase " + phase + " passed."
                print("Windmill functional browser phase " + phase + " passed.")
                if source:
                    assert not str(host.shared_dir).startswith("/nix/store/")
                    with tempfile.TemporaryDirectory(prefix="windmill-callback-check-", dir=host.shared_dir) as private:
                        receipt = shlex.quote("/tmp/shared/" + Path(private).name + "/callback-digests.json")
                        client.succeed("cp --preserve=mode /root/windmill-functional/callback-digests.json " + receipt + " && rm /root/windmill-functional/callback-digests.json", timeout=10)
                        shared = Path(private) / "callback-digests.json"
                        assert shared.is_file() and not shared.is_symlink() and shared.stat().st_mode & 0o777 == 0o600
                        assert 0 < shared.stat().st_size <= 2048
                        # Shared files can map to the builder UID. Use a guest-local, root-owned receipt.
                        local = "/run/windmill-callback-digests.json"
                        host.succeed("test ! -e " + local + " && install -m 0600 -o root -g root " + receipt + " " + local, timeout=10)
                        try:
                            assert host.succeed("python -B /etc/windmill-ce/source_callback_logs.py " + local, timeout=25).strip() == "Windmill callback journal check passed."
                        finally:
                            host.succeed("rm -f " + local, timeout=10)
                    print("Windmill callback journal check passed.")
            except Exception:
                try:
                    assert not str(client.shared_dir).startswith("/nix/store/")
                    private = Path(client.shared_dir) / ("windmill-browser-failure-" + phase)
                    private.mkdir(mode=0o700)
                    for name in ["failure-" + phase + ".json", "failure-" + phase + "-dom.json", "failure-" + phase + ".png"]:
                        client.execute("test ! -f /root/windmill-functional/" + name + " || (cp /root/windmill-functional/" + name + " /tmp/shared/" + private.name + "/ && chmod 0600 /tmp/shared/" + private.name + "/" + name + ")", timeout=10)
                    assert all(p.is_file() and not p.is_symlink() and p.stat().st_mode & 0o777 == 0o600 for p in private.iterdir())
                    print("Private Windmill browser evidence retained; content suppressed.")
                except Exception:
                    print("Private Windmill browser evidence unavailable; original failure retained.")
                raise

        def stopped(unit):
            host.succeed("systemctl stop " + unit, timeout=60)
            values = dict(line.split("=", 1) for line in host.succeed("systemctl show " + unit + " -p ActiveState,MainPID,ControlPID", timeout=10).splitlines())
            assert values == {"ActiveState":"inactive", "MainPID":"0", "ControlPID":"0"}

        def revoke(bootstrap, source=False):
            host.succeed("python - <<'PY'\nimport json,os\np='/var/lib/terrace-windmill-inputs/bootstrap.json'\nv=json.load(open(p));v['approvedUsers']=[u for u in v['approvedUsers'] if u['email']!='local-alumni@terrace.invalid']\nos.chmod(p,0o600)\nwith open(p,'w') as f:json.dump(v,f)\nos.chmod(p,0o400)\nPY", timeout=10)
            host.succeed("systemctl start " + bootstrap, timeout=120)
            assert sql("SELECT count(*) FROM password WHERE email='local-alumni@terrace.invalid' AND disabled=true") == "1"
            assert sql("SELECT count(*) FROM token WHERE email='local-alumni@terrace.invalid'") == "0"
            browser("disabled", source=source)
            delay = client.succeed("python -c \"import json; print(json.load(open('/root/windmill-functional/revocation.json'))['deniedAfterMs'])\"", timeout=10).strip()
            assert delay.isascii() and delay.isdigit() and 0 <= int(delay) <= 130000
            print("Windmill retained warm session denied after " + delay + " milliseconds.")
            assert sql("SELECT count(*) FROM password WHERE email='local-unapproved@terrace.invalid'") == "0"

        ${pkgs.lib.optionalString nativeUpgrade (builtins.readFile ./windmill-functional/ce-driver.py)}
        ${pkgs.lib.optionalString (upgradeImage != null) upgrade.driver}

        try:
            start_all()
            host.wait_for_unit("keycloak.service", timeout=300)
            host.wait_for_unit("nginx.service")
            client.wait_for_unit("multi-user.target")
            host.wait_for_unit("terrace-test-system-trust.service")
            trust_consistent(client, CA, "windmill.terrace.invalid:443", ["windmill.terrace.invalid", "identity.terrace.invalid"], "client")
            # Windmill's default identityCaFile is the system bundle, assembled at boot from the CA's store path.
            trust_consistent(host, BUNDLE, "127.0.0.1:443", ["identity.terrace.invalid", "windmill.terrace.invalid"], "host system bundle")
            with subtest("reviewed synthetic enrollment and explicit migration/bootstrap"):
                host.succeed("SSL_CERT_FILE=" + CA + " python /etc/gateway-protocol.py seed", timeout=120)
                assert host.succeed("runuser -u postgres -- psql -w -XAt -d keycloak -c \"SELECT count(*) FROM user_entity WHERE username='gateway-fixture-bootstrap'\" 2>/dev/null", timeout=10).strip() == "0"
                host.succeed("chmod 0600 ${directory}/keycloak.env && truncate -s 0 ${directory}/keycloak.env && chmod 0400 ${directory}/keycloak.env")
                assert host.succeed(CURL + "--silent --max-time 5 -o /dev/null -w '%{http_code}' https://windmill.terrace.invalid", timeout=10).strip() == "503"
                host.succeed("systemctl start terrace-windmill-migrate.service", timeout=300)
                host.succeed("touch /run/windmill-test-release && systemctl start podman-terrace-windmill-server.service && systemctl start podman-terrace-windmill-worker.service", timeout=300)
                host.wait_until_succeeds(CURL + "--fail --silent --max-time 5 https://windmill.terrace.invalid/api/version >/dev/null", timeout=90)
                assert sql("SELECT count(*) FROM password WHERE email IN ('local-member@terrace.invalid','local-alumni@terrace.invalid','local-editorial-admin@terrace.invalid') AND disabled=false AND login_type='keycloak'") == "3"
                assert sql("SELECT count(*) FROM password WHERE email='local-unapproved@terrace.invalid'") == "0"
                client.succeed("install -d -m 0700 /root/windmill-functional /root/.pki/nssdb && certutil -N -d sql:/root/.pki/nssdb --empty-password && certutil -A -d sql:/root/.pki/nssdb -n TerraceWindmillTest -t 'C,,' -i ${certificate}/ca.pem")
                assert not str(host.shared_dir).startswith("/nix/store/")
                with tempfile.TemporaryDirectory(prefix="windmill-private-", dir=host.shared_dir) as private:
                    name = private.rsplit("/", 1)[-1]
                    host.succeed("cp --preserve=mode ${directory}/windmill-browser.json /tmp/shared/" + name + "/credentials.json", timeout=10)
                    client.succeed("cp --preserve=mode /tmp/shared/" + name + "/credentials.json /root/windmill-functional/", timeout=10)
                for port in [18001,18002,18003,5432]:
                    client.fail("nc -z -w 2 host " + str(port), timeout=5)
            with subtest("individual native OIDC, operator permissions/isolation and real worker job"):
                browser("create")
                ${pkgs.lib.optionalString (upgradeImage != null) "prepare_upgrade()"}
                assert sql("SELECT count(*) FROM password WHERE email='local-unapproved@terrace.invalid'") == "0"
                before = sql("SELECT md5(string_agg(row_to_json(p)::text, chr(124) ORDER BY email)) FROM password p")
                stopped("podman-terrace-windmill-worker.service")
                stopped("podman-terrace-windmill-server.service")
                ${pkgs.lib.optionalString nativeUpgrade "run_ce()"}
                stopped("keycloak.service")
                ${pkgs.lib.optionalString (upgradeImage != null) "run_upgrade()"}
                host.succeed("systemctl restart postgresql.service && systemctl start keycloak.service && systemctl start podman-terrace-windmill-server.service && systemctl start podman-terrace-windmill-worker.service", timeout=300)
                assert sql("SELECT md5(string_agg(row_to_json(p)::text, chr(124) ORDER BY email)) FROM password p") == before
                if roster_enabled:
                    with subtest("native private recovery readback without the identity provider"):
                        host.succeed("systemctl stop terrace-identity-health.timer", timeout=10)
                        assert host.succeed("systemctl show terrace-identity-health.timer -p ActiveState --value", timeout=10).strip() == "inactive"
                        for unit in ["terrace-identity-health.service", "keycloak.service"]:
                            stopped(unit)
                        host.succeed("listeners=$(ss -H -ltn '( sport = :8088 or sport = :9000 )') && test -z \"$listeners\"", timeout=10)
                        recovery_sessions = sql("SELECT count(*) FROM token WHERE email='admin@windmill.dev'")
                        assert host.succeed("terrace-windmill-inspect", timeout=55).strip() == "Native Windmill private admin readback passed."
                        assert sql("SELECT count(*) FROM token WHERE email='admin@windmill.dev'") == recovery_sessions
                        assert client.succeed(CURL + "--silent --max-time 5 -o /dev/null -w '%{http_code}' -X POST https://windmill.terrace.invalid/api/auth/login", timeout=10).strip() == "403"
                        host.succeed("test ! -s ${directory}/keycloak.env && systemctl start keycloak.service terrace-identity-health.timer", timeout=300)
                        host.wait_until_succeeds(CURL + "--fail --silent --max-time 5 https://identity.terrace.invalid/realms/terrace/.well-known/openid-configuration >/dev/null", timeout=90)
                        assert host.succeed("runuser -u postgres -- psql -w -XAt -d keycloak -c \"SELECT count(*) FROM user_entity WHERE username='gateway-fixture-bootstrap'\" 2>/dev/null", timeout=10).strip() == "0"
                browser("verify")
                with subtest("identity readiness recovers after database restart"):
                    host.succeed("systemctl start terrace-identity-health.service", timeout=15)
                    host.succeed("systemctl is-active --quiet terrace-identity-health.timer", timeout=10)
                    assert host.succeed("systemctl show terrace-identity-health.service -p Result --value", timeout=10).strip() == "success"
            with subtest("approval removal rejects old session and fresh native OIDC"):
                revoke("terrace-windmill-bootstrap.service")
            with subtest("final owned writers stopped and retained state"):
                for unit in ["podman-terrace-windmill-worker.service", "podman-terrace-windmill-server.service", "keycloak.service", "nginx.service", "postgresql.service"]:
                    stopped(unit)
                host.succeed("test -s /var/lib/terrace-windmill-inputs/bootstrap.json && test -s /var/lib/terrace-windmill/migrated-image")
                host.fail("podman container exists terrace-windmill-server")
                host.fail("podman container exists terrace-windmill-worker")
            host.succeed("listeners=$(ss -H -ltn '( sport = :443 or sport = :18001 or sport = :18002 or sport = :18003 or sport = :5432 )') && test -z \"$listeners\"", timeout=10)
            print("Windmill individual SSO, native isolation, real worker and retained restart checks passed.")
        except Exception:
            ${pkgs.lib.optionalString (upgradeImage != null) upgrade.failureCleanup}
            # Native module failures keep the existing bounded private evidence path.
            try:
                status, _ = host.execute("python /etc/windmill-evidence/capture.py >/dev/null 2>&1", timeout=45)
                if status == 0:
                    assert not str(host.shared_dir).startswith("/nix/store/")
                    private = Path(host.shared_dir) / "windmill-functional-runtime-failure"
                    private.mkdir(mode=0o700)
                    host.succeed("cp --preserve=mode /var/lib/windmill-test-evidence/raw.json /tmp/shared/" + private.name + "/raw.json", timeout=10)
                    artifact = private / "raw.json"
                    assert artifact.is_file() and not artifact.is_symlink() and artifact.stat().st_mode & 0o777 == 0o600
                    print("Private bounded Windmill runtime evidence retained; content suppressed.")
            except Exception:
                print("Private Windmill runtime evidence unavailable; original failure retained.")
            raise
      '';
  }
