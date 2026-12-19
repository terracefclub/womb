# Headscale source update

The relay uses the source recipe in `platform/headscale-package.nix`.
Its version, source hash and Go vendor hash come from this
[pinned nixpkgs recipe](https://github.com/NixOS/nixpkgs/blob/ff6bc52186fe3155f94fc754d96da4b9ec27adb0/pkgs/by-name/he/headscale/package.nix).
The local recipe uses the locked nixpkgs Go 1.27 builder. The source inventory
evaluates the same package selected by the relay.

The [0.29.7 release](https://github.com/juanfont/headscale/releases/tag/v0.29.7)
addresses security findings and changes registration, OIDC and SSH handling.
[0.29.8](https://github.com/juanfont/headscale/releases/tag/v0.29.8) fixes
mixed-client peer capability versions. Upstream recommends Tailscale 1.104.4
or newer for the client-side SSH fixes. The locked test-client package is
1.104.2. Production client versions are managed independently and require
an inventory and separate update. The opt-in mixed-version rehearsal below
selects an updated client for the restored automation guest.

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

### Mixed-version restore of an older relay

Use the existing [builder prerequisites, storage and cleanup procedure](full-rehearsal.md#run-from-a-clean-checkout).
On the x86-64 Linux builder, run the following from the reviewed Womb checkout
with the documented launcher preflight already passed. Supply the website/CMS
archives and TFC source required by the current platform pin.

```sh
direnv exec . env BUILD_LOCK=/absolute/shared-heavy.lock ./platform/full-rehearsal run \
  --relay-upgrade \
  --output /absolute/private/terrace-rehearsals \
  --webArchive /protected/releases/terrace-web-linux-x64-gnu.tar.gz \
  --cmsArchive /protected/releases/terrace-cms-linux-x64-gnu.tar.gz \
  --tfcSource /path/to/reviewed/tfc-checkout
```

The flag enables the existing disposable peers. The original relay runs the
locked Headscale 0.29.6 and all three original peers run locked Tailscale
1.104.2. After encrypted backup, original guests stop. The replacement starts
Headscale 0.29.8 against the restored SQLite state and original Noise and DERP
keys. The restored automation guest runs Tailscale 1.104.4 from a
[pinned nixpkgs recipe](https://github.com/NixOS/nixpkgs/blob/8354ded2618f22c6e9a2e504a2955e8ddd90f515/pkgs/by-name/ta/tailscale/package.nix).
The gateway and retained browser stay on 1.104.2. The driver verifies running
daemon versions, unchanged identities and addresses, SQLite integrity, and
the existing allowed and denied access checks before and after replacement.
Enrollment keys expire before capture. The receipt records
`relayUpgradeVersions` and requires the successful `relayMixedUpgrade` check.

On 19 December 2026 the mixed-version VM drill passed on the tree at
`a598ed0`. The driver took 628.58 seconds. All three peers reconnected
without enrollment. The sensor read succeeded, and the other peer, SSH
port, unauthorized paths and writes, backend port and LAN stayed blocked.
Seven guest process absence checks passed. Synthetic state and escrow were
purged at 02:33 UTC. The test used synthetic identities and disabled
Tailscale SSH. Forced DERP transport, Tailscale SSH behavior, human
enrollment and live deployment remain separate checks.

The upstream database migration files are unchanged between 0.29.6 and
0.29.8. The new release can still trim stored client metadata at startup.
Before an actual upgrade, take and verify a consistent relay SQLite backup
and preserve the Noise and DERP keys. Record client versions and test
registration, peer reachability and policy using synthetic identities.
If rollback is needed, stop the new writer and follow the
[relay restore procedure](restore-promotion.md) with the pre-upgrade
state and keys in an isolated restore check. A binary downgrade against
modified state has not been verified.
