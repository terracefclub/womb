# Pull-request sandboxes on a website-environments host (docs/website-environments.md).
# They are created at run time by `terrace-sandbox` from prebuilt closures, with a
# hard cap, and a timer destroys whatever is idle, too old, unfinished or unknown.
{
  config,
  lib,
  pkgs,
  ...
}: let
  environments = config.terrace.websiteEnvironments;
  cfg = environments.sandboxes;
  command = pkgs.writeShellApplication {
    name = "terrace-sandbox";
    runtimeInputs = [pkgs.python3 pkgs.coreutils pkgs.curl pkgs.e2fsprogs pkgs.iproute2 pkgs.systemd pkgs.nixos-container];
    text = ''
      export TERRACE_SANDBOX_SETTINGS=${pkgs.writeText "terrace-sandboxes.json" (builtins.toJSON {
        inherit (environments) sandboxDomain;
        inherit (cfg) max tlsDirectory;
        idleSeconds = cfg.idleHours * 3600;
        maxAgeSeconds = cfg.maxAgeHours * 3600;
        createSeconds = 1800;
      })}
      exec python3 -B ${./website-sandbox/terrace_sandbox.py} "$@"
    '';
  };
in {
  options.terrace.websiteEnvironments.sandboxes = {
    enable = lib.mkEnableOption "pull-request sandboxes on this host";
    max = lib.mkOption {
      type = lib.types.ints.between 1 10;
      default = 3;
      description = "Hard cap on sandboxes. Creation above it is refused; nothing is evicted.";
    };
    idleHours = lib.mkOption {
      type = lib.types.ints.between 1 168;
      default = 12;
      description = "Destroy a sandbox this long after its last connection.";
    };
    maxAgeHours = lib.mkOption {
      type = lib.types.ints.between 1 336;
      default = 72;
      description = "Destroy a sandbox this long after its creation, used or not.";
    };
    memoryMax = lib.mkOption {
      type = lib.types.str;
      default = "5G";
      description = "Memory limit of one sandbox.";
    };
    tlsDirectory = lib.mkOption {
      type = lib.types.str;
      default = "${environments.stateDirectory}/sandbox-tls";
      defaultText = lib.literalExpression ''"''${stateDirectory}/sandbox-tls"'';
      description = "Root-only directory with cert.pem and key.pem for *.<sandboxDomain> (and ca.pem for a private CA).";
    };
    ciKeys = lib.mkOption {
      type = lib.types.listOf (lib.types.strMatching "(ssh|ecdsa)-[a-z0-9-]+ [A-Za-z0-9+/=]+( [^\n\"]*)?");
      default = [];
      description = "Public keys of the website's CI. They log in as root and are limited to the sandbox copy, create, check, list and destroy commands. Since they choose what a sandbox runs, treat them as root on this machine.";
    };
    allowBesideProduction = lib.mkOption {
      type = lib.types.bool;
      default = false;
      internal = true;
      description = "VM test only. Sandboxes run unmerged code and never share a real host with production.";
    };
  };
  config = lib.mkIf (environments.enable && cfg.enable) {
    assertions = [
      {
        assertion = cfg.allowBesideProduction || lib.all (instance: instance.kind != "production") (lib.attrValues environments.instances);
        message = "Pull-request sandboxes run unmerged code and must not share a host with production.";
      }
      {
        assertion = cfg.ciKeys == [] || environments.instances == {};
        message = "A CI key is as good as root on the sandbox machine, so that machine must carry no other environment.";
      }
    ];
    environment.systemPackages = [command];
    services.openssh.enable = lib.mkIf (cfg.ciKeys != []) true;
    users.users.root.openssh.authorizedKeys.keys = map (key: ''restrict,command="/run/current-system/sw/bin/terrace-sandbox ssh" ${key}'') cfg.ciKeys;
    # Every update delivers a new closure; destroyed sandboxes leave theirs unreferenced.
    nix.gc.automatic = lib.mkDefault true;
    systemd.tmpfiles.rules = [
      "d ${cfg.tlsDirectory} 0700 root root - -"
      # Routes hold public names only; nginx reads them as its own account.
      "d /var/lib/terrace-sandboxes 0755 root root - -"
      "d /var/lib/terrace-sandboxes/routes 0755 root root - -"
      "d /var/lib/terrace-sandboxes/state 0700 root root - -"
    ];
    terrace.websiteEnvironments.extraRoutes = "/var/lib/terrace-sandboxes/routes/*.conf";
    # Only the time of each sandbox connection, for the idle limit: no address, no path.
    services.nginx.streamConfig = lib.mkBefore ''
      map $ssl_preread_server_name $terrace_sandbox {
        default "";
        include /var/lib/terrace-sandboxes/routes/*.activity;
      }
      log_format terrace_sandbox '$msec';
      access_log /var/log/nginx/sandbox-$terrace_sandbox.log terrace_sandbox if=$terrace_sandbox;
    '';
    systemd.services = {
      # The template unit that run-time containers use.
      "container@".serviceConfig = {
        TimeoutStartSec = lib.mkForce "15min";
        MemoryMax = cfg.memoryMax;
        CPUWeight = 20;
      };
      terrace-sandbox-reap = {
        description = "Destroy idle, old, unfinished and unknown website sandboxes";
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "${command}/bin/terrace-sandbox reap";
        };
      };
    };
    systemd.timers.terrace-sandbox-reap = {
      wantedBy = ["timers.target"];
      timerConfig = {
        OnBootSec = "2min";
        OnUnitActiveSec = "10min";
      };
    };
  };
}
