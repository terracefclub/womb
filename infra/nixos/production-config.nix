# A production host: one production role, a hardware module (disk layout, boot
# loader, network; for Hetzner Cloud the pinned cloud disk module, for on-prem
# the owner's own) and a private host module with the deployment's parameters
# (never secrets). See docs/production-profile.md for the interface.
{
  role,
  localModule,
  hardwareModule,
  webArchive ? null,
  cmsArchive ? null,
  tfcSource ? null,
  # Evaluation checks pass prepared stand-ins instead of archives and source.
  release ? null,
  identityContract ? null,
  # The Womb commit being built (`git rev-parse HEAD`), recorded in the system manifest for
  # `terrace-production status`; informational, null when not given.
  wombRevision ? null,
  # Evaluation checks add modules here to stay free of builds.
  extraModules ? [],
}: let
  platform = builtins.getFlake "path:${toString ../../platform}";
  system = "x86_64-linux";
  pkgs = import platform.inputs.nixpkgs {inherit system;};
  lib = pkgs.lib;
  # Production's own pin, moved only by `tools/website-promote prod` in a reviewed change.
  pin = builtins.fromJSON (builtins.readFile ../../platform/website-release-prod.json);
  bundles =
    if release != null
    then release
    else import ../../platform/website-release.nix {inherit pkgs webArchive cmsArchive pin;};
  contract =
    if identityContract != null
    then identityContract
    else
      import ../../platform/identity-contract.nix {
        inherit pkgs tfcSource;
        pins = pin.identity;
      };
  roles = {
    app = [
      platform.nixosModules.production-app
      {
        terrace.production.app.identityContract = contract;
        terrace.website =
          {
            webPackage = bundles.web;
            cmsPackage = bundles.cms;
            inherit (bundles) revision;
          }
          // lib.optionalAttrs (release == null) {nodeVersion = bundles.node;};
      }
    ];
    relay = [platform.nixosModules.production-relay];
  };
in
  assert lib.assertMsg (builtins.hasAttr role roles) "Select the production app or relay role.";
  assert lib.assertMsg (role != "app" || release != null || (webArchive != null && cmsArchive != null)) "The app role requires the reviewed release pair.";
  assert lib.assertMsg (role != "app" || identityContract != null || tfcSource != null) "The app role requires the TFC source at the released revision (identity contract).";
    platform.inputs.nixpkgs.lib.nixosSystem {
      inherit system;
      modules = [hardwareModule localModule {terrace.production.wombRevision = lib.mkIf (wombRevision != null) wombRevision;}] ++ roles.${role} ++ extraModules;
    }
