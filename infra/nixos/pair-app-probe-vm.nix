# Build on the Linux builder under its shared lock from the same pinned inputs as the paired lease.
# Import with absolute Nix paths for the released archives and TFC source.
{
  webArchive,
  cmsArchive,
  tfcSource,
}: let
  platform = builtins.getFlake "path:${toString ../../platform}";
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  release = import ../../platform/website-release.nix {inherit pkgs webArchive cmsArchive;};
  contract = import ../../platform/identity-contract.nix {inherit pkgs tfcSource;};
in
  pkgs.testers.runNixOSTest (import ../../platform/production/pair-app-probe-test.nix {
    inherit pkgs release contract;
    sopsModule = platform.inputs.sops-nix.nixosModules.sops;
  })
