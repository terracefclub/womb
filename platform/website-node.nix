# The Node.js that the pinned website bundles were built with (website-release*.json). A bundle names its exact
# runtime, so this stays on the nixpkgs revision that ships it until the website is released again on the platform
# nixpkgs. Until then it keeps that revision's OpenSSL, with its exceptions under platform/vulnerability-exceptions/node.json.
{system}: let
  pkgs =
    import (builtins.fetchTree {
      type = "github";
      owner = "NixOS";
      repo = "nixpkgs";
      rev = "23bf3288d87fd6d46b0f2ef6e7050b770839f5d6";
      narHash = "sha256-NxW4dvb9hbBje56jymYsBWiG0ychvcbDJknuLDnO7zE=";
    }) {
      inherit system;
      config = {};
      overlays = [];
    };
in {
  inherit pkgs;
  nodejs = pkgs.nodejs_24;
}
