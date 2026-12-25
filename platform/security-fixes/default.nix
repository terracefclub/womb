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

  # Debian's patches are kept here: sources.debian.org answered 503 on
  # 2026-12-23, so a build host without them in its store could not build.
  # CVE-2026-116741, plus Debian's clamp for a buffer that is already full.
  speex = (at "1.2.1" pkgs.speex).overrideAttrs (old: {
    patches =
      (old.patches or [])
      ++ [
        ./patches/0001-CVE-2026-116741.patch
        ./patches/0002-bits-preserve-full-buffer.patch
      ];
  });

  # CVE-2026-16554, -67215, -67216 and -67217 (NixOS/nixpkgs#603416).
  cjson = (at "1.7.19" pkgs.cjson).overrideAttrs (old: {
    patches =
      (old.patches or [])
      ++ [
        ./patches/0002-CVE-2026-16554.patch
        ./patches/0004-CVE-2026-67215.patch
        ./patches/0005-CVE-2026-67216.patch
        ./patches/0006-CVE-2026-67217.patch
      ];
  });

  # CVE-2022-33065 and CVE-2025-52194.
  libsndfile = (at "1.2.2" pkgs.libsndfile).overrideAttrs (old: {
    patches =
      old.patches
      # The adapted upstream commits Debian applies for one advisory. Its 13th,
      # for ima_adpcm, is already in nixpkgs.
      ++ map (n: ./patches + "/CVE-2022-33065-${toString n}.patch") (lib.range 1 12)
      ++ [
        (pkgs.fetchpatch2 {
          name = "CVE-2025-52194.patch";
          url = "https://github.com/libsndfile/libsndfile/commit/7ff854d1e0bd9a751a9ff52ed980c62afced91fe.patch?full_index=1";
          hash = "sha256-Hj/IBq0lrKdLwDxwou9zNYJ0bCNVHgGJ8dxRQbQS320=";
        })
      ];
  });

  # CVE-2026-154739 and CVE-2026-154740, FTS5 heap overflows with no fixed
  # release yet. Documenso's own newer sqlite applies the same files.
  sqlite = (at "3.54.1" pkgs.sqlite).overrideAttrs (old: {
    patches =
      old.patches
      ++ [
        ./patches/CVE-2026-154739.patch
        ./patches/CVE-2026-154740.patch
      ];
    # The suite takes longer than CI's job limit on a small runner; it was run
    # once, as the audit records.
    doCheck = false;
  });

  # 8.24.0: CVE-2026-111483, -111484, -111878, -111950 to -111954, -115528,
  # -115529, -124332, -124334, -124335, -125700 and -125701. nixpkgs has it on
  # master and staging-next, not yet on the unstable channel; this is the same
  # version and source hash.
  updateCurl = package:
    (at "8.23.0" package).overrideAttrs {
      version = "8.24.0";
      src = pkgs.fetchurl {
        url = "https://curl.se/download/curl-8.24.0.tar.xz";
        hash = "sha256-/CGGgXo5ZsyZVn2l1yhLzV7QU41lSmNPZm6+7uvksXQ=";
      };
    };

  replace = old: new:
    map (output: {
      oldDependency = old.${output};
      newDependency = new.${output};
    })
    old.outputs;
in rec {
  # Also for consumers that build their own curl (Windmill's image).
  inherit updateCurl;
  # For Windmill's image, which takes none of the other fixes.
  sqliteReplacements = replace pkgs.sqlite sqlite;
  replacements =
    sqliteReplacements
    ++ replace pkgs.unbound unbound
    ++ replace pkgs.speex speex
    ++ replace pkgs.cjson cjson
    ++ replace pkgs.libsndfile libsndfile
    ++ replace pkgs.curl (updateCurl pkgs.curl)
    ++ replace pkgs.curlMinimal (updateCurl pkgs.curlMinimal);
  patch = drv: pkgs.replaceDependencies {inherit drv replacements;};
  # K3s keeps its server compressed inside its binary, where a rewrite cannot
  # reach the sqlite it names, so it is built against the patched one.
  k3s = pkgs.k3s.override {inherit sqlite;};
  libraries = {inherit unbound speex cjson libsndfile sqlite;};
  # Store names the rewrite changes, for the closure audit.
  renamed = let
    name = drv: builtins.substring 33 (-1) (baseNameOf (builtins.unsafeDiscardStringContext (toString drv)));
  in
    # Two builds of one package share names; the audit takes each pair once.
    lib.unique (map (r: {
        old = name r.oldDependency;
        new = name r.newDependency;
      })
      (builtins.filter (r: name r.oldDependency != name r.newDependency) replacements));
}
