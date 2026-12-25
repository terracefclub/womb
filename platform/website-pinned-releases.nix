# The two reviewed release pins as built bundles. Equal pins give the same store
# paths, so promotion never rebuilds: `prod` after `tools/website-promote prod`
# is exactly what `staging` already runs.
{
  pkgs,
  # Directory with the kept archives, named as the website's CI names them.
  archives,
  # Directory with the two pin files.
  pins ? ./.,
  # A rolled-back release may need its older Node.js: { "24.21.0" = package; }.
  nodePackages ? {},
  build ? import ./website-release.nix,
}: let
  release = file: let
    pin = builtins.fromJSON (builtins.readFile (pins + "/${file}"));
    archive = component: "${toString archives}/terrace-${component}-${pin.revision}-linux-x64-gnu.tar.gz";
  in
    build {
      inherit pkgs pin;
      webArchive = archive "web";
      cmsArchive = archive "cms";
    }
    // pkgs.lib.optionalAttrs (nodePackages ? ${pin.node}) {nodePackage = nodePackages.${pin.node};};
in {
  staging = release "website-release.json";
  prod = release "website-release-prod.json";
}
