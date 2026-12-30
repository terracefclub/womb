# terrace-promote on a stand-in production host: the published Windmill and
# Documenso images and the upstream web vault, with synthetic data. The host
# starts its services at boot like production, and each next system changes
# exactly one more service.
{
  pkgs,
  contract,
}: let
  inherit (pkgs) lib;
  inputs = "/var/lib/terrace-gateway-test";
  names = map (name: "${name}.terrace.invalid") ["identity" "documents" "windmill" "vault"];
  certificate = import ../full/certificate.nix {
    inherit pkgs;
    hostnames = names;
  };
  fixture = import ../full/fixture-package.nix {inherit pkgs contract;};
  # Two synthetic people sign in and use each service, before and after.
  people = pkgs.runCommand "terrace-promotion-people" {} ''
    mkdir $out
    cp ${./checks.py} $out/checks.py
    cp ${./people.py} $out/people.py
    cp ${../windmill/recovery.py} $out/recovery.py
  '';
  common = {
    environment.etc."terrace-test-ca.pem".source = "${certificate}/ca.pem";
    documentation.doc.enable = false;
    environment.systemPackages = [pkgs.curl pkgs.jq pkgs.openssh pkgs.python3];
  };
in {
  name = "terrace-nix-promotion";
  globalTimeout = 4 * 3600;
  nodes = {
    production = {
      config,
      lib,
      extendModules,
      ...
    }: let
      variant = modules: (extendModules {inherit modules;}).config.system.build.toplevel;
      vaultwarden = {
        terrace.vaultwarden.release = lib.mkForce (import ../vaultwarden/release.nix {inherit pkgs;} // {migrations = 61;});
      };
      documenso = {terrace.documenso.runtime = "source";};
      windmill.terrace.windmill = {
        sourceBuild.enable = true;
        jobRetentionDays = lib.mkForce 7;
      };
    in {
      imports = [
        common
        ../backup.nix
        ../identity.nix
        ../documenso.nix
        ../documenso/mailpit-test.nix
        ../full/applications.nix
        ../nix-promotion.nix
      ];
      system.switch.enable = true;
      # Holds the switch open, so the test can kill the command inside it.
      system.activationScripts.promotionProbe.text = ''
        if test -e /run/promotion-test-slow; then touch /run/promotion-test-switching; sleep 60; fi
        # Once, and longer than any time limit of the test.
        if test -e /run/promotion-test-hang; then rm /run/promotion-test-hang; sleep 900; fi
      '';
      # Priority 5 beats the test VM's own setting. It writes the menu and installs no boot loader.
      boot.loader.grub.device = lib.mkOverride 5 "nodev";
      virtualisation = {
        memorySize = 12288;
        cores = 6;
        diskSize = 61440;
        writableStoreUseTmpfs = false;
        additionalPaths = lib.attrValues (lib.filterAttrs (name: _: lib.hasPrefix "promotion" name) config.system.build);
      };
      networking.hosts."127.0.0.1" = names;
      system.build = {
        promotionVaultwarden = variant [vaultwarden];
        promotionDocumenso = variant [vaultwarden documenso];
        promotionWindmill = variant [vaultwarden documenso windmill];
        # Refused: it also changes something else.
        promotionWider = variant [vaultwarden documenso {systemd.services.unrelated-change.script = "true";}];
      };
      terrace = {
        identity = {
          enable = true;
          hostname = "identity.terrace.invalid";
          realmFile = "${inputs}/terrace-realm.json";
          databasePasswordFile = "${inputs}/db-password";
          certificateFile = "${inputs}/cert.pem";
          certificateKeyFile = "${inputs}/key.pem";
        };
        documenso = {
          enable = true;
          enableSigning = true;
          hostname = "documents.terrace.invalid";
          identityHostname = "identity.terrace.invalid";
          certificateFile = "${inputs}/cert.pem";
          certificateKeyFile = "${inputs}/key.pem";
          identityCaFile = "${inputs}/ca.pem";
        };
        vaultwarden.release =
          import ../vaultwarden/release.nix {inherit pkgs;}
          // {
            migrations = 61;
            webvault = import ../vaultwarden/upstream-webvault.nix {inherit pkgs;};
          };
        # Windmill's own default. The next system keeps finished jobs for a week, so old ones go while it is closed.
        windmill.jobRetentionDays = 30;
        promotion = {
          enable = true;
          backupTarget = "offsite";
          identityCaFile = "/etc/terrace-test-ca.pem";
          deadlineMinutes = 30;
          # Fails after the sign-in and the test record, and leaves data that only a restore removes.
          extraChecks = [
            # Fails one attempt of the new build, so the test repeats a forced failure.
            (pkgs.writeShellScript "once-check" ''
              set -eu
              test "$(${pkgs.jq}/bin/jq -r ".services.$1.runtime" /etc/terrace/promotion.json)" = nix || exit 0
              if test -e "/run/promotion-test-fail-once-$1"; then
                rm "/run/promotion-test-fail-once-$1"
                exit 1
              fi
            '')
            (pkgs.writeShellScript "site-check" ''
              set -eu
              if test "$(${pkgs.jq}/bin/jq -r ".services.$1.runtime" /etc/terrace/promotion.json)" = official; then
                test ! -e /run/promotion-test-fail-always
                exit 0
              fi
              if test -e "/run/promotion-test-fail-$1"; then
                if test "$1" = windmill; then
                  # What has run by now, and how many due jobs wait, with the new worker up.
                  {
                    cat /root/job-runs 2>/dev/null || true
                    # For the reader of a failed run: where the test's jobs are.
                    ${pkgs.util-linux}/bin/runuser -u postgres -- ${pkgs.postgresql_18}/bin/psql -XAtq -d terrace_windmill \
                      -c "SELECT 'queue', now(), j.runnable_path, q.tag, q.running, q.scheduled_for FROM v2_job_queue q JOIN v2_job j USING (id)" \
                      -c "SELECT 'done', j.runnable_path, j.tag, c.started_at, c.completed_at, c.worker, c.status FROM v2_job_completed c JOIN v2_job j USING (id) WHERE j.runnable_path IN ('f/synthetic/blocker', 'f/synthetic/queued')"
                    echo "held $(${pkgs.util-linux}/bin/runuser -u postgres -- ${pkgs.postgresql_18}/bin/psql -XAtq -d terrace_windmill \
                      -c "SELECT count(*) FROM v2_job_queue WHERE tag LIKE 'terrace-held:%' AND scheduled_for <= now()")"
                  } >/run/promotion-test-at-failure
                fi
                if test -e /run/promotion-test-damage; then
                  rm /run/promotion-test-damage
                  truncate -s 0 "/var/lib/terrace-promotion/staging/files/var/lib/terrace-backup/dumps/postgresql/terrace_$1.dump"
                fi
                ${pkgs.util-linux}/bin/runuser -u postgres -- ${pkgs.postgresql_18}/bin/psql -Xq -d "terrace_$1" -c 'CREATE TABLE promotion_marker (id int)'
                case "$1" in
                  vaultwarden) touch /var/lib/vaultwarden/promotion-marker ;;
                  *) touch "/var/lib/terrace-$1/promotion-marker" ;;
                esac
                exit 1
              fi
            '')
          ];
        };
        backup = {
          enable = true;
          check.readDataSubset = "100%";
          postgresql.databases = ["keycloak"];
          extraPaths.identity-inputs = inputs;
          targets.offsite = {
            enable = true;
            repository = "sftp:restic@store:repository";
            passwordFile = "/var/lib/promotion-escrow/repository-password";
            sftp = {
              identityFile = "/var/lib/promotion-escrow/id_ed25519";
              knownHostsFile = "/var/lib/promotion-escrow/known_hosts";
            };
          };
        };
      };
      services.postgresql = {
        package = lib.mkForce pkgs.postgresql_18;
        settings = {
          max_connections = lib.mkForce 64;
          shared_buffers = lib.mkForce "128MB";
        };
      };
      systemd = {
        services = let
          # Production starts these at boot. The test first has to create their data.
          adopted = {
            wantedBy = lib.mkForce ["multi-user.target"];
            unitConfig.ConditionPathExists = ["/var/lib/promotion-adopted"];
          };
        in {
          # Fails the new build's migration after it changed the database.
          terrace-windmill-migrate.serviceConfig.ExecStartPost = pkgs.writeShellScript "migration-probe" ''
            set -eu
            test -e /run/promotion-test-fail-migration || exit 0
            test "$(${pkgs.jq}/bin/jq -r .services.windmill.runtime /etc/terrace/promotion.json)" = nix || exit 0
            ${pkgs.util-linux}/bin/runuser -u postgres -- ${pkgs.postgresql_18}/bin/psql -XAtq -d terrace_windmill \
              -c 'SELECT max(version) FROM _sqlx_migrations' >/run/promotion-test-migrated
            exit 1
          '';
          terrace-documenso = adopted;
          vaultwarden = adopted;
          podman-terrace-windmill-server = adopted;
          podman-terrace-windmill-worker =
            adopted
            // {
              # Holds the new build until it has deleted old jobs, which it does every ten seconds, so the comparison
              # of the data comes after that. Can also lose a job that must stay.
              serviceConfig.ExecStartPost = pkgs.writeShellScript "cleanup-probe" ''
                set -eu
                test -e /run/promotion-test-await-cleanup || exit 0
                test "$(${pkgs.jq}/bin/jq -r .services.windmill.runtime /etc/terrace/promotion.json)" = nix || exit 0
                query() { ${pkgs.util-linux}/bin/runuser -u postgres -- ${pkgs.postgresql_18}/bin/psql -XAtq -d terrace_windmill -c "$1"; }
                query "UPDATE variable SET expires_at = now() WHERE path = 'f/synthetic/ending'"
                for attempt in $(seq 120); do
                  left=$(query "SELECT (SELECT count(*) FROM v2_job_completed WHERE completed_at < now() - interval '7 days') + (SELECT count(*) FROM variable WHERE path = 'f/synthetic/ending')")
                  test "$left" != 0 || break
                  sleep 1
                done
                test "$left" = 0
                rm /run/promotion-test-await-cleanup
                if test -e /run/promotion-test-lose-job; then
                  rm /run/promotion-test-lose-job
                  query "DELETE FROM v2_job_completed WHERE id = md5('week1')::uuid"
                fi
              '';
            };
          postgresql.serviceConfig.MemoryMax = lib.mkForce "1536M";
          # Test-only bootstrap administrator, removed by the enrollment step.
          keycloak.serviceConfig.EnvironmentFile = "${inputs}/keycloak.env";
          promotion-test-inputs = {
            path = [pkgs.openssl];
            requiredBy = ["terrace-documenso-inputs.service" "keycloak.service" "keycloakPostgreSQLInit.service" "nginx.service"];
            before = ["terrace-documenso-inputs.service" "keycloak.service" "keycloakPostgreSQLInit.service" "nginx.service"];
            unitConfig.ConditionPathExists = "!${inputs}/terrace-realm.json";
            serviceConfig = {
              Type = "oneshot";
              RemainAfterExit = true;
              UMask = "0077";
              StandardOutput = "null";
              StandardError = "null";
            };
            script = ''
              set -euo pipefail
              ${pkgs.bun}/bin/bun ${fixture}/full/fixture.ts
              cp ${certificate}/{cert,key,ca}.pem ${inputs}/
              chmod 0400 ${inputs}/{cert,key,ca}.pem
            '';
          };
        };
        timers = lib.genAttrs ["terrace-identity-health" "terrace-backup" "terrace-backup-check" "terrace-backup-freshness"] (_: {wantedBy = lib.mkForce [];});
      };
      environment.systemPackages = [config.services.postgresql.package pkgs.restic];
      environment.etc = {
        "gateway-protocol.py".source = ../website-gateway/protocol.py;
        "promotion-people".source = people;
        "promotion-jobs.py".source = ./jobs.py;
      };
    };
    # The off-site stand-in: SFTP only.
    store = {
      imports = [common];
      virtualisation = {
        memorySize = 1024;
        diskSize = 16384;
      };
      services.openssh = {
        enable = true;
        settings.PasswordAuthentication = false;
        extraConfig = ''
          Match User restic
            ForceCommand internal-sftp
            AllowTcpForwarding no
            PermitTTY no
        '';
      };
      users.users.restic.isNormalUser = true;
    };
    visitor = {nodes, ...}: {
      imports = [common];
      networking.hosts.${nodes.production.networking.primaryIPAddress} = names;
    };
  };
  testScript = {nodes, ...}: let
    built = nodes.production.system.build;
  in
    ''
      SYSTEMS = {
          "vaultwarden": "${built.promotionVaultwarden}",
          "documenso": "${built.promotionDocumenso}",
          "windmill": "${built.promotionWindmill}",
          "wider": "${built.promotionWider}",
      }
    ''
    + builtins.readFile ../nix-migration/retained.py
    + builtins.readFile ./scenario.py;
}
