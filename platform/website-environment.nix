# One complete website environment inside its own NixOS container: website, CMS,
# PostgreSQL, Keycloak, HTTPS gateway and (production, staging) backup.
# Used by website-environments.nix; see docs/website-environments.md.
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.terrace.websiteEnvironment;
  root = "/var/lib/terrace-environment";
  inputs = "${root}/inputs";
  work = "/run/terrace-environment-inputs";
  synthetic = cfg.kind != "production" || cfg.syntheticForTest;
  names = [cfg.hostnames.web cfg.hostnames.cms cfg.hostnames.identity];
  program = import ./website-environment/inputs-program.nix {
    inherit pkgs;
    inherit (cfg) contract;
  };
  generate = "${program} ${lib.escapeShellArg (builtins.toJSON {
    directory = "${work}/inputs";
    inherit synthetic;
    inherit (cfg.hostnames) web cms identity;
  })}";
  # The applications cannot read the private tls directory; this public copy is made at start.
  authority = "/run/terrace-environment-ca.pem";
  trust = lib.optionalAttrs cfg.privateCA {NODE_EXTRA_CA_CERTS = authority;};
  application = {
    environment = trust;
    # Skipped, not failed, until `terrace-environment-release` has migrated the
    # database to exactly this release.
    # A list, so it adds to the condition the sweep already has.
    serviceConfig.ExecCondition = [
      "+${pkgs.writeShellScript "terrace-environment-released" ''
        ! test -e /var/lib/terrace-environment-releases/pending &&
          test "$(${pkgs.coreutils}/bin/cat /var/lib/terrace-cms/migrated-revision 2>/dev/null)" = ${cfg.release.revision}
      ''}"
    ];
  };
  protocol = pkgs.writeShellApplication {
    name = "terrace-environment-protocol";
    runtimeInputs = [pkgs.python3];
    text = ''
      export TERRACE_PROTOCOL_HOSTS=${lib.escapeShellArg (builtins.toJSON names)}
      export TERRACE_PROTOCOL_PRIVATE=${inputs}
      ${lib.optionalString cfg.privateCA "export SSL_CERT_FILE=${root}/tls/ca.pem"}
      exec python3 ${./website-gateway/protocol.py} "$@"
    '';
  };
  seed = pkgs.writeShellApplication {
    name = "terrace-environment-seed";
    runtimeInputs = [protocol pkgs.coreutils pkgs.gnused pkgs.util-linux config.services.postgresql.package];
    text =
      ''
        CMS_HOST=${cfg.hostnames.cms}
        CONTENT_SQL=${./website-gateway/content.sql}
      ''
      + builtins.readFile ./website-environment/seed.sh;
  };
  release = pkgs.writeShellApplication {
    name = "terrace-environment-release";
    runtimeInputs = [pkgs.coreutils pkgs.findutils pkgs.gnused pkgs.util-linux pkgs.systemd config.services.postgresql.package] ++ lib.optional synthetic seed;
    text =
      ''
        TARGET=${cfg.release.revision}
        MIGRATIONS_KNOWN=${
          if cfg.release.migrations == null
          then "0"
          else "1"
        }
        MIGRATIONS=(${lib.escapeShellArgs (
          if cfg.release.migrations == null
          then []
          else cfg.release.migrations
        )})
        SYNTHETIC=${
          if synthetic
          then "1"
          else "0"
        }
      ''
      + builtins.readFile ./website-environment/release.sh;
  };
