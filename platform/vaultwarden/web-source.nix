let
  pin = builtins.fromJSON (builtins.readFile ./release.json);
  nixpkgs = builtins.fetchTree {
    type = "github";
    owner = "NixOS";
    repo = "nixpkgs";
    rev = "cdaea047fcab9e534ffff5011e32872ec500665d";
    narHash = "sha256-2rvXFYkA23euPm2t5DRYd3QPDFRqZ29gRciOCJCUpuU=";
  };
  pkgs = import nixpkgs {
    system = "x86_64-linux";
    config = {};
    overlays = [];
  };
  source = pkgs.vaultwarden.webvault;
  # Upstream's lockfile still pins npm packages with published advisories. The
  # patch moves only those (and what they require) to fixed releases; the
  # version assert below stops the build when upstream moves, so it is rechecked.
  src = pkgs.applyPatches {
    name = "vw_web_builds-${source.version}-patched";
    inherit (source) src;
    patches = [./web-vault-security.patch];
  };
  npmDeps = pkgs.fetchNpmDeps {
    inherit src;
    name = "terrace-vaultwarden-webvault-${source.version}-npm-deps";
    fetcherVersion = 2;
    hash = "sha256-5OjkedLb2qUWqjT2M6uAdzJlbs2m4su9RL1TzDE+cak=";
  };
in
  assert source.version == pin.webvaultVersion + "+0";
  assert source.npmBuildScript == "dist:oss:selfhost";
    source.overrideAttrs (old: {
      pname = "terrace-vaultwarden-webvault-source";
      inherit src npmDeps;
      postInstall =
        (old.postInstall or "")
        + ''
          vault="$out/share/vaultwarden/vault"
          test -s "$vault/index.html"
          test -n "$(find "$vault" -name '*.js' -type f -size +0c -print -quit)"
        '';
    })
