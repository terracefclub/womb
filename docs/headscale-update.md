# Headscale source update

The relay uses the source recipe in `platform/headscale-package.nix`.
Its version, source hash and Go vendor hash come from the
[upstream nixpkgs recipe](https://github.com/NixOS/nixpkgs/blob/nixos-unstable/pkgs/by-name/he/headscale/package.nix).
The local recipe uses the locked nixpkgs Go 1.27 builder. The source inventory
evaluates the same package selected by the relay.

The [0.29.7 release](https://github.com/juanfont/headscale/releases/tag/v0.29.7)
addresses security findings and changes registration, OIDC and SSH handling.
[0.29.8](https://github.com/juanfont/headscale/releases/tag/v0.29.8) fixes
mixed-client peer capability versions. Upstream recommends Tailscale 1.104.4
or newer for the client-side SSH fixes. The locked test-client package is
1.104.2. Production client versions are managed independently and require
an inventory and separate update. The synthetic full-rehearsal peers also
need an updated client and mixed-version connectivity tests before claiming
coverage of those fixes.

## Validation and recovery

Run the offline metadata checks from the repository root.

```sh
direnv exec . python3 -B tools/source_inventory.py --nix
direnv exec . python3 -B tests/platform/test_source_inventory.py -v
direnv exec . python3 -B tests/platform/test_headscale_package.py -v
```

The relay VM check exercises the selected binary, configuration, HTTPS,
persistent users, keys and SQLite integrity. Run it on the Linux builder under
the shared heavy-job queue using the documented Womb check procedure.
The source hashes and evaluation alone do not prove a successful build or
runtime compatibility.

The upstream database migration files are unchanged between 0.29.6 and
0.29.8. The new release can still trim stored client metadata at startup.
Before an actual upgrade, take and verify a consistent relay SQLite backup
and preserve the Noise and DERP keys. Record client versions and test
registration, peer reachability and policy using synthetic identities.
If rollback is needed, stop the new writer and follow the
[relay restore procedure](restore-promotion.md) with the pre-upgrade
state and keys in an isolated restore check. A binary downgrade against
modified state has not been verified.
