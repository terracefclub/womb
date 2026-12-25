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
  domain ? "terracefclub.org",
  sandboxDomain ? "sandbox.${domain}",
}: let
  platform = builtins.getFlake (toString ./.);
  pkgs = import platform.inputs.nixpkgs {system = "x86_64-linux";};
  sources = builtins.attrNames (builtins.fromJSON (builtins.readFile ./identity-contract.json));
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
