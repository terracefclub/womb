# Documenso, Windmill and Vaultwarden on the production app host, as the Nix builds, signed in to
# through the host's own Keycloak. Imported by app.nix. docs/production-profile.md, "Applications".
#
# Their inputs are composed in memory from the delivered secrets; nothing of them is a file an
# operator edits. Each service starts only for a release `terrace-applications apply` migrated.
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.terrace.production;
  inherit (cfg) app;
  apps = app.applications;
  inputs = "/run/terrace-application-inputs";
  state = "/var/lib/terrace-applications";
  bindings = "/var/lib/terrace-windmill-bindings";
  settings = pkgs.writeText "terrace-application-settings.json" (builtins.toJSON {
    issuer = "https://${app.identityHostname}/realms/terrace";
    windmill = "https://${apps.automationHostname}";
    vaultwarden = "https://${apps.vaultHostname}";
  });
  # One marker per release: a system with another release skips the service instead of failing.
  marker = name: "${state}/${name}-${builtins.substring 0 16 (builtins.hashString "sha256" (builtins.unsafeDiscardStringContext config.terrace.${name}.releaseIdentity))}";
  # The directories a backup holds for one application (a name's prefix says which).
  files = name: toString (lib.attrValues (lib.filterAttrs (key: _: lib.hasPrefix "${name}-" key) config.terrace.backup.extraPaths));
  certificate = {
    certificateFile = cfg.tls.certificateFile;
    certificateKeyFile = cfg.tls.keyFile;
  };
  tool = pkgs.writeShellApplication {
    name = "terrace-applications";
    runtimeInputs = [pkgs.coreutils pkgs.systemd pkgs.util-linux config.services.postgresql.package];
    text =
      ''
        adopted=/var/lib/terrace-production/adopted
        lock=/var/lib/terrace-production/deploy.lock
        backup_lock=${config.terrace.backup.releaseLock}
        state=${state}
        ready=/run/terrace-vaultwarden-state/ready
        subjects=${bindings}/subjects.json
        restore=/var/lib/terrace-restore
        dumps=/var/lib/terrace-backup/dumps/postgresql
        declare -A files=([documenso]="${files "documenso"}" [windmill]="${files "windmill"}" [vaultwarden]="${files "vaultwarden"}")
        declare -A marker=([documenso]=${marker "documenso"} [windmill]=${marker "windmill"} [vaultwarden]=${marker "vaultwarden"})
      ''
      + builtins.readFile ./applications/terrace-applications.sh;
  };
  # Only a rehearsal may bring another release with its own vault: the demonstration starts from the previous one.
  webVault =
    if cfg.instance == "rehearsal"
    then config.terrace.vaultwarden.release.webvault
    else import ../vaultwarden/web-source.nix;
  # The same for the server: the release's PostgreSQL build, whatever a module sets the package, the database
  # backend, the release or a unit's command to. An overlay on this nixpkgs' vaultwarden is not caught.
  vaultServer =
    if cfg.instance == "rehearsal"
    then config.terrace.vaultwarden.release.server
    else (import ../vaultwarden/release.nix {inherit pkgs;}).server;
  vaultwardenService = config.systemd.services.vaultwarden.serviceConfig;
