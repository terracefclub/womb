{
  pkgs,
  expected,
  # Other libraries the same rewrite must replace.
  replacements ? [],
}: let
  # Only the patch file comes from the staging PR. Keep its Nix expressions out.
  fixes = pkgs.fetchurl {
    url = "https://raw.githubusercontent.com/NixOS/nixpkgs/d80fb7ed7a1846797248a23168a35dc472b31089/pkgs/development/libraries/glibc/2.44-master.patch";
    hash = "sha256-5+DxI34Q9rBL6U7ZAiNvtD4FyD6T7PdN8zl61c4/nlA=";
  };
  # replaceDependencies requires identical name lengths. The store hash
  # identifies the backport. Remove this bridge on the next full rebuild.
  libc = assert pkgs.glibc.name == expected;
    pkgs.glibc.overrideAttrs (old: {
      patches = assert baseNameOf (toString (builtins.head old.patches)) == "2.44-master.patch";
        [fixes] ++ builtins.tail old.patches;
    });
  patch = drv:
    pkgs.replaceDependencies {
      inherit drv;
      replacements =
        [
          {
            oldDependency = pkgs.glibc;
            newDependency = libc;
          }
        ]
        ++ replacements;
    };
in {
  inherit libc patch;
}
