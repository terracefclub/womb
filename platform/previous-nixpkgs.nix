# The nixpkgs revision flake.lock held before the 2026-12-16 update: the "before" side
# of the upgrade and rollback VM proofs. Move it forward with each lock update.
import (builtins.fetchTree {
  type = "github";
  owner = "NixOS";
  repo = "nixpkgs";
  rev = "31ecbaca1bdefa45dffc409f0250bd8039ea0010";
  narHash = "sha256-dhoW6VgFWlaodSY5jrBn+CF2FLmaUvDVgM7+C7T2+NM=";
}) {system = "x86_64-linux";}
