# Build one pull request's sandbox from its own CI archives (tools/website-sandbox).
# Synthetic data only. The caller computes the pin from the archives, because an
# unmerged build has no reviewed one; staging and production always use reviewed pins.
{
  webArchive,
  cmsArchive,
  tfcSource,
  pullRequest,
  pin,
  privateCA ? "false",
  # The sandbox host passes the source it was itself built from.
  nixpkgs ? (builtins.getFlake (toString ./.)).inputs.nixpkgs,
  domain ? "terracefclub.org",
  sandboxDomain ? "terrace-sandboxes.example",
}: let
  pkgs = import nixpkgs {system = "x86_64-linux";};
  sources = builtins.attrNames (builtins.fromJSON (builtins.readFile ./website-release.json)).identity;
in
  import ./website-sandbox-system.nix {
    inherit pkgs domain sandboxDomain;
    pullRequest = builtins.fromJSON pullRequest;
    privateCA = builtins.fromJSON privateCA;
    release = import ./website-release.nix {
      inherit pkgs webArchive cmsArchive;
      pin = builtins.fromJSON pin;
    };
    contract = import ./identity-contract.nix {
      inherit pkgs tfcSource;
      pins = pkgs.lib.genAttrs sources (relative: builtins.hashFile "sha256" (tfcSource + "/" + relative));
    };
  }
