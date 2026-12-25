{pkgs}:
import ../../glibc-244.nix {
  inherit pkgs;
  expected = "glibc-2.44-79";
  # The image's libsqlite3 gets the FTS5 fixes.
  replacements = (import ../../security-fixes {inherit pkgs;}).sqliteReplacements;
}
