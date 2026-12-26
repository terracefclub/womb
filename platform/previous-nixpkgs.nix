# The nixpkgs revision flake.lock held before the 2026-12-26 update: the "before" side
# of the upgrade and rollback VM proofs. Move it forward with each lock update.
import (builtins.fetchTree {
  type = "github";
  owner = "NixOS";
  repo = "nixpkgs";
  rev = "23bf3288d87fd6d46b0f2ef6e7050b770839f5d6";
  narHash = "sha256-NxW4dvb9hbBje56jymYsBWiG0ychvcbDJknuLDnO7zE=";
}) {system = "x86_64-linux";}
