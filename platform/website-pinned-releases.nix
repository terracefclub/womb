# The two reviewed release pins as built bundles. Equal pins give the same store
# paths, so promotion never rebuilds: `prod` after `tools/website-promote prod`
# is exactly what `staging` already runs.
{
  pkgs,
  # Directory with the kept archives, named as the website's CI names them.
  archives,
}: let
  release = file: let
    pin = builtins.fromJSON (builtins.readFile file);
    archive = component: "${toString archives}/terrace-${component}-${pin.revision}-linux-x64-gnu.tar.gz";
  in
    import ./website-release.nix {
      inherit pkgs pin;
      webArchive = archive "web";
      cmsArchive = archive "cms";
    };
in {
  staging = release ./website-release.json;
  prod = release ./website-release-prod.json;
}
