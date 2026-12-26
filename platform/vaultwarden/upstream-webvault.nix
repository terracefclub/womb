# The web vault archive that upstream publishes. Release hosts serve the
# source-built one. The migration rehearsal and the promotion test start from this.
{pkgs}: let
  version = (builtins.fromJSON (builtins.readFile ./release.json)).webvaultVersion;
  archive = pkgs.fetchurl {
    url = "https://github.com/dani-garcia/bw_web_builds/releases/download/v${version}/bw_web_v${version}.tar.gz";
    hash = "sha256-NU3pBWyHHkjbhJdZhefVfBEaxlN71ORyBIgBnoY4Bg8=";
  };
in
  pkgs.runCommand "vaultwarden-upstream-webvault-${version}" {nativeBuildInputs = [pkgs.gnutar pkgs.gzip];} ''
    mkdir -p $out/share/vaultwarden/vault
    tar --extract --gzip --file ${archive} --no-same-owner --strip-components=1 --directory $out/share/vaultwarden/vault
    test -f $out/share/vaultwarden/vault/index.html
  ''
