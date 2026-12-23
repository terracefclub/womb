# Host module for the disposable 1.917.0 native sign-in comparisons.
{sourceKeycloakImage ? null}: {
  config,
  lib,
  pkgs,
  ...
}: let
  pin = {
    imageName = "ghcr.io/windmill-labs/windmill";
    version = "1.917.0";
    imageDigest = "sha256:e4aa3beab8029de383163c15d13cfc36218c19f93328a6b25fdbbda9d31b09b6";
    archiveHash = "sha256-Z9gCQwGGxyJvTGqtOT/heY1gvxASnPZDqr2jpgi8DHQ=";
  };
  sourceKeycloak = sourceKeycloakImage != null;
  image =
    if sourceKeycloak
    then "terrace/windmill:${pin.version}"
    else "${pin.imageName}:${pin.version}";
  imageFile =
    if sourceKeycloak
    then sourceKeycloakImage
    else import ../windmill/image.nix {inherit pkgs pin;};
  original = config.virtualisation.oci-containers.containers;
  originalServer = original.terrace-windmill-server;
  originalWorker = original.terrace-windmill-worker;
  candidate = base: {
    inherit image imageFile;
    inherit (base) environment extraOptions privileged user volumes;
    autoStart = false;
    pull = "never";
  };
  workerMounts = import ../windmill/worker-mounts.nix;
  server = "podman-terrace-ce-windmill-server.service";
  migration = "podman-terrace-ce-windmill-migrate.service";
  originalWriters = [
    "podman-terrace-windmill-server.service"
    "podman-terrace-windmill-worker.service"
    "terrace-windmill-migrate.service"
  ];
  originalUnit = config.systemd.services.podman-terrace-windmill-server;
  databaseDeps = originalUnit.requires;
  limits =
    lib.getAttrs ["LogNamespace" "UMask" "MemoryMax" "CPUQuota" "TasksMax" "RestartSec"] originalUnit.serviceConfig
    // {
      TimeoutStartSec = lib.mkForce originalUnit.serviceConfig.TimeoutStartSec;
      TimeoutStopSec = lib.mkForce originalUnit.serviceConfig.TimeoutStopSec;
      Restart = lib.mkForce "no";
    };
  bootstrap = config.systemd.services.terrace-windmill-bootstrap.serviceConfig;
  gateway = config.services.nginx.virtualHosts.${config.terrace.windmill.hostname}.locations."/";
  loginAudit = import ../windmill/login-audit.nix {
    inherit pkgs;
    postgresql = config.services.postgresql.package;
  };
  subjectsMount = "/run/terrace-keycloak-subjects";
  ready = "/run/terrace-windmill-ready";
  programs = pkgs.runCommand "terrace-windmill-ce-proof-programs" {} ''
    mkdir -p "$out"
    cp ${./ce_recovery.py} "$out/ce_recovery.py"
    cp ${./upgrade.py} "$out/upgrade.py"
    cp ${../windmill/recovery.py} "$out/recovery.py"
    ${lib.optionalString sourceKeycloak ''
      cp ${./source_subjects.py} "$out/source_subjects.py"
      cp ${./source_callback_logs.py} "$out/source_callback_logs.py"
    ''}
  '';
in {
  assertions = [
    {
      assertion = config.terrace.windmill.port == 18001;
      message = "Windmill CE comparison expects the existing Windmill listener on port 18001.";
    }
  ];

  virtualisation.diskSize = lib.mkForce 24576;
  virtualisation.qemu.options = ["-fw_cfg" "name=opt/terrace-windmill-upgrade,string=synthetic-windmill-upgrade-v1"];
  boot.kernelModules = ["qemu_fw_cfg"];
  environment.systemPackages = [pkgs.python3 config.services.postgresql.package];
  environment.etc."windmill-ce".source = programs;

  services.nginx.virtualHosts.${config.terrace.windmill.hostname}.locations."= /user/login_callback/keycloak" = lib.mkIf sourceKeycloak {
    inherit (gateway) proxyPass recommendedProxySettings;
    extraConfig =
      gateway.extraConfig
      + ''
        error_log /dev/null crit;
        add_header Referrer-Policy "no-referrer" always;
      '';
  };

  virtualisation.oci-containers.containers = {
    terrace-ce-windmill-server =
      candidate originalServer
      // lib.optionalAttrs sourceKeycloak {
        volumes = originalServer.volumes ++ ["/var/lib/terrace-windmill-source-subjects/active:${subjectsMount}:ro"];
        environment =
          originalServer.environment
          // {
            TERRACE_WINDMILL_KEYCLOAK_ISSUER = "https://${config.terrace.identity.hostname}/realms/terrace";
            TERRACE_WINDMILL_KEYCLOAK_SUBJECTS_FILE = "${subjectsMount}/subjects.json";
            DISABLE_RESPONSE_LOGS = "true";
          };
      };
    terrace-ce-windmill-worker =
      candidate originalWorker
      // {
        extraOptions =
          lib.subtractLists (workerMounts {image = originalWorker.image;}) originalWorker.extraOptions
          ++ (
            if sourceKeycloak
            then ["--tmpfs=/tmp:rw,nodev,nosuid,mode=1777,size=512m,notmpcopyup"]
            else workerMounts {inherit image;}
          );
      };
    terrace-ce-windmill-migrate =
      candidate originalServer
      // {
        environment =
          removeAttrs originalServer.environment ["SKIP_MIGRATION"]
          // {
            PORT = "18003";
          };
      };
  };

  systemd.services = {
    podman-terrace-ce-windmill-server = {
      requires = databaseDeps;
      after = originalUnit.after ++ originalWriters ++ [migration];
      conflicts = originalWriters ++ [migration];
      bindsTo = originalUnit.bindsTo;
      serviceConfig = limits;
      preStart = "rm -f ${ready}" + lib.optionalString sourceKeycloak "\n${loginAudit.setup}\n";
      postStop = "rm -f ${ready}";
    };
    podman-terrace-ce-windmill-worker = {
      requires = [server];
      after = [server];
      bindsTo = [server];
      serviceConfig = limits;
    };
    podman-terrace-ce-windmill-migrate = {
      requires = databaseDeps;
      after = originalUnit.after ++ originalWriters;
      conflicts = originalWriters;
      bindsTo = originalUnit.bindsTo;
      serviceConfig = limits;
      preStart = "rm -f ${ready}";
    };
    terrace-ce-windmill-bootstrap = {
      requires = [server];
      after = [server];
      bindsTo = [server];
      partOf = [server];
      environment = lib.optionalAttrs sourceKeycloak {TERRACE_WINDMILL_VERIFY_AUTO_INVITE_ONLY = "1";};
      serviceConfig =
        limits
        // {
          inherit (bootstrap) Type ExecStart ExecStopPost TimeoutStartSec;
        };
    };
  };
}