in {
  imports = [./website-gateway.nix ./identity.nix ./backup.nix];
  options.terrace.websiteEnvironment = {
    kind = lib.mkOption {
      type = lib.types.enum ["production" "staging" "sandbox"];
      description = "Production holds real data and never generates its own secrets; the others are synthetic only.";
    };
    label = lib.mkOption {
      type = lib.types.strMatching "[a-z][a-z0-9-]*";
      description = "Environment name, shown in the X-Terrace-Environment header.";
    };
    hostnames = lib.genAttrs ["web" "cms" "identity"] (name:
      lib.mkOption {
        type = lib.types.str;
        description = "Public ${name} hostname (platform/website-hostnames.nix).";
      });
    release = lib.mkOption {
      type = lib.types.raw;
      description = "Verified release from website-release.nix: web, cms, revision, node, migrations (null: unknown) and optionally nodePackage.";
    };
    contract = lib.mkOption {
      type = lib.types.package;
      description = "TFC realm producer (identity-contract.nix).";
    };
    privateCA = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Trust tls/ca.pem inside this environment, for certificates that no public CA issued.";
    };
    gatewayNetwork = lib.mkOption {
      type = lib.types.str;
      description = "Network the host router connects from; only it may state the client address.";
    };
    backup = lib.mkOption {
      type = lib.types.nullOr (lib.types.submodule {
        options = {
          repository = lib.mkOption {
            type = lib.types.strMatching "sftp:.+";
            description = "This environment's own restic SFTP repository.";
          };
          knownHosts = lib.mkOption {
            type = lib.types.lines;
            description = "Pinned known_hosts lines of the SFTP server.";
          };
          port = lib.mkOption {
            type = lib.types.port;
            default = 22;
            description = "SFTP port.";
          };
        };
      });
      default = null;
      description = "Off-site backup. Reads backup/password and backup/ssh-key from the environment directory.";
    };
    syntheticForTest = lib.mkOption {
      type = lib.types.bool;
      default = false;
      internal = true;
      description = "VM tests only: give a production instance synthetic accounts.";
    };
  };
  config = {
    boot.isContainer = true;
    system.stateVersion = lib.mkDefault "26.05";
    documentation.enable = false;
    nix.enable = false;
    networking = {
      hostName = lib.mkDefault cfg.label;
      useDHCP = false;
      useHostResolvConf = false;
      # Server-to-server calls to the public origins stay inside the environment.
      hosts."127.0.0.1" = names;
    };
    services.nginx = {
      defaultListen = [
        {
          addr = "0.0.0.0";
          port = 443;
          ssl = true;
          proxyProtocol = true;
        }
        {
          addr = "127.0.0.1";
          port = 443;
          ssl = true;
        }
      ];
      # The router passes the client address in the PROXY header, so the website's per-address limits keep working.
      commonHttpConfig = ''
        set_real_ip_from ${cfg.gatewayNetwork};
        real_ip_header proxy_protocol;
      '';
    };
    services.postgresql.package = pkgs.postgresql_18;
    terrace.website =
      {
        enable = true;
        webPackage = cfg.release.web;
        cmsPackage = cfg.release.cms;
        inherit (cfg.release) revision;
        nodeVersion = cfg.release.node;
        inputFiles = {
          cms = "${inputs}/cms.env";
          web = "${inputs}/web.env";
        };
      }
      // lib.optionalAttrs (cfg.release ? nodePackage) {inherit (cfg.release) nodePackage;};
    terrace.websiteGateway = {
      enable = true;
      webHostname = cfg.hostnames.web;
      cmsHostname = cfg.hostnames.cms;
      certificateFile = "${root}/tls/cert.pem";
      certificateKeyFile = "${root}/tls/key.pem";
      extraHeaders =
        {X-Terrace-Environment = cfg.label;}
        // lib.optionalAttrs (cfg.kind != "production") {X-Robots-Tag = "noindex, nofollow";};
    };
    terrace.identity = {
      enable = true;
      hostname = cfg.hostnames.identity;
      realmFile = "${inputs}/terrace-realm.json";
      databasePasswordFile = "${inputs}/db-password";
      certificateFile = "${root}/tls/cert.pem";
      certificateKeyFile = "${root}/tls/key.pem";
    };
    systemd.services = {
      # `systemctl reload nginx` then serves a renewed certificate without a restart.
      nginx.serviceConfig.RefreshOnReload = "credentials";
      terrace-environment-inputs = {
        description = "Private inputs of this website environment";
        requiredBy = ["terrace-website-inputs.service" "keycloak.service" "keycloakPostgreSQLInit.service" "nginx.service"];
        path = [pkgs.coreutils pkgs.util-linux];
        before = ["terrace-website-inputs.service" "keycloak.service" "keycloakPostgreSQLInit.service" "nginx.service"];
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          UMask = "0077";
        };
        script = ''
          if ! test -d ${inputs}; then
            ${
            if cfg.kind == "production"
            then ''
              echo 'Production inputs are missing. Run `terrace-environment init ${cfg.label}` on the host.' >&2
              exit 1
            ''
            else ''
              # In a sandbox the realm producer is unmerged code: run it without privileges and take only the expected plain files.
              install -d -m 0700 -o nobody -g nogroup ${work}
              cd ${work}
              setpriv --reuid=nobody --regid=nogroup --clear-groups --no-new-privs --inh-caps=-all --bounding-set=-all env -i ${generate}
              rm -rf ${inputs}.new
              install -d -m 0700 ${inputs}.new
              for file in cms.env web.env db-password terrace-realm.json credentials.json keycloak.env; do
                # Read without privileges too: a planted link then reaches nothing that only root may read.
                if test -L ${work}/inputs || test -L ${work}/inputs/$file || ! test -f ${work}/inputs/$file; then
                  echo "The realm producer did not write a plain $file." >&2
                  exit 1
                fi
                setpriv --reuid=nobody --regid=nogroup --clear-groups cat ${work}/inputs/$file >${inputs}.new/$file
                chmod 0400 ${inputs}.new/$file
              done
              rm -rf ${work}
              mv ${inputs}.new ${inputs}
            ''
          }
          fi
          for file in cert.pem key.pem; do
            test -f ${root}/tls/$file || { echo "Missing TLS file $file." >&2; exit 1; }
          done
          ${lib.optionalString cfg.privateCA "install -m 0444 ${root}/tls/ca.pem ${authority}"}
        '';
      };
      # One-use administrator that the seed step deletes; the file is absent in production.
      keycloak.serviceConfig.EnvironmentFile = lib.mkIf synthetic "-${inputs}/keycloak.env";
      terrace-cms = application;
      terrace-web = application;
      terrace-cms-sweep = application;
      terrace-cms-migrate.environment = trust;
    };
    environment.systemPackages = [release] ++ lib.optionals synthetic [protocol seed];
    environment.etc."terrace/backup/known-hosts" = lib.mkIf (cfg.backup != null) {text = cfg.backup.knownHosts + "\n";};
    terrace.backup = lib.mkIf (cfg.backup != null) {
      enable = true;
      postgresql.databases = ["keycloak"];
      extraPaths.environment-inputs = inputs;
      targets.primary = {
        enable = true;
        inherit (cfg.backup) repository;
        passwordFile = "${root}/backup/password";
        sftp = {
          identityFile = "${root}/backup/ssh-key";
          knownHostsFile = "/etc/terrace/backup/known-hosts";
          inherit (cfg.backup) port;
        };
      };
    };
  };
}
