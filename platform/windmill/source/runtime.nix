{pkgs}: let
  # Keep this update scoped to image consumers until the pinned package set catches up.
  openssl = assert pkgs.openssl.version == "3.5.9";
    pkgs.openssl.overrideAttrs (final: old: {
      version = "3.5.10";
      # CVE-2026-120664: upstream's fix, as platform/security-fixes applies it.
      patches = (old.patches or []) ++ [../../security-fixes/patches/openssl-3.5-CVE-2026-120664.patch];
      src = pkgs.fetchurl {
        url = "https://github.com/openssl/openssl/releases/download/openssl-${final.version}/openssl-${final.version}.tar.gz";
        hash = "sha256-gJxzAi372l3HxsaQjLg41Zy7rOYcAvTmtcvws8RWygM=";
      };
    });
  python312 = pkgs.python312.override {inherit openssl;};
  curl = (import ../../security-fixes {inherit pkgs;}).updateCurl (pkgs.curl.override {
    inherit openssl;
    scpSupport = false;
    gssSupport = false;
    ngtcp2 = pkgs.ngtcp2.override {inherit openssl;};
  });
  gitMinimal = (pkgs.gitMinimal.override {inherit curl openssl;}).overrideAttrs (old: {
    # These two suites need distinct NFC and NFD filenames, even on normalized ZFS.
    preInstallCheck =
      old.preInstallCheck
      + ''
        for suite in t/t0050-filesystem.sh t/t7527-builtin-fsmonitor.sh; do
          substituteInPlace "$suite" --replace-fail '. ./test-lib.sh' 'set -- --root=/dev/shm "$@"
        . ./test-lib.sh'
        done
      '';
  });
in {
  inherit openssl python312 curl gitMinimal;
}
