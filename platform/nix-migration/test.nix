# Official-to-Nix migration, off-site recovery and rollback on disposable guests.
# The base system runs the published Windmill and Documenso images and the
# upstream web vault archive. The nix-candidate specialisation replaces only
# those three artifacts with the Nix-built candidates.
{
  pkgs,
  contract,
  runId,
  candidates,
  offsite ? null,
}: let
  inherit (pkgs) lib;
  inputs = "/var/lib/terrace-gateway-test";
  names = map (name: "${name}.terrace.invalid") ["identity" "documents" "windmill" "vault"];
  certificate = import ../full/certificate.nix {
    inherit pkgs;
    hostnames = names;
  };
  fixture = import ../full/fixture-package.nix {inherit pkgs contract;};
  roster = import ../windmill-functional/roster-package.nix {inherit pkgs;};
  officialWebVault = import ../vaultwarden/upstream-webvault.nix {inherit pkgs;};
  python = pkgs.python3.withPackages (ps: [ps.playwright]);
  browser = name: program:
    pkgs.writeShellScriptBin "migration-${name}-browser" ''
      export SSL_CERT_FILE=/etc/terrace-test-ca.pem NODE_EXTRA_CA_CERTS=/etc/terrace-test-ca.pem
      exec ${python}/bin/python3 ${program} "$@"
    '';
  # The guest-side guards and SQL already used by the Windmill upgrade proof.
  programs = pkgs.runCommand "terrace-nix-migration-programs" {} ''
    mkdir $out
    cp ${./rollback.py} $out/rollback.py
    cp ${../windmill-functional/ce_recovery.py} $out/ce_recovery.py
    cp ${../windmill-functional/upgrade.py} $out/upgrade.py
    cp ${../windmill/recovery.py} $out/recovery.py
  '';
  common = {config, ...}: {
    virtualisation.diskImage = "$TERRACE_REHEARSAL_RUN_DIR/state/${config.networking.hostName}.qcow2";
    virtualisation.qemu.options = ["-fw_cfg" "name=opt/terrace-rehearsal,string=${runId}"];
    environment.etc."terrace-test-ca.pem".source = "${certificate}/ca.pem";
    documentation.doc.enable = false;
    environment.systemPackages = [pkgs.curl pkgs.jq pkgs.netcat-openbsd pkgs.openssh pkgs.python3];
  };
  stopped = names: lib.genAttrs names (_: {wantedBy = lib.mkForce [];});
