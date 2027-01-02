let
  nixpkgs = builtins.fetchTree {
    type = "github";
    owner = "nixos";
    repo = "nixpkgs";
    rev = "a349d4b3ce421fa2a68b233bf13609665ebf0884";
    narHash = "sha256-CiN1yJeCXmymj87irCF6TEvUCqZU7dRwN0C91bQ5t/Y=";
  };
  pkgs = import nixpkgs {
    system = "x86_64-linux";
    config = {};
    overlays = [];
  };
in
  pkgs.symlinkJoin {
    name = "terrace-closure-scanner";
    paths = [pkgs.sbomnix pkgs.grype pkgs.syft pkgs.nix];
  }
