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
  withCI = cfg.ciKeys != [];
  command = pkgs.writeShellApplication {
    name = "terrace-sandbox";
    runtimeInputs = [config.nix.package pkgs.python3 pkgs.coreutils pkgs.curl pkgs.e2fsprogs pkgs.iproute2 pkgs.systemd pkgs.nixos-container];
    text = ''
      export TERRACE_SANDBOX_SETTINGS=${pkgs.writeText "terrace-sandboxes.json" (builtins.toJSON {
        inherit (environments) sandboxDomain;
        inherit (cfg) max tlsDirectory;
        idleSeconds = cfg.idleHours * 3600;
        maxAgeSeconds = cfg.maxAgeHours * 3600;
        # Building an upload counts too.
        createSeconds = 5400;
        # CI sends data; this host composes the system from its own copy of this repository.
        platform = "${import ./clean-source.nix ./.}";
        nixpkgs = "${pkgs.path}";
        uploads =
          {
            "web.tar.gz" = 1024 * 1024 * 1024;
            "cms.tar.gz" = 1024 * 1024 * 1024;
          }
          // lib.mapAttrs (_: _: 1024 * 1024) (lib.importJSON ./website-release.json).identity;
      })}
      exec python3 -B ${import ./clean-source.nix ./website-sandbox}/terrace_sandbox.py "$@"
    '';
  };
  # The one privileged program of a CI key. It accepts exactly what `request` in terrace_sandbox.py matches.
  request = pkgs.writeShellApplication {
    name = "terrace-sandbox-request";
    text = ''exec /run/current-system/sw/bin/terrace-sandbox request "$@"'';
  };
  ciUser = "terrace-sandbox-ci";
  # A sandbox with nothing in it. Its closure keeps every shared package on this host, so that
  # creating one only unpacks that pull request's archives.
  empty = pkgs.runCommand "terrace-sandbox-empty" {} "mkdir $out";
  shared = import ./website-sandbox-system.nix {
    inherit pkgs;
    inherit (environments) domain sandboxDomain;
    pullRequest = 1;
    contract = empty;
    release = {
      web = empty;
      cms = empty;
      revision = lib.concatStrings (lib.genList (_: "0") 40);
      node = (lib.importJSON ./website-release.json).node;
      migrations = null;
    };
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
      description = "Public keys of the website's CI. They log in as the unprivileged terrace-sandbox-ci and can only create (from uploaded release archives), check and destroy the sandbox of a pull request number.";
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
        message = "A machine that takes builds from CI runs unmerged code on demand, so it must carry no other environment.";
      }
    ];
    environment.systemPackages = [command] ++ lib.optional withCI request;
    services.openssh.enable = lib.mkIf withCI true;
    users.users = lib.mkIf withCI {
      ${ciUser} = {
        isSystemUser = true;
        group = ciUser;
        description = "Website CI, limited to terrace-sandbox-request";
        # sshd starts the forced command with it.
        shell = pkgs.bashInteractive;
        openssh.authorizedKeys.keys = map (key: ''restrict,command="/run/current-system/sw/bin/terrace-sandbox gate" ${key}'') cfg.ciKeys;
      };
    };
    users.groups = lib.mkIf withCI {${ciUser} = {};};
    security.sudo = lib.mkIf withCI {
      enable = true;
      extraRules = [
        {
          users = [ciUser];
          runAs = "root:root";
          commands = [
            {
              command = "/run/current-system/sw/bin/terrace-sandbox-request";
              options = ["NOPASSWD"];
            }
          ];
        }
      ];
    };
    system.extraDependencies = lib.mkIf withCI [shared];
    # Every update delivers a new closure; destroyed sandboxes leave theirs unreferenced.
    nix.gc.automatic = lib.mkDefault true;
    # Build logs would outlive the pull request they name. CI still sees the output.
    nix.settings.keep-build-log = lib.mkIf withCI false;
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
