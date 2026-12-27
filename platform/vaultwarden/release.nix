{pkgs}: let
  pin = builtins.fromJSON (builtins.readFile ./release.json);
  webvault = import ./web-source.nix;
  server = (pkgs.vaultwarden.override {dbBackend = "postgresql";}).overrideAttrs (final: previous: {
    version = pin.version;
    src = pkgs.fetchFromGitHub {
      owner = "dani-garcia";
      repo = "vaultwarden";
      tag = final.version;
      hash = pin.sourceHash;
    };
    cargoHash = pin.cargoHash;
    cargoDeps = pkgs.rustPlatform.fetchCargoVendor {
      inherit (final) src;
      hash = pin.cargoHash;
    };
    # The locked nixpkgs builds a newer server without OpenSSL; this release still links it.
    nativeBuildInputs = (previous.nativeBuildInputs or []) ++ [pkgs.pkg-config];
    buildInputs = (previous.buildInputs or []) ++ [pkgs.openssl];
    env = (previous.env or {}) // {VW_VERSION = pin.version;};
    passthru = (previous.passthru or {}) // {inherit webvault;};
  });
in {inherit pin server webvault;}
