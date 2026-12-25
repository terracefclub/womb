# Hardened order unit of one `security.acme` certificate, shared by the production
# roles (production/tls.nix) and the environments host (website-environments-certificates.nix).
{
  config,
  lib,
  pkgs,
  cert,
  retries,
  retrySeconds,
}: let
  certificate = config.security.acme.certs.${cert};
  # nixpkgs registers the account in its own unit, which the order unit requires: a
  # failed first registration would end the order job with "dependency", which the
  # order unit's Restart never retries. So the order unit runs that unit's script
  # itself and owns the retries. The name is nixpkgs' hash of these three values; a
  # change there fails evaluation here.
  accountUnit = "acme-account-${builtins.substring 0 20 (builtins.hashString "sha256" "${certificate.server} ${certificate.accountKeyType} ${certificate.email}")}";
  register = pkgs.writeShellScript "terrace-acme-register-account" config.systemd.services.${accountUnit}.script;
  # Kept for state left by `lego run`, which registered before this (`accounts
  # register` leaves no account file when it fails):
  # lego 5 (5.5.1, cmd/internal/storage/storage_accounts.go) writes the account
  # file with `"registration": null` and the key before it registers. If that
  # first registration cannot reach the CA, every later run tries to "recover" the
  # never-registered account, gets accountDoesNotExist and fails for good. Remove
  # exactly such an account (it exists nowhere but here) so the next run registers
  # afresh. Any other shape is left alone and reported: re-check this step (and run
  # platform/production-tls-check) on every lego or nixpkgs update.
  unregistered = pkgs.writeShellApplication {
    name = "terrace-acme-unregistered-account";
    runtimeInputs = [pkgs.coreutils pkgs.jq];
    text = ''
      shopt -s nullglob
      for account in /var/lib/acme/.lego/accounts/*/*/*/account.json; do
        dir=$(dirname "$account")
        state=$(jq -r 'if has("registration") and .registration == null then "unregistered" elif (.registration | type) == "object" then "registered" else "unknown" end' "$account" 2>/dev/null) || state=unknown
        case $state in
          registered) ;;
          unregistered)
            echo "Removing an ACME account that was never registered: $dir"
            rm -f -- "$account" "''${dir:?}"/*.key
            ;;
          *) echo "WARNING: unrecognised ACME account file $account left in place; review tls.nix after a lego update" >&2 ;;
        esac
      done
    '';
  };
  # Certificates of one account may be ordered at the same time; only one may repair or register it.
  prepare = pkgs.writeShellScript "terrace-acme-prepare-account" "${unregistered}/bin/terrace-acme-unregistered-account && ${register}";
in {
  requires = lib.mkForce [];
  unitConfig = {
    StartLimitIntervalSec = "1d";
    StartLimitBurst = retries;
  };
  serviceConfig = {
    Restart = lib.mkForce "on-failure";
    RestartSec = lib.mkForce (toString retrySeconds);
    LimitCORE = 0;
    ExecStartPre = ["${pkgs.util-linux}/bin/flock ${prepare} ${prepare}"];
  };
}
