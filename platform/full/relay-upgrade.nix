{pkgs}: let
  headscale = import ../headscale-package.nix {inherit pkgs;};
  # nixpkgs 8354ded2618f22c6e9a2e504a2955e8ddd90f515 changes only these
  # three values from the locked Go 1.27 recipe.
  tailscale = pkgs.tailscale.overrideAttrs (finalAttrs: _: {
    version = "1.104.4";
    src = pkgs.fetchFromGitHub {
      owner = "tailscale";
      repo = "tailscale";
      tag = "v${finalAttrs.version}";
      hash = "sha256-sJh3oXFarS1s+flMfm4ZAE+0ZSwp8F3Rib76+qBFVIw=";
    };
    vendorHash = "sha256-RvaouD88naVNOPJBVcqMaAn+ovjXI4g83ShCdRiR5/Q=";
  });
in {
  relay = {
    config,
    lib,
    ...
  }: {
    # The original disk uses the locked 0.29.6 service. The driver activates
    # this drop-in only on the replacement after copying the stopped snapshot.
    services.headscale.package = lib.mkForce pkgs.headscale;
    environment.etc."terrace-relay-upgrade/headscale.conf".text = ''
      [Service]
      ExecStart=
      ExecStart=${headscale}/bin/headscale serve --config ${config.services.headscale.configFile}
    '';
    environment.etc."terrace-relay-upgrade/headscale".source = "${headscale}/bin/headscale";
  };

  automation = {...}: {
    # Reuse the locked unit's port, flags and state/socket paths. Only the
    # binaries change when the driver selects this drop-in on the replacement.
    environment.etc."terrace-relay-upgrade/tailscaled.conf".text = ''
      [Service]
      ExecStart=
      ExecStart=${tailscale}/bin/tailscaled --state=/var/lib/tailscale/tailscaled.state --socket=/run/tailscale/tailscaled.sock --port=''${PORT} $FLAGS
      ExecStopPost=
      ExecStopPost=${tailscale}/bin/tailscaled --cleanup
    '';
  };
}
