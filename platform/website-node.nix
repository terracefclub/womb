# The website and CMS bundles require the exact Node release they were built
# with (platform/website-release.json). Keep it from the nixpkgs revision that
# ships it until the website repo's runtime pin and bundles move forward.
{system}:
(import (builtins.fetchTree {
    type = "github";
    owner = "NixOS";
    repo = "nixpkgs";
    rev = "31ecbaca1bdefa45dffc409f0250bd8039ea0010";
    narHash = "sha256-dhoW6VgFWlaodSY5jrBn+CF2FLmaUvDVgM7+C7T2+NM=";
  }) {
    inherit system;
    config = {};
    overlays = [];
  }).nodejs_24
