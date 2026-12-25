{
  webArchive,
  cmsArchive,
  tfcSource,
  previousWebArchive,
  previousCmsArchive,
}: let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  contract = import ./identity-contract.nix {inherit pkgs tfcSource;};
in
  pkgs.testers.runNixOSTest (import ./website-environments-test.nix {
    inherit pkgs;
    release = import ./website-release.nix {inherit pkgs webArchive cmsArchive;} // {inherit contract;};
    # Its own, different realm producer: staging's change must not reach production before its promotion.
    previous =
      import ./production/deploy-previous-release.nix {
        inherit pkgs;
        webArchive = previousWebArchive;
        cmsArchive = previousCmsArchive;
      }
      // {contract = import ./production/deploy-previous-contract.nix {inherit pkgs contract;};};
  })
