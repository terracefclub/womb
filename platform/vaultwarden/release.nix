{pkgs}: let
  pin = builtins.fromJSON (builtins.readFile ./release.json);
  webvault = import ./web-source.nix;
  server = pkgs.vaultwarden.override {dbBackend = "postgresql";};
in
  assert server.version == pin.version; {inherit pin server webvault;}
