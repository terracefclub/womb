# Separate from the system pin so a scanner update never upgrades the hosts.
let
  source = builtins.fetchTree {
    type = "github";
    owner = "nixos";
    repo = "nixpkgs";
    rev = "a349d4b3ce421fa2a68b233bf13609665ebf0884";
    narHash = "sha256-CiN1yJeCXmymj87irCF6TEvUCqZU7dRwN0C91bQ5t/Y=";
  };
  pkgs = import source {
    system = "x86_64-linux";
    config = {};
    overlays = [];
  };
in
  pkgs.trivy
