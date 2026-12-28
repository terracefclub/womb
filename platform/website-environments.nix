# A host that carries several isolated website environments, one container each,
# behind a TLS router that never decrypts (docs/website-environments.md).
# Disabled by default. Adding an environment is one `instances.<name>` entry.
{
  config,
  lib,
  pkgs,
  ...
}: let
  cfg = config.terrace.websiteEnvironments;
  hostnames = import ./website-hostnames.nix {inherit (cfg) domain sandboxDomain;};
  address = instance: side: "10.231.${toString instance.index}.${toString side}";
  directory = name: "${cfg.stateDirectory}/${name}";
  names = lib.attrNames cfg.instances;
  # Good enough for a refusal: for a suffix like co.uk it refuses too much, never too little.
  site = name: lib.concatStringsSep "." (lib.takeEnd 2 (lib.splitString "." (lib.toLower name)));
  production = lib.filter (name: cfg.instances.${name}.kind == "production") names;
  withBackup = lib.filter (name: cfg.instances.${name}.backup != null) names;
  checkSecrets = "${pkgs.python3}/bin/python3 ${./website-environment/secrets_distinct.py} ${lib.escapeShellArgs (map directory names)}";
  container = name: instance: {
    autoStart = true;
    privateNetwork = true;
    hostAddress = address instance 1;
    localAddress = address instance 2;
    # Keycloak's first start runs its schema migration.
    timeoutStartSec = "15min";
    # nixpkgs binds the host's Nix daemon into every container; builds there would leave this network.
    extraFlags = ["--inaccessible=/nix/var/nix/daemon-socket/socket"];
    bindMounts."/var/lib/terrace-environment" = {
      hostPath = directory name;
      isReadOnly = false;
    };
    config.imports = [
      ./website-environment.nix
      {
        terrace.websiteEnvironment = {
          inherit (instance) kind release contract privateCA backup;
          label = name;
          hostnames = hostnames.environment name;
          gatewayNetwork = "${address instance 1}/32";
        };
      }
      {networking.nameservers = lib.mkIf (instance.backup != null) cfg.nameservers;}
      instance.extraConfig
    ];
  };
  settings = pkgs.writeText "terrace-environments.json" (builtins.toJSON (lib.mapAttrs (name: instance: {
      inherit (instance) kind;
      inherit (instance.release) revision;
      web = "${instance.release.web}";
      cms = "${instance.release.cms}";
      hostnames = hostnames.environment name;
      program = import ./website-environment/inputs-program.nix {
        inherit pkgs;
        inherit (instance) contract;
      };
      inputs =
        {
          directory = "${directory name}/inputs";
          synthetic = false;
        }
        // hostnames.environment name;
    })
    cfg.instances));
  command = pkgs.writeShellApplication {
    name = "terrace-environment";
    runtimeInputs = [pkgs.coreutils pkgs.jq pkgs.systemd pkgs.nixos-container];
    text = ''
      usage() {
        echo "usage: terrace-environment status | check-secrets | init NAME | release NAME [--restore-database]" >&2
        exit 2
      }
      settings=${settings}
      action=''${1:-}
      name=''${2:-}
      case $action in
        status)
          [[ $# == 1 ]] || usage
          for name in $(jq -r 'keys[]' "$settings"); do
            released=$(cat "/var/lib/nixos-containers/$name/var/lib/terrace-cms/migrated-revision" 2>/dev/null || echo none)
            jq -c --arg name "$name" --arg released "$released" --arg state "$(systemctl is-active "container@$name.service" || true)" \
              '.[$name] | {name: $name, kind, state: $state, configured: .revision, released: $released, web, cms, hostnames}' "$settings"
          done
          exit 0
          ;;
        check-secrets)
          [[ $# == 1 ]] || usage
          exec ${checkSecrets}
          ;;
        init | release) ;;
        *) usage ;;
      esac
      jq -e --arg name "$name" 'has($name)' "$settings" >/dev/null || { echo "Unknown environment." >&2; exit 2; }
      if [[ $action == init ]]; then
        [[ $# == 2 ]] || usage
        [[ $(jq -r --arg name "$name" '.[$name].kind' "$settings") == production ]] || { echo "Only production needs init; the others create their own inputs." >&2; exit 2; }
        read -ra program < <(jq -r --arg name "$name" '.[$name].program' "$settings")
        exec "''${program[@]}" "$(jq -c --arg name "$name" '.[$name].inputs' "$settings")"
      fi
      [[ $# == 2 || ($# == 3 && $3 == --restore-database) ]] || usage
      ${checkSecrets}
      shift 2
      exec nixos-container run "$name" -- /run/current-system/sw/bin/terrace-environment-release "$@"
    '';
  };
in {
  imports = [./website-sandboxes.nix ./website-environments-certificates.nix ./security-fixes/module.nix];
  options.terrace.websiteEnvironments = {
    extraRoutes = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      internal = true;
      description = "Route files written at run time (website-sandboxes.nix).";
    };
    enable = lib.mkEnableOption "isolated website environments on this host";
    domain = lib.mkOption {
      type = lib.types.str;
      default = "terracefclub.org";
      description = "Parent domain. Environments only ever use names below it; the domain itself and www stay where they point today.";
    };
    sandboxDomain = lib.mkOption {
      type = lib.types.str;
      default = "terrace-sandboxes.example";
      description = "Parent of the pull-request sandbox names: a separately registered domain, never one below `domain`. The default is a placeholder that can have no public DNS record or certificate.";
    };
    stateDirectory = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/terrace-environments";
      description = "Root-only directory with one private subdirectory (inputs, tls, backup) per environment.";
    };
    egressInterface = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "Uplink used by environments with an off-site backup. Without it no environment has outbound access.";
    };
    nameservers = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [];
      description = "Resolvers for environments with an off-site backup. The others resolve nothing.";
    };
    instances = lib.mkOption {
      default = {};
      description = "Long-lived environments. The name is the hostname label: prod gives prod.<domain>.";
      type = lib.types.attrsOf (lib.types.submodule ({config, ...}: {
        options = {
          contract = lib.mkOption {
            type = lib.types.package;
            default = config.release.contract;
            defaultText = lib.literalExpression "release.contract";
            description = "TFC realm producer of this environment's own release (identity-contract.nix).";
          };
          kind = lib.mkOption {
            type = lib.types.enum ["production" "staging"];
            description = "Staging is synthetic only; production never generates its own secrets.";
          };
          index = lib.mkOption {
            type = lib.types.ints.between 1 99;
            description = "Unique number of this environment's private network, 10.231.<index>.0.";
          };
          release = lib.mkOption {
            type = lib.types.raw;
            description = "Verified release (website-release.nix). Promotion gives production the value staging already runs.";
          };
          backup = lib.mkOption {
            type = lib.types.nullOr lib.types.attrs;
            default = null;
            description = "Own off-site repository: repository, knownHosts, port (website-environment.nix).";
          };
          privateCA = lib.mkOption {
            type = lib.types.bool;
            default = false;
            description = "Trust tls/ca.pem inside the environment.";
          };
          extraConfig = lib.mkOption {
            type = lib.types.deferredModule;
            default = {};
            description = "Additional NixOS configuration for this environment's container.";
          };
        };
      }));
    };
  };
  config = lib.mkIf cfg.enable {
    # The host itself, not only the containers that import website.nix.
    system.terraceSecurityFixes.enable = true;
    assertions = [
      {
        assertion = site cfg.domain != site cfg.sandboxDomain;
        message = "Sandboxes run unmerged code and need their own registrable domain: below the environments' domain they could plant cookies in production and staging.";
      }
      {
        assertion = config.networking.firewall.enable;
        message = "Website environments are kept apart by the firewall; keep networking.firewall.enable on.";
      }
      {
        assertion = lib.all (name: builtins.match "[a-z][a-z0-9]{0,10}" name != null && !(builtins.elem name ["www" "sandbox" "cms" "id"])) names;
        message = "Website environment names are short hostname labels other than www, sandbox, cms and id.";
      }
      {
        assertion = lib.allUnique (map (name: cfg.instances.${name}.index) names);
        message = "Every website environment needs its own network index.";
      }
      {
        assertion = builtins.length production <= 1;
        message = "Only one website environment can be production.";
      }
      {
        assertion = withBackup == [] || cfg.egressInterface != null;
        message = "Website environments with a backup need egressInterface.";
      }
      {
        assertion = cfg.nameservers != [] || lib.all (name: builtins.match "sftp:[^@]+@[0-9.]+:.*" cfg.instances.${name}.backup.repository != null) withBackup;
        message = "A backup repository given by host name needs nameservers.";
      }
      {
        assertion = let
          repositories = map (name: cfg.instances.${name}.backup.repository) withBackup;
        in
          lib.allUnique repositories;
        message = "Every website environment needs its own backup repository.";
      }
    ];
    boot.enableContainers = true;
    containers = lib.mapAttrs container cfg.instances;
    environment.systemPackages = lib.optional (names != []) command;
    systemd.tmpfiles.rules =
      ["d ${cfg.stateDirectory} 0700 root root - -"]
      ++ lib.concatMap (name: map (part: "d ${directory name}${part} 0700 root root - -") ["" "/tls" "/backup"]) names;
    systemd.services =
      {
        terrace-environments-distinct = {
          description = "Refuse website environments that share a secret";
          serviceConfig = {
            Type = "oneshot";
            ExecStart = checkSecrets;
          };
        };
      }
      // lib.listToAttrs (map (name:
        lib.nameValuePair "container@${name}" {
          requires = ["terrace-environments-distinct.service"];
          after = ["terrace-environments-distinct.service"];
        })
      names);
    # TLS passes through unopened: each environment holds its own certificate and key.
    # An unknown name has no upstream, so the connection just closes.
    services.nginx = {
      enable = true;
      streamConfig = ''
        map $ssl_preread_server_name $terrace_environment {
          default "";
        ${lib.concatStrings (lib.mapAttrsToList (name: instance:
          lib.concatMapStrings (host: "  ${host} ${address instance 2}:443;\n") (lib.attrValues (hostnames.environment name)))
        cfg.instances)}
        ${lib.optionalString (cfg.extraRoutes != null) "  include ${cfg.extraRoutes};"}
        }
        server {
          listen 443;
          ssl_preread on;
          proxy_protocol on;
          proxy_connect_timeout 5s;
          proxy_timeout 75s;
          # Every route names an address, so nothing is looked up. nginx's checker
          # refuses a variable proxy_pass without a resolver.
          resolver 127.0.0.1;
          proxy_pass $terrace_environment;
        }
      '';
    };
    networking = {
      firewall.allowedTCPPorts = [443];
      nat = lib.mkIf (withBackup != []) {
        enable = true;
        externalInterface = cfg.egressInterface;
        internalInterfaces = map (name: "ve-${name}") withBackup;
      };
      # Environments reach neither the host nor each other, and only those with a backup reach the uplink.
      firewall.extraCommands = ''
        for table in iptables ip6tables; do
          $table -N terrace-environments 2>/dev/null || $table -F terrace-environments
          $table -A terrace-environments -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
        done
        # INPUT and FORWARD both pass here. The host itself may open connections to environments (the router).
        ${lib.concatMapStrings (name: "iptables -A terrace-environments -i ve-${name} -o ${cfg.egressInterface} -j RETURN\n") withBackup}
        for table in iptables ip6tables; do
          $table -A terrace-environments -i ve-+ -j DROP
          $table -A terrace-environments -o ve-+ -j DROP
          for chain in INPUT FORWARD; do
            $table -C $chain -j terrace-environments 2>/dev/null || $table -I $chain -j terrace-environments
          done
        done
      '';
      firewall.extraStopCommands = ''
        for table in iptables ip6tables; do
          for chain in INPUT FORWARD; do $table -D $chain -j terrace-environments 2>/dev/null || true; done
          $table -F terrace-environments 2>/dev/null || true
          $table -X terrace-environments 2>/dev/null || true
        done
      '';
    };
  };
}
