# The people's device for a demonstration of the full profile on a rented server (docs/production-demo.md): on the build
# machine, `demo-secrets` makes the synthetic people's material and `terrace-demo-device` runs their browsers.
{tfcSource}: let
  platform = builtins.getFlake "path:${toString ../../platform}";
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  device = import ../../platform/production/demo/device.nix {
    inherit pkgs;
    contract = import ../../platform/identity-contract.nix {inherit pkgs tfcSource;};
  };
in
  pkgs.buildEnv {
    name = "terrace-lease-device";
    paths = [device.box device.secrets];
  }
