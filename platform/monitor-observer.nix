# The independent observer: receives events and heartbeats from monitored hosts,
# alerts when one goes silent, and hands events to a pluggable destination.
# Run it on a different machine from the hosts it watches (docs/monitor-host.md).
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.terrace.monitorObserver;
  present = builtins.pathExists (cfg.source + "/monitor_sink.py");
  tools = pkgs.runCommand "terrace-monitor-observer-tools" {} ''
    mkdir -p "$out"
    ${lib.concatMapStrings (name: ''
      cp ${cfg.source + "/${name}.py"} "$out/${name}.py"
    '') ["https_probe" "monitor_capacity" "monitor_deliver" "monitor_incidents" "monitor_receive" "monitor_sink"]}
  '';
in {
  imports = [./security-fixes/module.nix];

  options.terrace.monitorObserver = {
    enable = lib.mkEnableOption "the Terrace monitoring observer";
    source = lib.mkOption {
      type = lib.types.path;
      default = ../tools;
      internal = true;
    };
    port = lib.mkOption {
      type = lib.types.port;
      default = 9444;
    };
    certificateFile = lib.mkOption {type = lib.types.str;};
    keyFile = lib.mkOption {type = lib.types.str;};
    tokenDirectory = lib.mkOption {
      type = lib.types.str;
      description = "Root-only directory with one bearer file per watched host, named after its monitor.";
    };
    maxAge = lib.mkOption {
      type = lib.types.ints.positive;
      default = 300;
      description = "Seconds without a heartbeat before the host is reported silent.";
    };
    interval = lib.mkOption {
      type = lib.types.ints.positive;
      default = 30;
    };
    notifyCommand = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Destination: a program given one JSON event on stdin, exit 0 once accepted. Null writes events to the journal.";
    };
    openFirewall = lib.mkEnableOption "the observer port in the firewall";
  };

  config = lib.mkIf cfg.enable {
    system.terraceSecurityFixes.enable = true;
    assertions = [
      {
        assertion = present;
        message = "terrace.monitorObserver: the programs are missing. Reference the platform flake through the repository (git+...?dir=platform), not a bare path: to platform/.";
      }
    ];
    networking.firewall.allowedTCPPorts = lib.optional cfg.openFirewall cfg.port;
    systemd.services.terrace-monitor-observer = {
      description = "Terrace monitoring observer";
      wantedBy = ["multi-user.target"];
      after = ["network.target"];
      serviceConfig = {
        ExecStart = "${pkgs.python3}/bin/python3 -B ${tools}/monitor_sink.py ${lib.escapeShellArgs ([
            "--port"
            (toString cfg.port)
            "--certificate"
            cfg.certificateFile
            "--key"
            cfg.keyFile
            "--tokens"
            cfg.tokenDirectory
            "--state"
            "/var/lib/terrace-monitor-observer"
            "--max-age"
            (toString cfg.maxAge)
            "--interval"
            (toString cfg.interval)
          ]
          ++ lib.optionals (cfg.notifyCommand != null) ["--notify" cfg.notifyCommand])}";
        StateDirectory = "terrace-monitor-observer";
        StateDirectoryMode = "0700";
        UMask = "0077";
        Restart = "always";
        RestartSec = "5s";
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        NoNewPrivileges = true;
      };
    };
  };
}
