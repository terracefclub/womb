# Certificates of a website-environments host (docs/website-environments.md): optional
# automatic issue and renewal, and in every mode a daily expiry check. A failed check
# is a failed unit, which `terrace.monitor` turns into an alert once that is enabled.
{
  config,
  lib,
  pkgs,
  ...
}: let
  environments = config.terrace.websiteEnvironments;
  inherit (environments) sandboxes;
  cfg = environments.certificates;
  hostnames = import ./website-hostnames.nix {inherit (environments) domain sandboxDomain;};
  long = lib.attrNames environments.instances;
  # `sandbox` can never be an environment's name (website-environments.nix).
  certificates =
    lib.genAttrs long (name: {
      directory = "${environments.stateDirectory}/${name}/tls";
      names = lib.attrValues (hostnames.environment name);
    })
    // lib.optionalAttrs sandboxes.enable {
      sandbox = {
        directory = sandboxes.tlsDirectory;
        names = ["*.${environments.sandboxDomain}"];
      };
    };
  httpNames = lib.concatMap (name: certificates.${name}.names) long;
  webroot = "/var/lib/acme/acme-challenge";
  systemTrust = "/etc/ssl/certs/ca-certificates.crt";
  install = pkgs.writeShellApplication {
    name = "terrace-certificate-install";
    runtimeInputs = [pkgs.coreutils];
    # Never replaces a delivered certificate with nixpkgs' self-signed placeholder.
    text = ''
      source=/var/lib/acme/$1 target=$2
      [[ -e $source/acme-success || ! -e $target/cert.pem ]] || exit 0
      install -m 0400 "$source/key.pem" "$target/.key.new"
      install -m 0400 "$source/fullchain.pem" "$target/.cert.new"
      mv "$target/.key.new" "$target/key.pem"
      mv "$target/.cert.new" "$target/cert.pem"
    '';
  };
  # After an order: hand the new pair over and reload, without restarting anything.
  deliver = name:
    pkgs.writeShellScript "terrace-certificate-deliver-${name}" ''
      set -eu
      ${install}/bin/terrace-certificate-install ${name} ${certificates.${name}.directory}
      ${
        if name == "sandbox"
        then "/run/current-system/sw/bin/terrace-sandbox certificates"
        else ''
          # A container that is still starting may already hold the old pair: try, and let a failure retry.
          case $(${pkgs.systemd}/bin/systemctl show --property=ActiveState --value container@${name}.service) in
            inactive | failed) ;;
            *) ${pkgs.nixos-container}/bin/nixos-container run ${name} -- /run/current-system/sw/bin/systemctl try-reload-or-restart nginx.service ;;
          esac
        ''
      }
    '';
  served = pkgs.writeShellApplication {
    name = "terrace-certificates-served";
    runtimeInputs = [pkgs.openssl pkgs.coreutils pkgs.gnused pkgs.gnugrep];
    text = builtins.readFile ./production/tls-check.sh;
  };
  check = pkgs.writeShellApplication {
    name = "terrace-certificates-check";
    runtimeInputs = [pkgs.openssl pkgs.coreutils];
    text = ''
      failed=0
      ${lib.concatMapStrings (name: ''
          TLS_CHECK_NAMES=${lib.escapeShellArg (toString certificates.${name}.names)} \
            TLS_CHECK_TRUST=${
            if environments.instances.${name}.privateCA
            then "${certificates.${name}.directory}/ca.pem"
            else systemTrust
          } \
            TLS_CHECK_MIN_DAYS=${toString cfg.minDays} TLS_CHECK_CONNECT=127.0.0.1:443 \
            ${served}/bin/terrace-certificates-served || failed=1
        '')
        long}
      ${lib.optionalString sandboxes.enable ''
        # No sandbox may be running, so this one is read from its file.
        directory=${sandboxes.tlsDirectory} trust=${systemTrust}
        [[ ! -e $directory/ca.pem ]] || trust=$directory/ca.pem
        if ! openssl verify -CAfile "$trust" -untrusted "$directory/cert.pem" -verify_hostname pr-1.${environments.sandboxDomain} "$directory/cert.pem" >/dev/null 2>&1; then
          echo 'sandbox wildcard: FAIL: missing, expired, not trusted or for other names'
          failed=1
        elif ! openssl x509 -noout -checkend ${toString (cfg.minDays * 86400)} -in "$directory/cert.pem" >/dev/null; then
          echo 'sandbox wildcard: FAIL: fewer than ${toString cfg.minDays} days left'
          failed=1
        else
          echo "sandbox wildcard: OK: $(openssl x509 -noout -enddate -in "$directory/cert.pem")"
        fi
      ''}
      exit "$failed"
    '';
  };
  command = pkgs.writeShellApplication {
    name = "terrace-certificates";
    runtimeInputs = [pkgs.systemd];
    text = ''
      case "''${1:-} $#" in
        "check 1")
          # Through the unit, so a pass also clears an earlier failure.
          status=0
          systemctl start terrace-certificates-check.service || status=1
          journalctl --unit terrace-certificates-check.service --output cat --no-pager \
            _SYSTEMD_INVOCATION_ID="$(systemctl show terrace-certificates-check.service --property InvocationID --value)"
          exit "$status"
          ;;
        "renew 2")
          case $2 in
            ${lib.concatStringsSep " | " (lib.attrNames certificates)}) ;;
            *) echo "Unknown certificate." >&2; exit 2 ;;
          esac
          ${lib.optionalString (!cfg.automatic) "echo 'Certificates are delivered by hand on this host (docs/website-environments.md).' >&2; exit 1"}
          # A manual run starts a fresh retry budget. It orders only when renewal is due.
          systemctl reset-failed "acme-order-renew-$2.service" 2>/dev/null || true
          systemctl start "acme-order-renew-$2.service"
          ;;
        *) echo "usage: terrace-certificates check | renew ${lib.concatStringsSep "|" (lib.attrNames certificates)}" >&2; exit 2 ;;
      esac
    '';
    # Without automatic renewal the last lines of `renew` are unreachable on purpose.
    excludeShellChecks = ["SC2317"];
  };
