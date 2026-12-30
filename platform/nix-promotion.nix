# terrace-promote: move Windmill, Documenso and Vaultwarden from the official
# artifacts to the Nix-built ones, one at a time, with a way back
# (docs/nix-promotion.md). Enabling it restarts them once and changes no artifact.
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.terrace.promotion;
  gate = "/var/lib/terrace-promotion-gate";
  inherit (config.terrace) documenso vaultwarden windmill backup;
  containers = config.virtualisation.oci-containers.containers;
  webVault = config.services.vaultwarden.webVaultPackage;
  runtime = nix:
    if nix
    then "nix"
    else "official";
  # What this system runs. The command compares the running and the wanted system by it.
  services =
    lib.optionalAttrs vaultwarden.enable {
      vaultwarden = {
        runtime = runtime ("${webVault}" == "${import ./vaultwarden/web-source.nix}");
        inherit (vaultwarden) hostname port;
        inputs = vaultwarden.inputsDirectory;
        artifacts = ["${webVault}"];
        # Nix has always built the server. A promotion must not change it.
        fixed = "${config.services.vaultwarden.package}";
      };
    }
    // lib.optionalAttrs documenso.enable {
      documenso = {
        runtime = runtime (documenso.runtime == "source");
        inherit (documenso) hostname port;
        inputs = documenso.inputsDirectory;
        artifacts = ["${containers.terrace-documenso.imageFile}"];
        inherit (containers.terrace-documenso) image;
        containers = ["terrace-documenso"];
        fixed = "";
      };
    }
    // lib.optionalAttrs windmill.enable {
      windmill = {
        runtime = runtime windmill.sourceBuild.enable;
        inherit (windmill) hostname port jobRetentionDays;
        inputs = windmill.inputsDirectory;
        artifacts = ["${containers.terrace-windmill-server.imageFile}"];
        inherit (containers.terrace-windmill-server) image;
        containers = ["terrace-windmill-server" "terrace-windmill-worker"];
        fixed = "";
      };
    };
  local = lib.mapAttrsToList (_: service: service.hostname) services ++ lib.optional config.terrace.identity.enable cfg.identityHostname;
  monitorTools = import ./monitor-tools.nix {
    inherit pkgs;
    inherit (config.terrace.monitor) source;
  };
  settings = pkgs.writeText "terrace-promote.json" (builtins.toJSON {
    inherit (cfg) identityHostname canaryFile deadlineMinutes gateMaxAgeDays;
    inherit services;
    authority = cfg.identityCaFile;
    addresses = lib.genAttrs local (_: "127.0.0.1");
    backupTarget = cfg.backupTarget;
    backupPaths = lib.attrValues backup.extraPaths ++ lib.attrValues backup.media;
    extraChecks = map toString cfg.extraChecks;
    monitor =
      ["${pkgs.python3}/bin/python3" "-B" "${monitorTools}/monitor_units.py" "--monitor" config.terrace.monitor.name]
      ++ lib.concatMap (unit: ["--unit" unit]) config.terrace.monitor.serviceUnits;
  });
  programs = pkgs.runCommand "terrace-promote-programs" {} ''
    mkdir $out
    cp ${./nix-promotion/promote.py} $out/promote.py
    cp ${./nix-promotion/checks.py} $out/checks.py
    cp ${./nix-migration/retained.py} $out/retained.py
    cp ${./windmill/recovery.py} $out/recovery.py
  '';
  command = pkgs.writeShellScriptBin "terrace-promote" ''
    export PATH=${lib.makeBinPath [config.services.postgresql.package config.nix.package config.virtualisation.podman.package config.systemd.package pkgs.coreutils pkgs.util-linux]}:/run/current-system/sw/bin
    exec ${pkgs.python3}/bin/python3 -B ${programs}/promote.py ${settings} "$@"
  '';
  hold = name: ''
    # While ${name} is being promoted only terrace-promote may reach it, with a random name of one attempt.
    set $terrace_closed "";
    if (-f ${gate}/hold/${name}) { set $terrace_closed 1; }
    set $terrace_pass none;
    if ($http_x_terrace_promotion ~ "^[0-9a-f]{64}$") { set $terrace_pass $http_x_terrace_promotion; }
    if (-f ${gate}/pass/$terrace_pass) { set $terrace_closed ""; }
    if ($terrace_closed) { return 503; }
  '';
  writers = {
    vaultwarden = ["vaultwarden" "terrace-vaultwarden-guard" "terrace-vaultwarden-bootstrap"];
    documenso = ["terrace-documenso"];
    windmill = ["podman-terrace-windmill-server" "podman-terrace-windmill-worker"];
  };
in {
  imports = [./documenso.nix ./vaultwarden.nix ./windmill.nix ./identity.nix];
  options.terrace.promotion = {
    enable = lib.mkEnableOption "the terrace-promote command and its gates";
    identityHostname = lib.mkOption {
      type = lib.types.str;
      default = config.terrace.identity.hostname;
      defaultText = lib.literalExpression "config.terrace.identity.hostname";
      description = "Public name of the identity provider.";
    };
    identityCaFile = lib.mkOption {
      type = lib.types.str;
      default = "/etc/ssl/certs/ca-certificates.crt";
      description = "Certificate authorities the checks trust.";
    };
    backupTarget = lib.mkOption {
      type = lib.types.str;
      description = "The terrace.backup target that receives and returns the snapshot.";
    };
    canaryFile = lib.mkOption {
      type = lib.types.strMatching "/.*";
      default = "/var/lib/terrace-promotion-inputs/account.json";
      description = "Root-only file (0400) with username, password and email of the test account.";
    };
    deadlineMinutes = lib.mkOption {
      type = lib.types.ints.between 5 720;
      default = 60;
      description = "Longest time from closing the service to its last check. After it the official service comes back.";
    };
    gateMaxAgeDays = lib.mkOption {
      type = lib.types.ints.between 1 30;
      default = 7;
      description = "Oldest release gate result that still counts.";
    };
    extraChecks = lib.mkOption {
      type = lib.types.listOf lib.types.path;
      default = [];
      description = ''
        Programs run with the service name after every start. A failure sends the service back.
        The service is still closed then: a request to its public name needs the header
        X-Terrace-Promotion with the value of the environment variable TERRACE_PROMOTION_PASS.
      '';
    };
  };
  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = backup.enable && backup.targets.${cfg.backupTarget}.enable or false;
        message = "terrace.promotion needs an enabled terrace.backup target for its snapshot.";
      }
    ];
    environment.systemPackages = [command];
    environment.etc."terrace/promotion.json".text = builtins.toJSON {
      schema = 1;
      inherit (config.networking) hostName;
      inherit services;
    };
    systemd.tmpfiles.rules = [
      # The restore helper's own user must pass through to its throwaway cluster.
      "d /var/lib/terrace-promotion 0711 root root -"
      "d ${gate} 0755 root root -"
      "d ${gate}/hold 0755 root root -"
      "d ${gate}/block 0755 root root -"
      # Enter but not list: the names in it open a closed service.
      "d ${gate}/pass 0711 root root -"
    ];
    services.nginx.virtualHosts = lib.mapAttrs' (name: service:
      lib.nameValuePair service.hostname {extraConfig = hold name;})
    services;
    # A half-promoted service stays off, also after a reboot, until the command starts it.
    systemd.services = lib.listToAttrs (lib.concatMap (name:
      map (unit: lib.nameValuePair unit {unitConfig.ConditionPathExists = ["!${gate}/block/${name}"];}) writers.${name})
    (lib.attrNames services));
  };
}
