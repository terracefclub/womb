# Local monitoring cycle for a Terrace host: one incident per declared service,
# a failed-unit catch-all, host health and disk capacity, delivered to an
# operator-run receiver. Off by default; see docs/monitor-host.md.
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.terrace.monitor;
  present = builtins.pathExists (cfg.source + "/monitor_units.py");
  # Every enabled Terrace module contributes its units.
  catalogue = import ./monitor-units.nix;
  on = path: lib.attrByPath (path ++ ["enable"]) false config;
  serviceUnits = lib.concatLists [
    (lib.concatMap (name: lib.optionals (on ["terrace" name]) catalogue.${name}) ["identity" "website" "websiteGateway" "windmill" "documenso" "vaultwarden" "singleNode" "relay"])
    (lib.optionals (on ["terrace" "demos"] && config.terrace.demos.homeAssistant.enable) catalogue.homeAssistant)
    (lib.optionals (on ["terrace" "demos"] && config.terrace.demos.frigate.enable) catalogue.frigate)
    (lib.optionals (on ["services" "tailscale"]) catalogue.tailnet)
  ];
  # Only the programs the cycle needs, so unrelated tool changes do not rebuild hosts.
  tools = pkgs.runCommand "terrace-monitor-tools" {} ''
    mkdir -p "$out"
    cp ${cfg.source + "/https_probe.py"} "$out/https_probe.py"
    cp ${cfg.source + "/monitor_capacity.py"} "$out/monitor_capacity.py"
    cp ${cfg.source + "/monitor_deliver.py"} "$out/monitor_deliver.py"
    cp ${cfg.source + "/monitor_incidents.py"} "$out/monitor_incidents.py"
    cp ${cfg.source + "/monitor_units.py"} "$out/monitor_units.py"
  '';
  arguments =
    ["--monitor" cfg.name "--state" "/var/lib/terrace-monitor/check.state"]
    ++ lib.concatMap (unit: ["--unit" unit]) cfg.units
    ++ lib.optionals (cfg.healthCommand != null) ["--health-command" cfg.healthCommand]
    ++ lib.optionals (cfg.deliveryConfig != null) ["--delivery-config" cfg.deliveryConfig]
    ++ lib.optional cfg.heartbeat "--heartbeat";
in {
  options.terrace.monitor = {
    enable = lib.mkEnableOption "the local Terrace monitoring cycle";
    source = lib.mkOption {
      type = lib.types.path;
      default = ../tools;
      internal = true;
      description = "Directory of the monitoring programs. A `path:` reference to platform/ alone does not contain it.";
    };
    name = lib.mkOption {
      type = lib.types.strMatching "[a-z][a-z0-9-]{0,31}";
      default = config.networking.hostName;
      defaultText = lib.literalExpression "config.networking.hostName";
      description = "Monitor identity the receiver knows this host by.";
    };
    units = lib.mkOption {
      type = lib.types.listOf (lib.types.strMatching "[a-z][a-z0-9-]{0,63}");
      default = [];
      apply = lib.unique;
      description = "Services (without .service) that must be active. Enabled Terrace services are listed automatically.";
    };
    healthCommand = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Host health program, run with the argument `health`.";
    };
    deliveryConfig = lib.mkOption {
      type = lib.types.nullOr (lib.types.strMatching "/.*");
      default = null;
      description = "Root-only delivery configuration outside the store (docs/monitor-delivery.md). Without it events stay queued on the host.";
    };
    serviceUnits = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      readOnly = true;
      internal = true;
      default = lib.unique serviceUnits;
      description = "What switching monitoring on watches, from the enabled Terrace services.";
    };
    heartbeat = lib.mkEnableOption "a heartbeat to the observer after each good cycle (needs deliveryConfig)";
    interval = lib.mkOption {
      type = lib.types.str;
      default = "1min";
      description = "Time between cycles (systemd time span).";
    };
  };

  config = lib.mkIf cfg.enable {
    # Merged with the operator's own units, never replaced by them.
    terrace.monitor.units = serviceUnits;

    assertions = [
      {
        assertion = present;
        message = "terrace.monitor: the programs are missing. Reference the platform flake through the repository (git+...?dir=platform), not a bare path: to platform/.";
      }
      {
        assertion = !cfg.heartbeat || cfg.deliveryConfig != null;
        message = "terrace.monitor.heartbeat needs deliveryConfig.";
      }
      {
        # No units is valid: a specialisation may switch every service off while
        # failed units, host health and disk capacity stay watched.
        assertion = lib.length cfg.units < 32;
        message = "terrace.monitor watches at most 31 units.";
      }
      {
        # The store is world-readable; ProtectHome hides /root and /home from the unit.
        assertion = cfg.deliveryConfig == null || !(lib.any (prefix: lib.hasPrefix prefix cfg.deliveryConfig) ["${builtins.storeDir}/" "/root/" "/home/"]);
        message = "terrace.monitor.deliveryConfig must not be in the store, /root or /home.";
      }
    ];
    systemd.services.terrace-monitor = {
      description = "Terrace monitoring cycle";
      path = [config.systemd.package];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${pkgs.python3}/bin/python3 -B ${tools}/monitor_units.py ${lib.escapeShellArgs arguments}";
        StateDirectory = "terrace-monitor";
        StateDirectoryMode = "0700";
        UMask = "0077";
        PrivateTmp = true;
        ProtectHome = true;
        NoNewPrivileges = true;
        TimeoutStartSec = "3min";
      };
    };
    systemd.timers.terrace-monitor = {
      description = "Terrace monitoring cycle";
      wantedBy = ["timers.target"];
      timerConfig = {
        OnActiveSec = cfg.interval;
        OnUnitActiveSec = cfg.interval;
        AccuracySec = "1s";
      };
    };
  };
}
