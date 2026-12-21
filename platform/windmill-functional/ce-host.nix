# Host module for the disposable official CE comparison only.
{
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
  image = "${pin.imageName}:${pin.version}";
  imageFile = import ../windmill/image.nix {inherit pkgs pin;};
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
  ready = "/run/terrace-windmill-ready";
  programs = pkgs.runCommand "terrace-windmill-ce-proof-programs" {} ''
    mkdir -p "$out"
    cp ${./ce_recovery.py} "$out/ce_recovery.py"
    cp ${./upgrade.py} "$out/upgrade.py"
    cp ${../windmill/recovery.py} "$out/recovery.py"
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

  virtualisation.oci-containers.containers = {
    terrace-ce-windmill-server = candidate originalServer;
    terrace-ce-windmill-worker =
      candidate originalWorker
      // {
        extraOptions =
          lib.subtractLists (workerMounts {image = originalWorker.image;}) originalWorker.extraOptions
          ++ workerMounts {inherit image;};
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
      preStart = "rm -f ${ready}";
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
      serviceConfig =
        limits
        // {
          inherit (bootstrap) Type ExecStart ExecStopPost TimeoutStartSec;
        };
    };
  };
}
