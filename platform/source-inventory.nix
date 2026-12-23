# Evaluate the pinned nixpkgs metadata without building any packages.
{pkgs}: let
  inventory = builtins.fromJSON (builtins.readFile ./source-inventory.json);
  packages = builtins.filter (entry: entry.kind == "nixpkgs") inventory.components;
  describe = entry: let
    # The relay uses a source recipe until the locked nixpkgs catches up.
    package =
      if entry.id == "headscale"
      then import ./headscale-package.nix {inherit pkgs;}
      # The website keeps the Node release its bundles were built with.
      else if entry.id == "node"
      then import ./website-node.nix {inherit (pkgs.stdenv.hostPlatform) system;}
      else builtins.getAttr entry.pin.package pkgs;
    # nixpkgs treats omitted sourceProvenance as source-built.
    provenance = package.meta.sourceProvenance or [pkgs.lib.sourceTypes.fromSource];
  in {
    name = entry.id;
    value =
      builtins.seq (
        if entry.id == "headscale"
        then package.drvPath
        else null
      ) {
        inherit (package) version;
        provenance = map (type: type.shortName) provenance;
      };
  };
in
  builtins.listToAttrs (map describe packages)
