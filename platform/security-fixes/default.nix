# Upstream security fixes that the pinned nixpkgs does not have yet
# (docs/evidence/exceptions-audit-2026-12-23.md). Only these libraries are built;
# replaceDependencies then points their dependents at them, so nothing else is
# rebuilt. Each name keeps its length, as that rewrite requires. Remove a fix
# when the pinned nixpkgs carries it: the version asserts stop the build when a
# version moves.
{pkgs}: let
  inherit (pkgs) lib;
  at = version: package:
    assert lib.assertMsg (package.version == version)
    "Recheck platform/security-fixes: ${package.pname} is ${package.version}, not ${version}."; package;

  # 1.26.3: CVE-2026-129515, -131913, -133557 and -133569.
  unbound = (at "1.26.2" pkgs.unbound).overrideAttrs {
    version = "1.26.3";
    src = pkgs.fetchFromGitHub {
      owner = "NLnetLabs";
      repo = "unbound";
      tag = "release-1.26.3";
      hash = "sha256-BX+5+lZGgFFhGVGW8hAvSjrpT2jc8yOwhlSSTfqjgB4=";
    };
  };

  debian = pname: version: debianRevision: patch: hash:
    pkgs.fetchDebianPatch {inherit pname version debianRevision patch hash;};

  # CVE-2026-116741, plus Debian's clamp for a buffer that is already full.
  speex = (at "1.2.1" pkgs.speex).overrideAttrs (old: {
    patches =
      (old.patches or [])
      ++ [
        (debian "speex" "1.2.1" "4" "0001-CVE-2026-116741.patch" "sha256-3FTlEtRJ7+vOuK240dmchJYk2cjusJYsN6JAgq4OQCo=")
        (debian "speex" "1.2.1" "4" "0002-bits-preserve-full-buffer.patch" "sha256-D2lZq8GncynbllDrUdF1IBsYGAZC0BtQ2oqqN32BgNA=")
      ];
  });

  # CVE-2026-16554, -67215, -67216 and -67217 (NixOS/nixpkgs#603416).
  cjson = (at "1.7.19" pkgs.cjson).overrideAttrs (old: {
    patches =
      (old.patches or [])
      ++ [
        (debian "cjson" "1.7.19" "4" "0002-CVE-2026-16554.patch" "sha256-xg6p7T5xnAzWhLq49iqs/9carRpHjl2S2sMMjfvr3g4=")
        (debian "cjson" "1.7.19" "4" "0004-CVE-2026-67215.patch" "sha256-kik2gEw4xbmGZ9yc1PXT/5LeONFLKIfEAeMkM6/FEy4=")
        (debian "cjson" "1.7.19" "4" "0005-CVE-2026-67216.patch" "sha256-RJv/TPogSfLX44yefT+dO/kZTRxnXJCI9836o4PgsGQ=")
        (debian "cjson" "1.7.19" "4" "0006-CVE-2026-67217.patch" "sha256-AAPssemSiyblTwLg3FCEuut+IkqwV1SgKcz2yGTjBG4=")
      ];
  });

  # The adapted upstream commits Debian applies for one advisory. Its 13th,
  # for ima_adpcm, is already in nixpkgs.
  overflow = number:
    debian "libsndfile" "1.2.2" "4" "CVE-2022-33065/CVE-2022-33065-${toString number}.patch";

  # CVE-2022-33065 and CVE-2025-52194.
  libsndfile = (at "1.2.2" pkgs.libsndfile).overrideAttrs (old: {
    patches =
      old.patches
      ++ [
        (overflow 1 "sha256-zTBdm4qXogwDIR2hcdlzamnfRrHoNO6RQuxCMU3tWHQ=")
        (overflow 2 "sha256-8ZEc0MJty/xudxs9C9oyLAkMGVsU/X3lrX+zzrePjcY=")
        (overflow 3 "sha256-KHl+RPJ7WxTq+jSsrJuogbIX0LraFQ5asSQthQ2xM2s=")
        (overflow 4 "sha256-C7wAvdElmRF4DDySKW9eKqUxG/V4mcXTIhQxVz6Gveg=")
        (overflow 5 "sha256-gT7aUNn+FCjoodLON2kOPp8LmWCa+iUmeOlNw0+QaCo=")
        (overflow 6 "sha256-I6tTI7vMlPh2MrYcWZFOGJH5+LV7Liztk4ntaDZGwHg=")
        (overflow 7 "sha256-hNcilBAyx05ZULc/gSAFHC683XNzjQp8kbknasSbOHg=")
        (overflow 8 "sha256-obnuzXAFgHHYPe8dkfhJbPWMfnPsQGhvxcqpYUbVG2I=")
        (overflow 9 "sha256-xh3wxn7qZOu4A6G18/Dkbcwf5OiZTt20Il+GbsXtGMg=")
        (overflow 10 "sha256-oJ8USVa5JwsjwhXwICRKy5UiZmYoskycsXWav29GJEw=")
        (overflow 11 "sha256-501HQO016tt9yrTdEKP8F2uZlTrf2paEeUFCJZUG7YQ=")
        (overflow 12 "sha256-Ce7vPVwuGxmwWVbWI8vzTflj/5FliExUbjdH6UJyXQI=")
        (pkgs.fetchpatch2 {
          name = "CVE-2025-52194.patch";
          url = "https://github.com/libsndfile/libsndfile/commit/7ff854d1e0bd9a751a9ff52ed980c62afced91fe.patch?full_index=1";
          hash = "sha256-Hj/IBq0lrKdLwDxwou9zNYJ0bCNVHgGJ8dxRQbQS320=";
        })
      ];
  });

  replace = old: new:
    map (output: {
      oldDependency = old.${output};
      newDependency = new.${output};
    })
    old.outputs;
in rec {
  replacements =
    replace pkgs.unbound unbound
    ++ replace pkgs.speex speex
    ++ replace pkgs.cjson cjson
    ++ replace pkgs.libsndfile libsndfile;
  patch = drv: pkgs.replaceDependencies {inherit drv replacements;};
  libraries = {inherit unbound speex cjson libsndfile;};
  # Store names the rewrite changes, for the closure audit.
  renamed = let
    name = drv: builtins.substring 33 (-1) (baseNameOf (builtins.unsafeDiscardStringContext (toString drv)));
  in
    map (r: {
      old = name r.oldDependency;
      new = name r.newDependency;
    })
    (builtins.filter (r: name r.oldDependency != name r.newDependency) replacements);
}
