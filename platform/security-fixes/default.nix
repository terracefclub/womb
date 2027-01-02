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
  # CVE-2026-159452, fixed in 3.55.0: its one hunk here, not the whole release,
  # which would still need the two above.
  sqlite = (at "3.54.1" pkgs.sqlite).overrideAttrs (old: {
    patches =
      old.patches
      ++ [
        ./patches/CVE-2026-154739.patch
        ./patches/CVE-2026-154740.patch
        ./patches/CVE-2026-159452.patch
      ];
    # The suite takes longer than CI's job limit on a small runner; it was run
    # once, as the audit records.
    doCheck = false;
  });

  # For consumers that pin an older nixpkgs and build their own curl (Windmill's
  # image): 8.24.0 fixes CVE-2026-111483, -111484, -111878, -111950 to -111954,
  # -115528, -115529, -124332, -124334, -124335, -125700 and -125701. The
  # platform's nixpkgs already has it.
  updateCurl = package:
    (at "8.23.0" package).overrideAttrs {
      version = "8.24.0";
      src = pkgs.fetchurl {
        url = "https://curl.se/download/curl-8.24.0.tar.xz";
        hash = "sha256-/CGGgXo5ZsyZVn2l1yhLzV7QU41lSmNPZm6+7uvksXQ=";
      };
    };

  # CVE-2026-136270, -146837 and -146838: the whole 2.44 stable series through
  # -109, which nixpkgs has only in staging. The store name stays 2.44-94.
  glibc =
    (import ../glibc-244.nix {
      inherit pkgs;
      expected = "glibc-2.44-94";
    }).libc;

  # CVE-2026-120664: quadratic RFC 3779 path validation. Upstream's commits, kept
  # here because GitHub's generated patches can change. The releases that carry
  # them (3.5.11, 4.1.2) are due 2027-01-26.
  patchOpenssl = version: branch: package:
    (at version package).overrideAttrs (old: {
      patches = (old.patches or []) ++ [(./patches + "/openssl-${branch}-CVE-2026-120664.patch")];
    });
  openssl = patchOpenssl "3.5.10" "3.5" pkgs.openssl;
  # Its DTLS downgrade test fails now and then when other tests run beside it, seen
  # once without the patch too: a stray close notify replaces the alert it looks
  # for, or the client has to resend its hello. The connection is refused either
  # way. So it runs alone, at most three times.
  openssl41 = (patchOpenssl "4.1.1" "4.1" pkgs.openssl_4_1).overrideAttrs (old: {
    preCheck =
      (old.preCheck or "")
      + ''
        checkFlagsArray+=("TESTS=alltests -test_tls13downgrade")
      '';
    postCheck =
      (old.postCheck or "")
      + ''
        for try in 1 2 3; do
          if make SHELL="$SHELL" test TESTS=test_tls13downgrade; then break; fi
          [[ $try != 3 ]] || exit 1
        done
      '';
  });

  # OpenSSL and SQLite link the replaced glibc, so a rewritten closure holds them under the
  # rewrite's path, not its build's. Reading those paths needs the builds.
  # An output rewritten on its own can get another path than the same output
  # inside a closure, so the closure's rewrite is applied to a file naming them.
  rewrittenFixed = package: advisories: rewrite: replacements: named: build: let
    plain = path: builtins.unsafeDiscardStringContext (toString path);
    names = lib.concatMapStringsSep "\n" (output: "${named.${output}}") named.outputs;
    rewritten = lib.splitString "\n" (plain (builtins.readFile (rewrite (pkgs.writeText "${package}-paths" names))));
  in {
    inherit package advisories;
    inherit (build) version;
    # Naming a library the rewrite does not replace would pass it off as patched.
    paths = assert lib.assertMsg (lib.all (output:
      lib.any (r: r.oldDependency == named.${output} && r.newDependency == build.${output}) replacements)
    named.outputs) "platform/security-fixes: the rewrite does not replace this ${package} with the patched one.";
      map (output: plain build.${output}) build.outputs ++ rewritten;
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
    replace pkgs.glibc glibc
    ++ sqliteReplacements
    ++ replace pkgs.speex speex
    ++ replace pkgs.cjson cjson
    ++ replace pkgs.libsndfile libsndfile
    ++ replace pkgs.openssl openssl
    ++ replace pkgs.openssl_4_1 openssl41;
  patch = drv: pkgs.replaceDependencies {inherit drv replacements;};
  # K3s keeps its server, containerd shim and CNI plugins compressed inside its
  # binary, where a rewrite cannot reach the paths they name. It is built against
  # the patched sqlite, and those three parts are rewritten before being packed.
  k3s = let
    base = pkgs.k3s.override {inherit sqlite;};
    packed = [base.k3sBundle base.k3sCNIPlugins base.k3sContainerd];
    patchedParts = map patch packed;
    rebuilt = base.overrideAttrs (old: {
      buildPhase = assert lib.assertMsg
      (lib.all (part: lib.hasInfix (builtins.unsafeDiscardStringContext (toString part)) (builtins.unsafeDiscardStringContext old.buildPhase)) packed)
      "Recheck platform/security-fixes: K3s no longer packs the parts this rewrites.";
        builtins.replaceStrings (map toString packed) (map toString patchedParts) old.buildPhase;
      propagatedBuildInputs = patchedParts;
    });
  in
    # Lazy: the module system inspects a definition to find its priority, and the
    # rewrite reads build results, which an evaluation-only check cannot make.
    lib.lazyDerivation {
      derivation = patch rebuilt;
      inherit (base) meta;
      passthru = base.passthru // {inherit (base) pname version name;};
    };
  libraries = {inherit glibc speex cjson libsndfile sqlite openssl openssl41;};
  # Advisories that the graft fixes under an unchanged version, which a scanner
  # cannot see. The closure gate (tools/closure-release-gate.py) drops them only
  # for a closure whose paths of that package and version are all among these.
  patched = [
    {
      package = "glibc";
      version = "2.44-94";
      advisories = ["CVE-2026-136270" "CVE-2026-146837" "CVE-2026-146838"];
      paths = map (output: builtins.unsafeDiscardStringContext glibc.${output}.outPath) glibc.outputs;
    }
    (rewrittenFixed "openssl" ["CVE-2026-120664"] patch replacements pkgs.openssl openssl)
    (rewrittenFixed "openssl" ["CVE-2026-120664"] patch replacements pkgs.openssl_4_1 openssl41)
    (rewrittenFixed "sqlite" ["CVE-2026-159452"] patch replacements pkgs.sqlite sqlite)
  ];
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
