{tfcSource}: let
  platform = builtins.getFlake (toString ./.);
  system = "x86_64-linux";
  pkgs = import platform.inputs.nixpkgs {
    inherit system;
    config = {};
    overlays = [];
  };
  contract = import ./test-identity-contract.nix {inherit pkgs tfcSource;};
  webVaultPackage = import ./vaultwarden/web-source.nix;
in
  pkgs.testers.runNixOSTest (import ./vaultwarden-functional-test.nix {
    inherit pkgs contract webVaultPackage;
  })
