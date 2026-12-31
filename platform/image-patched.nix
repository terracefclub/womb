# The advisories a source image fixes under an unchanged version, for
# tools/closure-release-gate.py: the recipe's glibc carries the 2.44 stable
# fixes, and its OpenSSL carries upstream's for CVE-2026-120664.
{
  pkgs,
  libc,
  openssl,
  # The OpenSSL whose store paths the closure's sources name, and the rewrite
  # the closure goes through: the paths it gives are read back from a file.
  named,
  rewrite,
  replacements ? [],
}: let
  inherit (pkgs) lib;
  plain = path: builtins.unsafeDiscardStringContext (toString path);
  rewritten =
    lib.splitString "\n" (plain (builtins.readFile (rewrite
          (pkgs.writeText "openssl-paths" (lib.concatMapStringsSep "\n" (output: "${named.${output}}") named.outputs)))));
  # Naming an OpenSSL the rewrite does not replace would pass it off as patched.
  replaced = lib.all (output:
    named.${output}
    == openssl.${output}
    || lib.any (r: r.oldDependency == named.${output} && r.newDependency == openssl.${output}) replacements)
  named.outputs;
in [
  {
    package = "glibc";
    version = (builtins.parseDrvName libc.name).version;
    advisories = ["CVE-2026-136270" "CVE-2026-146837" "CVE-2026-146838"];
    paths = map (output: plain libc.${output}) libc.outputs;
  }
  {
    package = "openssl";
    inherit (openssl) version;
    advisories = ["CVE-2026-120664"];
    paths = assert lib.assertMsg replaced "The rewrite does not replace the named OpenSSL with the patched one.";
      map (output: plain openssl.${output}) openssl.outputs ++ rewritten;
  }
]