in {
  imports = [../documenso.nix ../windmill.nix ../vaultwarden.nix];

  options.terrace.production.app.applications = {
    enable = lib.mkOption {
      type = lib.types.bool;
      default = cfg.instance == "production";
      defaultText = lib.literalExpression ''config.terrace.production.instance == "production"'';
      description = "Documenso, Windmill and Vaultwarden. A production host always runs them; a rehearsal may leave them out to stay small.";
    };
    documentsHostname = lib.mkOption {
      type = lib.types.str;
      default = "documents.${app.webHostname}";
      defaultText = lib.literalExpression ''"documents.''${webHostname}"'';
      description = "Public Documenso hostname.";
    };
    automationHostname = lib.mkOption {
      type = lib.types.str;
      default = "automation.${app.webHostname}";
      defaultText = lib.literalExpression ''"automation.''${webHostname}"'';
      description = "Public Windmill hostname.";
    };
    vaultHostname = lib.mkOption {
      type = lib.types.str;
      default = "vault.${app.webHostname}";
      defaultText = lib.literalExpression ''"vault.''${webHostname}"'';
      description = "Public Vaultwarden hostname.";
    };
  };

  config = lib.mkMerge [
    {
      assertions = [
        {
          assertion = cfg.instance != "production" || apps.enable;
          message = "Terrace production runs Documenso, Windmill and Vaultwarden; only a rehearsal may leave them out (terrace.production.app.applications.enable).";
        }
        {
          assertion = lib.all (name: config.terrace.${name}.enable == apps.enable) ["documenso" "windmill" "vaultwarden"];
          message = "Terrace production enables Documenso, Windmill and Vaultwarden together, through terrace.production.app.applications.enable.";
        }
      ];
    }
    (lib.mkIf apps.enable {
      assertions = [
        {
          assertion = config.terrace.documenso.runtime == "source" && config.terrace.documenso.enableSigning && config.terrace.windmill.sourceBuild.enable && config.services.vaultwarden.webVaultPackage == webVault && config.services.vaultwarden.package == vaultServer && config.terrace.vaultwarden.release.server == vaultServer && lib.all (unit: (config.systemd.services.${unit}.serviceConfig.ExecStart or null) == "${vaultServer}/bin/vaultwarden") ["vaultwarden" "terrace-vaultwarden-migration-server"];
          message = "Terrace production runs the Nix builds of Documenso (with signing), Windmill and Vaultwarden, never an upstream image or bundle.";
        }
        {
          assertion = config.terrace.documenso.inputsDirectory == "${inputs}/documenso" && config.terrace.windmill.inputsDirectory == "${inputs}/windmill" && config.terrace.vaultwarden.inputsDirectory == "${inputs}/vaultwarden";
          message = "Terrace production application inputs are composed in memory from sops-nix secrets (${inputs}), never read from a directory on disk.";
        }
        {
          # Podman otherwise writes each container's environment, secrets included, below /var/lib/containers.
          assertion = config.virtualisation.containers.storage.settings.storage.transient_store or false;
          message = "Terrace production keeps container configuration in memory (transient_store): it holds decrypted secrets.";
        }
        {
          assertion = config.systemd.sockets.podman.wantedBy == [] && !config.virtualisation.podman.dockerSocket.enable && !config.virtualisation.podman.autoPrune.enable && lib.sort lib.lessThan (lib.attrNames config.virtualisation.oci-containers.containers) == ["terrace-documenso" "terrace-windmill-server" "terrace-windmill-worker"];
          message = "Terrace production runs exactly the Documenso and Windmill containers and no podman API socket.";
        }
      ];

      terrace.production = {
        secrets.features = ["applications"];
        publicHostnames = lib.mkAfter [apps.documentsHostname apps.automationHostname apps.vaultHostname];
        writers = ["terrace-documenso" "podman-terrace-windmill-server" "podman-terrace-windmill-worker" "vaultwarden"];
        conditionalWriters = ["terrace-documenso" "podman-terrace-windmill-server" "podman-terrace-windmill-worker" "vaultwarden"];
        writerHelpers = ["terrace-application-inputs" "terrace-documenso-inputs" "terrace-documenso-image" "terrace-documenso-database" "terrace-windmill-db" "terrace-vaultwarden-inputs" "terrace-vaultwarden-database"];
        writerTimers = ["terrace-windmill-login-audit-prune"];
      };

      terrace.documenso =
        certificate
        // {
          enable = true;
          runtime = "source";
          enableSigning = true;
          hostname = apps.documentsHostname;
          inherit (app) identityHostname;
          inputsDirectory = "${inputs}/documenso";
        };
      terrace.windmill =
        certificate
        // {
          enable = true;
          sourceBuild.enable = true;
          membershipRuntime = true;
          hostname = apps.automationHostname;
          inputsDirectory = "${inputs}/windmill";
          bindingsDirectory = bindings;
        };
      terrace.vaultwarden =
        certificate
        // {
          enable = true;
          hostname = apps.vaultHostname;
          inherit (app) identityHostname;
          inputsDirectory = "${inputs}/vaultwarden";
        };
      services.vaultwarden.webVaultPackage = lib.mkForce webVault;

      # Five applications share the server: 64 MB and 40 connections are for the website and Keycloak alone.
      services.postgresql.settings = {
        max_connections = 100;
        shared_buffers = "128MB";
      };

      virtualisation.containers.storage.settings.storage.transient_store = true;
      virtualisation.podman.dns.openFirewall = false;
      systemd.sockets.podman.wantedBy = lib.mkForce [];

      systemd.tmpfiles.rules = [
        "d ${state} 0700 root root - -"
        "d ${bindings} 0700 root root - -"
        # Their services would create these only at the first `apply`, and a backup fails on a directory that is missing:
        # until then nothing on the host, the website included, would be backed up.
        "d /var/lib/terrace-documenso 0700 root root - -"
        "d /var/lib/terrace-windmill 0700 root root - -"
        "d /var/lib/vaultwarden 0700 ${vaultwardenService.User} ${vaultwardenService.Group} - -"
      ];
      terrace.backup.extraPaths.applications-state = state;
      terrace.backup.releaseLock = "/run/terrace-applications.lock";

      environment.systemPackages = [tool];
      systemd.services = lib.mkMerge [
        {
          terrace-application-inputs = {
            description = "Compose the applications' private inputs in memory from the delivered secrets";
            # Not `requires`: every push restarts sops-install-secrets, which must not restart the applications.
            wants = ["sops-install-secrets.service"];
            after = ["sops-install-secrets.service"];
            serviceConfig = {
              Type = "oneshot";
              RemainAfterExit = true;
              RuntimeDirectory = "terrace-application-inputs";
              RuntimeDirectoryMode = "0700";
              UMask = "0077";
              ExecStart = "${pkgs.python3}/bin/python3 -I -B ${./applications/inputs.py} ${settings} /run/secrets ${inputs}";
            };
          };
          terrace-vaultwarden-migration-server.environment.WEB_VAULT_FOLDER = lib.mkForce "${webVault}/share/vaultwarden/vault";
        }
        (lib.genAttrs ["terrace-documenso-inputs" "terrace-vaultwarden-inputs" "podman-terrace-windmill-server"] (_: {
          requires = ["terrace-application-inputs.service"];
          after = ["terrace-application-inputs.service"];
        }))
        # Its guard has already ended while it runs and passes on no restart, so it follows its inputs itself.
        {
          vaultwarden = {
            requires = ["terrace-vaultwarden-inputs.service"];
            after = ["terrace-vaultwarden-inputs.service"];
          };
        }
        (lib.genAttrs ["terrace-documenso-migrate" "terrace-documenso-bootstrap" "terrace-windmill-migrate" "terrace-vaultwarden-migrate" "terrace-vaultwarden-migration-server" "terrace-vaultwarden-guard" "terrace-vaultwarden-bootstrap"] (_: {serviceConfig.LimitCORE = 0;}))
        {terrace-documenso.unitConfig.ConditionPathExists = marker "documenso";}
        (lib.genAttrs ["podman-terrace-windmill-server" "podman-terrace-windmill-worker"] (_: {unitConfig.ConditionPathExists = marker "windmill";}))
        (lib.genAttrs ["vaultwarden" "terrace-vaultwarden-guard" "terrace-vaultwarden-bootstrap"] (_: {unitConfig.ConditionPathExists = marker "vaultwarden";}))
      ];
    })
  ];
}
