# The release of each application before the one Terrace runs, and the current one: a demonstration starts with the
# previous ones and updates to the current ones (test.nix, infra/nixos/lease-host.nix).
{pkgs}: let
  lib = pkgs.lib;
  vaultwarden = import ../../vaultwarden/release.nix {inherit pkgs;};
  documenso = import ../../documenso/source;
  windmill = import ../../windmill/source;
  documensoBefore = ../../documenso/image-previous.json;
  windmillBefore = import ../../windmill/source/previous.nix;
  vaultwardenBefore = import ../../previous-nixpkgs.nix;
  # The older image under the name the host looks for, which carries the current version.
  named = name: image:
    pkgs.runCommand "terrace-demo-previous-image.tar" {nativeBuildInputs = [pkgs.jq];} ''
      mkdir image && tar -xf ${image} -C image && cd image
      jq '.[0].RepoTags = ["${name}"]' manifest.json >../manifest.json
      mv ../manifest.json manifest.json && rm -f repositories && tar -cf $out -- *
    '';
  # The release of each application before the one Terrace runs: the update is from these to the profile's own.
  previous = {
    documenso.sourceImage = named "terrace/documenso-source:${documenso.version}" (import ../../documenso/image.nix {
      inherit pkgs;
      pinFile = documensoBefore;
    });
    windmill.sourceBuild = {
      image = named "terrace/windmill:${windmill.version}" windmillBefore.image;
      inherit (windmillBefore) migrations;
    };
    vaultwarden.release = {
      pin.version = vaultwardenBefore.vaultwarden.version;
      server = vaultwardenBefore.vaultwarden-postgresql;
      # Its own web vault: the 1.37.5 server failed the sign-in check with the 1.38.0 vault.
      inherit (vaultwardenBefore.vaultwarden) webvault;
      migrations = 48;
    };
  };
  current = {
    documenso.sourceImage = documenso.image;
    windmill.sourceBuild = {inherit (windmill) image migrations;};
    vaultwarden.release = vaultwarden // {migrations = 61;};
  };
  versions = {
    documenso = {
      from = lib.removePrefix "v" (builtins.fromJSON (builtins.readFile documensoBefore)).version;
      to = documenso.version;
    };
    windmill = {
      from = windmillBefore.version;
      to = windmill.version;
    };
    vaultwarden = {
      from = vaultwardenBefore.vaultwarden.version;
      to = vaultwarden.pin.version;
    };
  };
in {inherit previous current versions;}
