# The advisories a source image fixes under an unchanged version, for
# tools/closure-release-gate.py: the recipe's glibc carries the 2.44 stable
# fixes, and its OpenSSL carries upstream's for CVE-2026-120664.
{
  lib,
  libc,
  openssl,
  # How the image's closure reaches a path that links the replaced glibc.
  rewrite,
}: let
  plain = path: builtins.unsafeDiscardStringContext (toString path);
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
    paths = lib.concatMap (output: map plain [openssl.${output} (rewrite openssl.${output})]) openssl.outputs;
  }
]