in {
  imports = [./monitor.nix];
  options.terrace.websiteEnvironments.certificates = {
    automatic = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Obtain and renew certificates by ACME: http-01 for the environments (port 80 opens), dns-01 for the sandbox wildcard. Otherwise the operator delivers the files.";
    };
    directory = lib.mkOption {
      type = lib.types.strMatching "https://[^ ]+";
      default = "https://acme-v02.api.letsencrypt.org/directory";
      description = "The certificate authority's ACME directory.";
    };
    acceptTerms = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Required true with `automatic`: the owner has accepted the authority's subscriber agreement.";
    };
    contact = lib.mkOption {
      type = lib.types.str;
      default = "";
      description = "Required with `automatic`: address registered with the authority.";
    };
    dnsProvider = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = "lego DNS provider for the sandbox wildcard (a wildcard cannot use http-01).";
    };
    dnsEnvironmentFile = lib.mkOption {
      type = lib.types.nullOr (lib.types.strMatching "/.*");
      default = null;
      description = "Root-only file with that provider's credentials, outside the store. Give the token rights to the `_acme-challenge` record of the sandbox domain only.";
    };
    minDays = lib.mkOption {
      type = lib.types.ints.between 1 60;
      default = 14;
      description = "The daily check fails when a certificate has fewer days left. Renewal starts with a third of the lifetime left, about 30 days.";
    };
    retrySeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 3600;
      description = "Wait before a failed order is retried, at most three times a day.";
    };
  };
  config = lib.mkIf (environments.enable && certificates != {}) (lib.mkMerge [
    {
      environment.systemPackages = [command];
      systemd.services.terrace-certificates-check = {
        description = "Check the website environments' certificates (chain, names, days left)";
        after = ["nginx.service"];
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "${check}/bin/terrace-certificates-check";
          PrivateTmp = true;
          ProtectSystem = "strict";
          ProtectHome = true;
          NoNewPrivileges = true;
          LimitCORE = 0;
        };
      };
      systemd.timers.terrace-certificates-check = {
        wantedBy = ["timers.target"];
        timerConfig = {
          OnActiveSec = "1h";
          OnCalendar = "daily";
          Persistent = true;
          RandomizedDelaySec = "1h";
        };
      };
    }
    (lib.mkIf cfg.automatic {
      assertions = [
        {
          assertion = cfg.acceptTerms && builtins.match "[^@ ]+@[^@ ]+\\.[^@ ]+" cfg.contact != null;
          message = "Automatic certificates need acceptTerms = true and a contact address.";
        }
        {
          assertion = !sandboxes.enable || (cfg.dnsProvider != null && cfg.dnsEnvironmentFile != null && !(lib.hasPrefix builtins.storeDir cfg.dnsEnvironmentFile));
          message = "The sandbox wildcard certificate needs dnsProvider and a dnsEnvironmentFile outside the store.";
        }
        {
          assertion = !sandboxes.enable || !(lib.hasSuffix ".example" environments.sandboxDomain);
          message = "Set sandboxDomain to the registered sandbox domain; the default is a placeholder.";
        }
        {
          assertion = lib.versions.major pkgs.lego.version == "5";
          message = "lego is no longer major version 5: review platform/acme-order.nix and re-run platform/website-certificates-check.";
        }
      ];
      security.acme = {
        inherit (cfg) acceptTerms;
        certs = lib.mapAttrs (name: certificate:
          {
            domain = builtins.head certificate.names;
            extraDomainNames = lib.tail certificate.names;
            server = cfg.directory;
            email = cfg.contact;
            # nixpkgs drops its `renewed` marker first: put it back on failure, so the retry delivers again.
            postRun = "${deliver name} || { ${pkgs.coreutils}/bin/install -o acme -g acme -m 0640 /dev/null renewed; exit 1; }";
          }
          // (
            if name == "sandbox"
            then {
              inherit (cfg) dnsProvider;
              environmentFile = cfg.dnsEnvironmentFile;
            }
            else {inherit webroot;}
          ))
        certificates;
      };
      systemd.services =
        lib.concatMapAttrs (name: certificate: {
          "acme-order-renew-${name}" = lib.mkMerge [
            (import ./acme-order.nix {
              inherit config lib pkgs;
              cert = name;
              retries = 3;
              inherit (cfg) retrySeconds;
            })
            # nginx answers the http-01 challenge.
            {after = ["nginx.service" "terrace-certificate-${name}.service"];}
          ];
          # So an environment can start before its first certificate exists.
          "terrace-certificate-${name}" = {
            description = "Give ${name} its certificate, or a placeholder until one is issued";
            wantedBy = ["multi-user.target"];
            requires = ["acme-${name}.service"];
            after = ["acme-${name}.service" "systemd-tmpfiles-setup.service"];
            serviceConfig = {
              Type = "oneshot";
              RemainAfterExit = true;
              ExecStart = "${install}/bin/terrace-certificate-install ${name} ${certificate.directory}";
            };
          };
        })
        certificates
        // lib.listToAttrs (map (name:
          lib.nameValuePair "container@${name}" {
            wants = ["terrace-certificate-${name}.service"];
            after = ["terrace-certificate-${name}.service"];
          })
        long);
      networking.firewall.allowedTCPPorts = lib.optional (long != []) 80;
      services.nginx.virtualHosts = lib.mkIf (long != []) {
        terrace-http = {
          serverName = builtins.head httpNames;
          serverAliases = lib.tail httpNames;
          extraConfig = "access_log off;";
          locations."^~ /.well-known/acme-challenge/" = {
            root = webroot;
            extraConfig = "default_type text/plain;";
          };
          locations."/".return = "301 https://$host$request_uri";
        };
        terrace-http-reject = {
          default = true;
          extraConfig = "access_log off;";
          locations."/".return = "421";
        };
      };
    })
  ]);
}
