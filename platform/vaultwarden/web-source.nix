let
  pin = builtins.fromJSON (builtins.readFile ./release.json);
  nixpkgs = builtins.fetchTree {
    type = "github";
    owner = "NixOS";
    repo = "nixpkgs";
    rev = "23bf3288d87fd6d46b0f2ef6e7050b770839f5d6";
    narHash = "sha256-NxW4dvb9hbBje56jymYsBWiG0ychvcbDJknuLDnO7zE=";
  };
  source =
    (import nixpkgs {
      system = "x86_64-linux";
      config = {};
      overlays = [];
    }).vaultwarden.webvault;
in
  assert source.version == pin.webvaultVersion + "+0";
  assert source.npmBuildScript == "dist:oss:selfhost";
    source.overrideAttrs (old: {
      pname = "terrace-vaultwarden-webvault-source";
      postInstall =
        (old.postInstall or "")
        + ''
          vault="$out/share/vaultwarden/vault"
          test -s "$vault/index.html"
          test -n "$(find "$vault" -name '*.js' -type f -size +0c -print -quit)"
        '';
    })