in {
  name = "terrace-nix-migration-rehearsal";
  # Below the controller's 7200 second runtime bound. The default is one hour.
  globalTimeout = 6900;
  nodes = {
    apps = {
      config,
      lib,
      ...
    }: {
      imports = [
        common
        ../backup.nix
        ../identity.nix
        ../documenso.nix
        ../documenso/mailpit-test.nix
        ../full/applications.nix
      ];
      system.switch.enable = true;
      virtualisation = {
        memorySize = 12288;
        cores = 6;
        # Both generations of the two OCI images and the restored database copies.
        diskSize = lib.mkForce 40960;
        qemu.options = ["-fw_cfg" "name=opt/terrace-windmill-upgrade,string=synthetic-windmill-upgrade-v1"];
      };
      boot.kernelModules = ["qemu_fw_cfg"];
      # Test-only openings: a refused probe then proves the loopback binding, not the firewall.
      networking.firewall.allowedTCPPorts = [5432 13050];
      networking.hosts."127.0.0.1" = names;
      terrace.identity = {
        enable = true;
        hostname = "identity.terrace.invalid";
        realmFile = "${inputs}/terrace-realm.json";
        databasePasswordFile = "${inputs}/db-password";
        certificateFile = "${inputs}/cert.pem";
        certificateKeyFile = "${inputs}/key.pem";
      };
      terrace.documenso = {
        enable = true;
        enableSigning = true;
        hostname = "documents.terrace.invalid";
        identityHostname = "identity.terrace.invalid";
        certificateFile = "${inputs}/cert.pem";
        certificateKeyFile = "${inputs}/key.pem";
        identityCaFile = "${inputs}/ca.pem";
      };
      services.postgresql = {
        package = lib.mkForce pkgs.postgresql_18;
        settings = {
          max_connections = lib.mkForce 64;
          shared_buffers = lib.mkForce "128MB";
        };
      };
      terrace.backup = {
        enable = true;
        check.readDataSubset = "100%";
        # Keep only the newest ordinary snapshot, so only a hold can save an older one.
        retention = {
          keepLast = 1;
          keepWithinDays = 0;
          keepDaily = 0;
          keepWeekly = 0;
          keepMonthly = 0;
        };
        postgresql.databases = ["keycloak"];
        extraPaths.identity-inputs = inputs;
        targets.offsite = {
          enable = true;
          repository =
            if offsite == null
            then "sftp:restic@store:repository"
            else "sftp:${offsite.user}@${offsite.host}:${offsite.repository}";
          passwordFile = "/var/lib/rehearsal-escrow/repository-password";
          sftp = {
            identityFile = "/var/lib/rehearsal-escrow/id_ed25519";
            knownHostsFile = "/var/lib/rehearsal-escrow/known_hosts";
            requireHybridKex = true;
            port =
              if offsite == null
              then 22
              else offsite.port;
          };
        };
      };
      terrace.vaultwarden.release =
        import ../vaultwarden/release.nix {inherit pkgs;}
        // {
          migrations = 61;
          webvault = officialWebVault;
        };
      systemd = {
        # A blank or replacement guest starts no writer before its restore.
        services =
          stopped ["keycloak" "nginx" "terrace-documenso"]
          // {
            postgresql = {
              wantedBy = lib.mkForce [];
              serviceConfig.MemoryMax = lib.mkForce "1536M";
            };
            keycloak = {
              wantedBy = lib.mkForce [];
              # Test-only bootstrap administrator, removed by the enrollment step.
              serviceConfig.EnvironmentFile = "${inputs}/keycloak.env";
            };
            migration-test-inputs = {
              path = [pkgs.openssl];
              requiredBy = ["terrace-documenso-inputs.service" "keycloak.service" "keycloakPostgreSQLInit.service" "nginx.service"];
              before = ["terrace-documenso-inputs.service" "keycloak.service" "keycloakPostgreSQLInit.service" "nginx.service"];
              serviceConfig = {
                Type = "oneshot";
                RemainAfterExit = true;
                UMask = "0077";
                StandardOutput = "null";
                StandardError = "null";
                # Restored inputs are never regenerated.
                ExecCondition = pkgs.writeShellScript "migration-inputs-create-only" "test ! -e ${inputs}/terrace-realm.json";
              };
              script = ''
                set -euo pipefail
                ${pkgs.bun}/bin/bun ${fixture}/full/fixture.ts
                cp ${certificate}/{cert,key,ca}.pem ${inputs}/
                chmod 0400 ${inputs}/{cert,key,ca}.pem
              '';
            };
          };
        targets.postgresql.wantedBy = lib.mkForce [];
        timers = stopped ["terrace-identity-health" "terrace-backup" "terrace-backup-check" "terrace-backup-freshness"];
        tmpfiles.rules = [
          "d /var/lib/documenso-test-evidence 0700 root root -"
          "f /var/lib/documenso-test-evidence/app.log 0600 root root -"
        ];
      };
      # Bounded private errors of the disposable guest. The module keeps logging off.
      virtualisation.oci-containers.containers.terrace-documenso = {
        log-driver = lib.mkForce "k8s-file";
        extraOptions = lib.mkAfter ["--log-opt=path=/var/lib/documenso-test-evidence/app.log" "--log-opt=max-size=4194304"];
      };
      environment.systemPackages = [config.services.postgresql.package pkgs.restic];
      environment.etc = {
        "migration-pg-directory".text = config.services.postgresql.dataDir;
        "nix-migration".source = programs;
        "gateway-protocol.py".source = ../website-gateway/protocol.py;
        "documenso-recovery.py".source = ../documenso/recovery-auth-test.py;
        "documenso-signing-proof.py".source = ../documenso/signing-proof.py;
        "vaultwarden-attachments.py".source = ../vaultwarden/attachment-files.py;
        "windmill-evidence/capture.py".source = ../windmill/capture.py;
        "windmill-evidence/diagnostics.py".source = ../windmill/diagnostics.py;
        "windmill-evidence/vaultwarden-capture.py".source = ../vaultwarden/capture.py;
      };

      specialisation.nix-candidate.configuration = {
        terrace.windmill.sourceBuild = {
          enable = true;
          image = candidates.windmill;
        };
        terrace.documenso.runtime = "source";
        services.vaultwarden.webVaultPackage = lib.mkForce candidates.webVault;
        systemd.services.terrace-vaultwarden-migration-server.environment.WEB_VAULT_FOLDER =
          lib.mkForce "${candidates.webVault}/share/vaultwarden/vault";
      };
    };
    # Independent off-site stand-in: SFTP only, no shell and no repository password.
    store = {
      imports = [common];
      virtualisation = {
        memorySize = 1024;
        diskSize = 8192;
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
    # The retained user device and the operator's separate recovery escrow.
    client = {nodes, ...}: {
      imports = [common];
      virtualisation = {
        memorySize = 4096;
        cores = 4;
        diskSize = 4096;
      };
      networking.hosts.${nodes.apps.networking.primaryIPAddress} = names;
      environment.systemPackages = [
        pkgs.nssTools
        pkgs.openssl
        (browser "documenso" ../documenso/functional-browser.py)
        (browser "windmill" ../windmill-functional/functional-browser.py)
        (browser "vaultwarden" ../vaultwarden/browser.py)
      ];
      environment.variables.TERRACE_BROWSER_BINARY = "${pkgs.chromium}/bin/chromium";
      environment.etc."documenso-signing-proof.py".source = ../documenso/signing-proof.py;
      environment.etc."windmill-roster".source = roster;
    };
  };
  testScript = {nodes, ...}:
    ''
      NAMES = ${builtins.toJSON names}
      RUN_ID = "${runId}"
      # None: the store guest. Otherwise the public half of an external target.
      import json
      OFFSITE = json.loads(${builtins.toJSON (builtins.toJSON offsite)})
      ARTIFACTS = {
          "official": {
              "documenso": "${(lib.importJSON ../documenso/image.json).imageName}:${(lib.importJSON ../documenso/image.json).version}",
              "windmill": "${(lib.importJSON ../windmill/release.json).imageName}:${(lib.importJSON ../windmill/release.json).version}",
              "webVault": "${officialWebVault}/share/vaultwarden/vault/index.html",
              "windmillArchive": "${nodes.apps.virtualisation.oci-containers.containers.terrace-windmill-server.imageFile}",
          },
          "candidate": {
              "documenso": "${candidates.documenso.image}",
              "windmill": "terrace/windmill:1.917.0",
              "webVault": "${candidates.webVault}/share/vaultwarden/vault/index.html",
              "windmillArchive": "${candidates.windmill}",
          },
      }
      CANDIDATES = json.loads(${builtins.toJSON (builtins.toJSON {
        documenso = ["${candidates.documenso.imageFile}"];
        windmill = ["${candidates.windmill}"];
        vaultwarden = ["${candidates.webVault}"];
      })})
      DOCUMENSO_CANDIDATE = "nix:${candidates.documenso.imageFile}"
    ''
    + import ../test-trust.nix {inherit pkgs;}
    + builtins.readFile ./retained.py
    + builtins.readFile ../rehearsal/guest_process.py
    + builtins.readFile ./scenario.py;
}
