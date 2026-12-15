# Evaluate the pinned nixpkgs metadata without building any packages.
{pkgs}: let
  inventory = builtins.fromJSON (builtins.readFile ./source-inventory.json);
  packages = builtins.filter (entry: entry.kind == "nixpkgs") inventory.components;
  describe = entry: let
    package = builtins.getAttr entry.pin.package pkgs;
    # nixpkgs treats omitted sourceProvenance as source-built.
    provenance = package.meta.sourceProvenance or [pkgs.lib.sourceTypes.fromSource];
  in {
    name = entry.id;
    value = {
      inherit (package) version;
      provenance = map (type: type.shortName) provenance;
    };
  };
in
  builtins.listToAttrs (map describe packages)
