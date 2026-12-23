# The Node release the previous website bundles (deploy-previous-release.json) were built with, from the nixpkgs
# revision that ships it. Proof input only: the pinned release uses the platform nixpkgs Node.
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
