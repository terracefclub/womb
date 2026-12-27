{
  webArchive,
  cmsArchive,
  tfcSource,
  runId,
  loadMinutes ? "30",
}: let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  # The demonstration runs the release production pins.
  pin = builtins.fromJSON (builtins.readFile ./website-release-prod.json);
  release = import ./website-release.nix {inherit pkgs webArchive cmsArchive pin;};
  contract = import ./identity-contract.nix {
    inherit pkgs tfcSource;
    pins = pin.identity;
  };
in
  assert builtins.match "[a-f0-9]{16}" runId != null;
    pkgs.testers.runNixOSTest (import ./production/demo/test.nix {
      inherit pkgs release contract runId;
      loadMinutes = pkgs.lib.toInt loadMinutes;
      sopsModule = platform.inputs.sops-nix.nixosModules.sops;
    })
