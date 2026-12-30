# Private two-host cloud rehearsal

The disposable gateway and independent Headscale relay reuse the accepted
native modules and the same synthetic identity and application fixture. The
gateway uses the [reviewed Linux release pair](website-host.md) and the
hash-checked TFC identity producer. Both profiles boot with their writers
inactive. The relay has no K3s. This composition has no public application
hostname or ACME account.

## Evaluate and prepare the installation

On the Linux builder, run the configuration check before building anything:

```sh
direnv exec . nix eval --raw --impure --file infra/nixos/cloud-rehearsal-check.nix
```

Prepare an owner-only local Nix module per leased host, with its verified
whole disk, Rescue hardware configuration without filesystem declarations,
network settings and the run-specific operator's **public** SSH key. Do not
put the provider token, TLS key, browser fixture, or repository credentials
into this module. The controller must bind the leased provider ID, Rescue
host key and actual disk identity before any install command.

The installer profile evaluates the pinned Disko and NixOS outputs. From
the repository root on the Linux builder, supply the verified host inputs:

```sh
args=(--impure --file infra/nixos/rehearsal-config.nix
      --argstr role relay --arg localModule /absolute/private/relay-host.nix
      --argstr privateIPv4 "$REHEARSAL_RELAY_IPV4")
direnv exec . nix eval "${args[@]}" config.boot.loader.systemd-boot.enable
direnv exec . nix eval "${args[@]}" config.fileSystems
```

For the gateway, use `--argstr role gateway` and supply
`--arg webArchive /absolute/reviewed/web.tar.gz`,
`--arg cmsArchive /absolute/reviewed/cms.tar.gz` and
`--argstr tfcSource /absolute/reviewed/tfc-source` in place of `privateIPv4`.
The source must be a checkout of the website at the pinned revision in
`platform/website-release.json`: its identity contract files are hash-checked
against `platform/test-identity-contract.nix`. The gateway profile keeps the
daily CMS sweep timer off at boot like every other writer, and the service
proof arms it after adoption.

The service proof also runs the website lifecycle steps in
`platform/website-gateway/lifecycle_steps.py`: before backup, two applications
(from the host's own address through the gateway, five accepted and a sixth
rate-limited), two approvals into the outbox, and one redemption, sign-in and
automatic link; after the restore, the other (restored, still pending) invitation
is redeemed once, signed in and linked, both members are erased, the sweep timer
runs, and the restored outbox must be owned, written and redacted by the CMS
account. Each step fails with one fixed label (`website-lifecycle-<phase>-<step>`).
These exact scripts are proven in the VM all-services rehearsal
([full-rehearsal.md](full-rehearsal.md)) and ran on Hetzner in lease 5
([result](#lease-5-result-2026-11-20)).
`infra/nixos/rehearsal_services.py` loads that module by a path relative to
itself, so the lease runner must stage the whole repository tree, with both
`infra/nixos/` and `platform/website-gateway/`, not `infra/nixos/` alone. If
`lifecycle_steps.py` is absent the proof stops at import with the fixed error
"lifecycle steps module missing; the whole repository tree must be staged".
The same scripts, with their before and after checks, passed the VM rehearsal at `4348d0b`
(see [full-rehearsal.md](full-rehearsal.md)).
The three matching outputs are `config.system.build.diskoScript`,
`config.system.build.toplevel` and `config.system.build.nixos-install`.
Build each under the shared Linux builder lock with
`direnv exec . nix build "${args[@]}" --no-link --print-out-paths <output>`.
Record the three exact output paths in the private run manifest. The relay
has a separate closure and receives no app archives.

On the matched, leased Rescue host with a working Nix store, copy the three
reviewed closures using host-key-pinned SSH. The following is the direct
install sequence **only after rechecking the leased ID, verified whole disk,
UEFI mode, empty `/mnt` and fresh disposable role**:

```sh
"$DISKO_SCRIPT"
findmnt --mountpoint /mnt --noheadings --output SOURCE,FSTYPE
"$INSTALLER/bin/nixos-install" --root /mnt --system "$NIXOS_TOPLEVEL" --no-root-passwd --no-channel-copy
```

The Disko script destroys and formats the single configured disk. Verify
that the mounted ext4 root and the vfat `/mnt/boot` EFI system partition
belong to the same verified whole disk before running the installer, and that
`/mnt/boot/EFI/BOOT/BOOTX64.EFI` exists after it. Obtain and pin the installed host key independently
before operator SSH. Rescue availability, actual firmware, disk, reboot and
service health are measured provider steps.

## Keep the data and checks private

- Provider ingress and the NixOS global firewall allow operator SSH only.
  The gateway permits identity and the synthetic mail sink on its local
  Podman bridge. Use SSH loopback forwards for gateway and relay HTTPS.
  The relay's local dummy interface carries its synthetic RFC1918 /32 and
  STUN binds there. This requires no provider network and proves no external
  UDP reachability or forced DERP.
- Generate the run CA and the gateway and relay leaves in private operator
  storage. Install each leaf and key in root-owned mode-0700
  `/var/lib/terrace-rehearsal-tls` with the key mode-0400. Install the **public**
  CA as root-owned mode-0644 `/var/lib/terrace-rehearsal-trust/ca.pem` in a
  root-owned mode-0755 directory. The startup guard checks the exact synthetic
  hostnames, server certificate purpose, non-CA leaf and key match before
  nginx starts. Keep the CA key on the operator only.
- Use a bounded isolated operator on the Linux builder. Use a pinned SSH
  local HTTPS forward from an isolated loopback listener on port 443 to
  `127.0.0.1:443` on the gateway. Map the six gateway `*.terrace.invalid`
  names to that listener in the operator environment. Map
  `relay.terrace.invalid` to a separate loopback listener for the relay
  tunnel. Trust only the run CA for this fixture. Keep the accepted browser
  helpers and their private credentials and create/verify receipts in that
  environment.
- Host the encrypted restic repository in separate protected operator
  storage. A pinned reverse SSH forward from each leased host's
  `127.0.0.1:22422` reaches the isolated operator rest-server loopback
  listener. Copy the root-owned mode-0400 repository password to
  `/var/lib/rehearsal-escrow/repository-password`. Backup and check timers
  remain disabled.
- Explicitly run `cloud-rehearsal-inputs.service` once on the original
  gateway, then use the [native rehearsal order](full-rehearsal.md) for
  migration, bootstrap, bounded browser/worker checks (not part of lease 5) and quiescence. Set
  `SSL_CERT_FILE=/var/lib/terrace-rehearsal-trust/ca.pem` for the gateway's
  root-only Python protocol helper and use curl's explicit `--cacert`.
  After verifying the encrypted repository and escrow off both hosts, the
  provider receipt must establish that the originals are gone before the
  fresh restore. Transfer the retained TLS files independently and restore
  the application inputs before starting writers on the replacements.

The gateway contains the native rehearsal's pinned local PVC probe image,
`/etc/rehearsal-probe.yaml` and `rehearsal-cgroups-empty` for the same storage
and writer-stop checks.

The two-host profile covers the gateway and relay install configuration.
It leaves separate automation and peer-topology exercises to the full
native rehearsal or a later explicit cloud composition. The offline check
uses stub releases and evaluates role wiring. Actual provider installation,
private transport, application bootstrap, fresh recovery and resource
absence require the leased run (see the lease 5 result below).

## Cohort shapes

The reviewed `original` or `replacement` input of `infra/cloud/rehearsal-create`
selects one of three shapes. Every shape keeps the same isolation: names
`terrace-r-<run>-<phase>-<role>` (and `-ip`), the label `terrace-rehearsal=<run>`,
only the run's own SSH key and firewall, one IPv4 Primary IP per server and no
IPv6, a create-only preview and saved plan, and cleanup that selects by name
and label, excludes every baseline ID and compares absence with the baseline
across every inventory kind.

| Shape | Input | Hosts | Install | Retire and replacement | Provider use |
|---|---|---|---|---|---|
| Pair | no shape key | app and relay | both roles | yes | leases 1 to 5 |
| Console probe | `"probeOnly": true` (original only) | relay | refused | refused | relay probes |
| Single host | `"roles": ["app"]` (original only) | app | app only | refused | [Lease 8](#lease-8-result-2026-12-18) |

The single-host shape is for proving one installable app host on provider
hardware, for example the production profile, without the relay. Its preview
and plan must create exactly the app server and its IPv4. Every review file
now records `roles`, for every shape and phase, and apply refuses a review
whose roles differ from the input; a review from before this field authorizes
only an input without `roles`. Provider actions (Rescue, console, installed
boot), the binding and the disk pin, inspect and install in
`infra/nixos/rescue_install.py` accept only the app. `retire-original` and a
`replacement` phase are refused, so the lease ends with `cleanup`. For every
shape, `retire-original` now also reads the original's reviewed input, review
and dispatch files, and fails closed before deleting anything if one is missing
or altered. For a pair, retirement and replacement both require the original
service receipt for this run, the exact two server IDs, stopped writers,
an idempotent bootstrap, distinct gateway and relay snapshot IDs, role
signatures, repository and escrow input digests, and the protocol, PVC and
deployment records consumed during recovery. A changed live server
or IP ID blocks retirement. Final cleanup remains available for an interrupted
create with no service receipt. These local evidence checks do not establish
that storage is still readable. The replacement repeats the full repository
read and compares the recorded identities before copying data.

The service proof in `infra/nixos/rehearsal_services.py` needs the
pair and refuses a single-host cohort. `relayType` stays in the input, as `appType` does for
the probe, and is unused. [Lease 8](#lease-8-result-2026-12-18) used this shape on Hetzner.

## Lease 5 result (2026-11-20)

Known-full lease 5 (run `efc9794a`, staged at Womb trunk `bb0d526`, armed 16:12:52
UTC, final audit 17:43:20 UTC, about 90 minutes) passed end to end: all 46 steps finished with
status 0, no guard failed, and everything was torn down. The orchestrator read the
receipts on the builder. It is the first lease to run the service phase, the
backup to a repository on the build machine (off the leased hosts only: not a
storage provider account and not off-site), the retirement of the original pair and the restore onto a
replacement pair on the provider; leases 1 to 4 had proven only create, install and
boot from disk.

- Both pairs (original and replacement app and relay) were installed from stock
  to RAM to disk and booted from it. The service phase (`infra/nixos/rehearsal_services.py`)
  authenticated both hosts, then on the gateway ran PostgreSQL, Keycloak, nginx,
  the CMS and website (explicit migration), the sweep timer, K3s with a retained
  volume probe, Documenso (migrated, bootstrapped, started, health check only) and
  Windmill (migrated, its database role boundary checked, then server and worker
  started with the server's `/api/version` answering and the worker active) and
  Vaultwarden (migrated, started, its bootstrap unit run, `/alive` answering), the
  last two for liveness only; on the relay it ran
  Headscale and nginx with one synthetic user. Browser, signing, automation and
  peer-topology checks are not part of this phase.
- 198 protocol assertions passed before the backup and again after the restore, with
  the website lifecycle steps in both phases (after the restore: the pending
  invitation redeemed, sign-in, link, both members erased, the sweep, the outbox
  redacted).
- Both hosts backed up through the native backup module to an encrypted restic
  repository that was a directory on the build machine, reached by a reverse SSH
  forward from each host (off the leased hosts only; no storage provider account,
  no off-site copy, no drill of recovery after losing the builder); the
  supervisor's check (`restic check --read-data` and a snapshot inventory) passed.
  The originals were retired with scoped absence and baseline-preservation checks.
  The replacement pair restored each role from its snapshot: native database
  adoption, K3s retained volume (the local-retain persistent-volume data under the
  host's own `/var/lib/rancher/k3s/storage`, carried through the backup and copied
  back; the probe's marker was read back, a new write succeeded and the node and
  volume identities matched; it is not a provider volume), and the relay's
  Headscale state with its identity and private HTTPS unchanged. The run's
  certificate authority, TLS files and repository password were not restored from
  the backup: the operator tooling supplied them again, checked by digest.
- Teardown: the final audit recorded all provider resources and scopes off, the
  baseline preserved and the existing server still running; a later read-only
  provider inventory showed only the pre-existing baseline.

Scope: synthetic data on private, temporary hosts. No real members, public DNS,
public certificate authority, mail, payments or public service exposure (the hosts had public addresses with operator SSH ingress only). One run, on one
day, on one choice of server types. Not proven by this lease: anything in production
profile mode (`terrace.production`), ACME, the Keycloak administration tool, real
data migration, cutover, alerting.

## Lease 8 result (2026-12-18)

Womb `2a2b448` ran the production app role on one disposable Hetzner
CPX42 with `instance = "rehearsal"`. The previous release was
`680ad56`. The signed release update installed the [website and CMS
pin](https://github.com/terracefclub/womb/pull/101) at `d3a7ba3`.
The run used synthetic state, a private CA, a restricted SSH path and
a temporary SFTP repository on the Linux builder.

| Test | Observed |
| --- | --- |
| Install and first boot | Installed from the RAM environment, booted from disk with the pinned operator key, checked rejected login paths and verified that writers stayed down until adoption. |
| Adoption and backup | Delivered encrypted inputs, removed staging, adopted the host and migrated the CMS. The first backup took 34.4 seconds. A full off-host read passed. Verified the events page, CMS API and OIDC discovery over HTTPS. |
| Reboot and update | Reached running in 35.5 seconds. A signed change activated in 9.6 seconds and rolled back in 4.2 seconds. |
| Website release | Refused the change with the site up. Took a second backup in 35 seconds after stopping writes. The migration advanced from 11 to 12 ledger entries in 3.9 seconds. Repeating it applied nothing. The three HTTPS checks passed again. |
| Spare signer and SSH | Refused the initrd change without boot activation. Booted the spare-signed generation, then restarted SSH on a separate change. Both sessions and the backup tunnel survived. The original key reconnected. |
| Failure handling | A failing unit left its generation running. Explicit rollback recovered it. A failed bootloader update automatically restored the previous default and the reboot returned to the expected system in 35.6 seconds. |
| Final state | All 13 host steps passed. No failed units remained. A full off-host restic read verified both snapshots. The last boot recorded one pre-authentication SSH reset, consistent with the banner probe closing early. Its source is unconfirmed. |

The [driver exited 0](https://github.com/terracefclub/womb/issues/11#issuecomment-7847072376) at 16:45:22 UTC. Three absence reads confirmed removal
of the temporary server, IP, firewall and SSH key. The independent inventory
matched the baseline. The expiry timer was disarmed and the temporary
repository and run credentials were removed. A further read at 16:45:25 UTC
matched all 12 resource categories. Neither the public site nor the original
server was changed. The builder had zero rehearsal guests, units, processes
or open leases. All 62 driver and 31 host evidence hashes verified.

This run did not replace a host, restore the latest release in the cloud,
exercise an independent storage provider or test the relay and optional
services. The [December 17 builder proof](https://github.com/terracefclub/womb/issues/11#issuecomment-7804293745)
covers all-services recovery on VMs. [Lease 5](#lease-5-result-2026-11-20)
covered cloud replacement on the older rehearsal profile. The next
replacement drill needs a fresh plan and approval, the originals offline,
and application checks against recovered data before enabling side effects.
No production DNS or traffic changed.

### Next replacement test

1. Extend the **pair** driver in an isolated fixture and test interruption
   at every boundary. The single-host approval cannot authorize this shape.
   Keep a separate expiry guard, baseline inventory and cleanup allowance.
2. Boot the app and relay with synthetic inputs. Record a persisted CMS
   edit and media hash, a member's access and denial cases, OIDC signing
   identity and a connected peer. Capture both role backups. Record the
   timestamp of the last write covered by each.
3. Fence the originals and verify they cannot accept writes. Only then
   restore onto blank disks. Follow [restore promotion](restore-promotion.md)
   with writer timers held. Verify the same data and identities, including
   a peer reconnect and a denied action. Record elapsed outage and lost
   writes. Verify optional services in the all-services suite separately
   until their placement and backup ownership are part of this pair.
4. Restore independently of the builder before claiming off-site recovery.
   Test retention and explicit purge with disposable fixtures in separate
   scopes. Repeat inventory and local cleanup checks on every exit,
   including an interruption. Keep public DNS, payments and mail disabled.

#### Integrated encrypted recovery test

Use a Womb shell with Restic available. Check that both tests run. A skip
does not demonstrate encrypted recovery. The GitHub supervision job runs
all four encrypted suites with a temporary copy of the upstream Linux
Restic 0.19.1 binary. The workflow verifies the pinned archive SHA-256
before extracting it and fails if setup fails. Check the release checksum
when updating the version. Developer shells continue to use the Nix package.

```sh
direnv exec . restic version
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_integrated.py -v
```

This combines the [locked provider fixture](production-pair-provider.md) with
the [two-role reader](../infra/cloud/rehearsal-pair-reader.md). It backs up
synthetic files to separate encrypted repositories and takes a fresh export
per role at each checkpoint. The original directories are gone by the second
read. Both restores go to new directories. Two negative runs corrupt the
relay export, one before retirement and one before restore. Each requires the
actual Restic full-data check to fail for that exact export. The workflow
must then skip the protected action, close the lease, restore the baseline
inventory and remove its temporary data. The fixture removes the encrypted
repositories at test exit.

Provider responses, host installation, access and peer checks are simulated.
The reader, storage and hosts use one machine. Live host boot, independent
remote storage and reconnection still need a supervised cloud run.

#### Offline production pair workflow

Run the fixture from a clean Womb checkout with the development shell enabled.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_production_pair.py -v
```

`infra/cloud/rehearsal_production_pair.py` exposes `Workflow.run(approved_sha256)`
for a fresh private run directory and a typed `Operations` adapter. Its plan
digest binds a new pair run ID, the staged creator and production inputs, the
adapter, the complete baseline inventory digest, builder/storage/reader
scopes, the expiry, and each operation's time budget. The workflow uses the
same protected windows and teardown reserve as the app-only driver. It checks
the private lease, reviewed create-only dispatches, exact app and relay server
and IPv4 bindings, firewall, and attachments through the existing lease
validators. Both replacements need new server, IP, disk and installed SSH key
identities. The checked-in fixture exercises the provider receipt and deletion
logic in memory, and backs up, reconciles and restores synthetic files across
separate local fixture directories.

The original pair seeds one synthetic CMS edit and media file, OIDC and member
identities, and a relay control identity and peer. Write holds and the last
covered writes are observed before backup. The retirement step receives matching
snapshots for both roles, a complete read and reconciliation from the approved
independent reader, and a fresh confirmation that the originals stayed held.
The workflow records those facts in a private recovery proof before dispatch,
bound to the exact original review chain and created IDs. Exact original
absence gates the replacement. A second independent full read
must pass before either restore. The replacement must match both sets of data
and identities and demonstrate peer reconnect, allowed reads and denied private
access and mutations with the side-effect holds intact. The receipt records the
last covered write per role and elapsed time from the original hold to successful
verification. It measures this fixture only.

Every admitted run attempts teardown, including interrupted preflight and a lost
arm acknowledgement. The adapter stops and verifies its exact writer processes
before provider cleanup. Cleanup checks three absence reads with resolved
dispatches, then independent inventory and local checks run even if cleanup
failed. The expiry guard is disarmed only after all these checks pass and then
read back. A failed check reports `teardown-unverified` and leaves the expiry
undisturbed where possible. A failed evidence write cannot skip cleanup. A missing
final receipt downgrades a pass to `evidence-incomplete`. The
first execution leaves an exclusive start receipt, including when it is
interrupted or the result receipt cannot be written. Storage is retained in its
approved disposable namespace, with any storage charges accounted for separately
from the compute and IP cleanup.

The workflow fixture exercises ordering and failure recovery locally.
These components now implement individual operations:

- [Provider adapter](production-pair-provider.md) and [transition lock](production-pair-transition.md)
  for reviewed creation, retirement and final cleanup.
- [Expiry guard](production-pair-guard.md) for the lease and local writer units.
- [Production installer](production-pair-install.md) for both roles in both cohorts.
- [Snapshot reader](../infra/cloud/rehearsal-pair-reader.md) for full verification
  of an exported repository against a separate trusted manifest.
- [Production promotion drill](restore-promotion.md#5-the-promotion-drill) for
  simultaneous loss of both original disks on a private VM network.

There is no end-to-end live pair command yet. The provider, host and reader
operations must be composed under one supervised plan. The independent reader
needs a protected export and expected file hashes from the backup writer.
Live acceptance also needs real application and peer checks with writes held,
a separate off-site destination, verified cleanup, a safe window and fresh
approval. The local reader alone proves neither geographic separation nor
access from a second machine. Keep the earlier PVC-based retirement path
separate from the production pair.

### Encrypted synthetic pair recovery

Run this from the Womb shell on a trusted machine. It needs restic on PATH.
The integration test creates two disposable encrypted repositories, runs the
pair workflow with a simulated provider, and restores from a copy after deleting
the source. It rejects a wrong password, swapped IDs, changed state, altered
configuration and damaged packs. Each restic invocation times out after 40
seconds. CI runs the input guards and skips the integration when restic is
unavailable. Check that both tests actually ran before recording a drill.

```sh
direnv exec . restic version
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_restic.py -v
```

For the two-machine drill, use fresh, private, canonical 0700 directories
outside any checkout. Use the same reviewed source and restic on both machines.
The producer creates only a new destination under the operator's existing
private directory. Use synthetic data only. The escrow is disposable and
contains test passwords. Keep it separate from storage when transferring the
fixture. Never use this tool with real credentials, a live repository or an
untrusted bundle.

```sh
# Producer. Keep the digest on a separate authenticated channel.
umask 077
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_restic.py produce \
  "$private/source" > "$private/manifest.sha"
```

Copy `source/bundle/storage` and `source/bundle/snapshots.json` over an
authenticated connection to an empty 0700 `$reader/bundle`. Transfer
`source/bundle/escrow` separately using the same private permissions. Deliver
`manifest.sha` to `$reader/manifest.sha` independently of the repository.
Verify removal of the producer's disposable source before reading the copy.

```sh
# Reader. Supply the producer's digest, never a digest recomputed from the copy.
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_restic.py recover \
  "$reader/bundle" "$(cat "$reader/manifest.sha")"
```

Readback checks the approved manifest, both repository configurations, escrow
hashes and exact snapshot IDs. It runs `check --read-data` without cache or
locks, restores into fresh temporary directories with `--verify`, and matches
all six synthetic file hashes. Remove only the dedicated synthetic exports
and digest files from both machines on every exit and verify their absence.
The test cannot establish geographic separation, application behavior, or
recovery from a third-party storage failure. The simulated provider retains
the workflow fixture's synthetic clock and identities.

## Production lease host (prepared for lease 6)

The owner approved one more lease (lease 6) on 2026-11-26, to install the
**production** app profile on one Hetzner server and exercise its first boot,
adoption, a reboot and the signed deploy path. **Lease 6 stopped at step 0.8a and lease 7 at step 1.2a** (see the [driver status](#production-lease-driver-lease-6)). What
follows is the committed install side only. It has been evaluated and built on
the Linux builder, and the [VM rehearsal](#vm-rehearsal-of-the-host-steps) installed
and booted them and ran every host step against them. The first provider
installation is recorded in [Lease 8](#lease-8-result-2026-12-18). The provider
side is the single-host cohort above (`"roles": ["app"]`) and the backup repository is the
[throwaway SFTP repository](#throwaway-sftp-repository-for-the-production-lease-host)
below (`infra/cloud/rehearsal_sftp.py prepare|start|status|stop|forward`; defaults
7200 s runtime, 2048 MiB, 200000 entries); the host steps driver and its VM rehearsal
are [below](#host-steps-driver), and the lease driver is [below](#production-lease-driver-lease-6).

**Hardware.** `nixosModules.hetzner-production-hardware` (`infra/nixos/flake.nix`):
the cloud disk module (GPT, 512 MiB ESP, ext4, systemd-boot with
`canTouchEfiVariables = false`, so the removable `EFI/BOOT/BOOTX64.EFI`) and
`infra/nixos/hetzner-hardware.nix` (the QEMU guest profile's virtio drivers in the
initrd, DHCP on every interface). This is the hardware part leases 3 and 5
installed with the rehearsal profile; see the
[hardware module interface](production-profile.md#hardware-module-interface).

**The builder.** `infra/nixos/lease-host.nix` composes
`infra/nixos/production-config.nix` (role `app`) with that hardware module and a
lease host module: `instance = "rehearsal"`, host name `app`,
`web.terrace.invalid`, `cms.terrace.invalid`, `identity.terrace.invalid`,
`memoryMiB = 15360`, manual TLS (the leaf and key are pushed as `tls/*`) with the
run CA trusted by the CMS, website and expiry check, and **two** trusted deploy
keys, the build machine's and the offline spare the owner keeps (owner decision
2026-11-26; the builder refuses any other count). There is no rehearsal harness:
no synthetic users, no bootstrap administrator, no protocol scripts. Its inputs
are the run's, passed at build time and never committed:

| Input | Meaning |
| --- | --- |
| `disk` | the whole disk the Rescue probe recorded (`/dev/sda` on every CPX server leased so far) |
| `operatorKeys` | the run's installed operator key (not the bootstrap root key) |
| `escrowRecipient` | the run's throwaway escrow key, public recipient |
| `deployKeys` | the two Nix public keys |
| `runCa` | the run CA certificate, as a path |
| `backupPort`, `backupHostKey` (`backupAddress`, default `127.0.0.1`) | the throwaway SFTP endpoint (`rehearsal_sftp.py`, below) as the host reaches it: the near end of the reverse SSH forward `rehearsal_sftp.py forward` prints, pinned to the endpoint's ed25519 host key (the `knownHosts` key in the receipt `start` prints). The repository is `sftp:terrace@<address>:app`, as that receipt names it; the known_hosts line is `[<address>]:<port> <key>`; the SFTP client key is the store's `backup/primary/sftp-key` (its public half from `terrace-secrets public app backup/primary/sftp-key`) |
| `previousWebArchive`, `previousCmsArchive` | the kept `680ad56` release the host is installed at |
| `webArchive`, `cmsArchive`, `tfcSource` | the pinned release from `platform/website-release.json` and its TFC source for the identity contract |
| `wombRevision` | optional, recorded in each manifest |

Outputs: `install`, a JSON file naming the role, the disk device, and V0's
toplevel, Disko script and installer; `variants`, a JSON file naming the seven
toplevels below; `systems`, the evaluated systems (for the evaluation check).
Each variant extends the one the lease runs before it, the way
`platform/production/deploy-test.nix` makes its variants (`extendModules`), so it
differs from the running system by its change alone:

| System | Lease step | Change | What `activate` should do (not run) |
| --- | --- | --- | --- |
| V0 | install | the production app at `680ad56` | installed by `rescue_install.py` |
| V1 | plain switch, then rollback | an `/etc` marker | switch |
| release | release change with migration | `680ad56` to the pinned release and its migration list | switch; down until the CMS migration |
| V2 | boot into a new generation | one more initrd driver (`virtio_input`) | refuse without `--boot`, then `--boot` and a reboot |
| V3 | a switch that restarts sshd | `services.openssh.settings.LogLevel = "VERBOSE"` (sshd's restart trigger is its config file) | switch, restarting sshd |
| V4 | a failed switch | a unit wanted at boot that fails and restarts, as in the update drill | register the generation, switch, fail (exit 4): the new system runs, nothing is set back |
| V5 | a switch that fails before switching | `boot.loader.systemd-boot.extraInstallCommands` exits 1 (added 2026-11-27) | fail at the boot loader step (exit 1) and set the boot default back to the running system by itself |

The evaluation check (`infra/nixos/production-eval-check.nix`) asserts that V0
to V3, V5 and the release change break no production invariant and V4 breaks exactly
one (its unit); that only V5 has a boot loader install command; that the kernel, initrd and modules are V0's in V1 and the
release change and differ from it only in V2's initrd; that only V3 changes the
sshd configuration; the manifests' release and migration list; the two trusted
keys with Nix's defaults otherwise; the backup repository and its pin; and that
the lease host with the production instance, free-form sshd configuration, an
extra unit at boot, password login, an extra port, an extra service or a
container daemon is rejected, as are builder inputs with one deploy key, a
repeated key, a privileged or non-IPv4 backup endpoint, another host key type or
a CA given as a string.

**The host key and the plan.** `terrace-secrets host create app --role app`
stages the host's private key and stores its public half. After
`rescue_install.py ... --inspect-disk` has recorded `<phase>-app-disk.json`,
`infra/nixos/lease_install_plan.py` writes, in the lease directory, exactly what
`rescue_install.py --install-approved-sha` checks: `<phase>-app-install.json`
(the disk receipt's digest and V0's three store paths),
`<phase>-app-installed-ed25519` (the staged private key, byte for byte) and
`<phase>-app-installed-known-hosts` (`<IPv4> ssh-ed25519 <key>`, from the
store's public half at the receipt's address). It refuses a staged key that is
not the stored one, the installer's own key, build outputs for another disk than
the receipt's (the Disko script formats the device it was built for) or another
role, store paths that are not a system, a Disko script and an installer, and
any existing file or link at an output path (each file is created new, mode 0600,
never through a link). It checks that the store paths exist before writing
anything, validates the plan with `rescue_install.checked_plan` and prints the
digest to approve; if a step after the first write fails, it removes exactly the
files it created (the key copy overwritten first), so a rerun starts clean. The installer writes that key to
`/mnt/etc/ssh/ssh_host_ed25519_key`, the only host key the production sshd and
sops use, and `terrace-secrets push` pins the same stored key, so no step trusts
a key on first use. `rescue_install.py` itself is unchanged.

```sh
# Build machine, in the run directory's terms (paths are examples):
terrace-secrets host create app --role app   # prints the staging directory, e.g. $STAGE
# Repository root, shared lock; the inputs file is private to the run:
nix build --impure --option builders "" --out-link "$RUN/lease" \
  --expr '(import ./infra/nixos/lease-host.nix (import /run-dir/lease-inputs.nix)).install'
nix build --impure --option builders "" --out-link "$RUN/variants" \
  --expr '(import ./infra/nixos/lease-host.nix (import /run-dir/lease-inputs.nix)).variants'
# After the disk receipt exists:
python3 -B infra/nixos/lease_install_plan.py "$LEASE" original app --outputs "$RUN/lease" \
  --host-stage "$STAGE" --host-public "$TERRACE_SECRETS_STORE/hosts/app/ssh_host_ed25519_key.pub"
python3 -B infra/nixos/rescue_install.py "$LEASE" original app --install-approved-sha <printed digest>
```

Unit tests (CI): `python3 -B infra/nixos/test_lease_install_plan.py -v`, which
also runs `rescue_install.install` on the written files through its authority,
disk receipt, plan and installed-key stages (it stops at the first remote
command).

Ran on 2026-11-26 on the Linux builder, with throwaway inputs (public halves
only kept): the evaluation check (PASS, including the lease host, its variants
and the Hetzner hardware module); builds of `install` and `variants` (each of
the six system closures about 2.6 GiB, the Disko script's closure 357 MiB, the
installer's 51 MiB); and `lease_install_plan.py` against those real outputs,
with a throwaway secrets store (`terrace-secrets host create app --role app`)
and a stand-in disk receipt at a documentation address: the plan passed
`rescue_install.checked_plan`, the installed key equalled the stored host key
and the pin carried it. The comparison of derivations with trunk showed every
flake check, VM proof and rehearsal driver unchanged. Since then (2026-11-27) the
install, the boot, DHCP on the production closure, every variant's activation and a
backup to the SFTP endpoint ran in the VM rehearsal below. At the provider,
lease 6 stopped at step 0.8a and lease 7 at step 1.2a (see the lease driver status).

## Host steps driver

`infra/nixos/lease_host_steps.py` carries out the lease 6 run sheet's host steps 2.1 to
6 against one installed production app host over pinned SSH. The same program serves
the VM rehearsal below and the lease. The lease wrapper adds only the
provider's create and teardown around it. Lease 6 was approved once on 2026-11-26 and
stopped at step 0.8a; lease 7 stopped at step 1.2a.

```sh
python3 -B infra/nixos/lease_host_steps.py list            # the steps, guards, expected observations, evidence
python3 -B infra/nixos/lease_host_steps.py prepare RUN --terrace-secrets TS --openssl OPENSSL --ssh-keygen KEYGEN \
  --web-archive W --cms-archive C --previous-web-archive PW --previous-cms-archive PC --tfc-source TFC --womb-revision SHA
# build (import infra/nixos/lease-host.nix (import RUN/lease-inputs.nix)).install and .variants, install V0, then:
python3 -B infra/nixos/lease_host_steps.py pin RUN --address IPV4 [--port 22]
python3 -B infra/nixos/lease_host_steps.py run RUN --address IPV4 [--port 22] --evidence NEW_DIR --variants VARIANTS \
  --rclone RCLONE --restic RESTIC --sops SOPS --terrace-secrets TS [--steps 2.1,3.1 | --from 5.1 --to 5.3] [--dry-run]
```

`prepare` is run sheet step 0.6 (exit 0 done, 1 failed, 2 refused, 4 interrupted, 3 a
private scratch file could not be removed, named). It handles INT, TERM and HUP, so the
CA key and the leaf files are wiped on every path. In the 0700 run directory it creates, each file new:
- the installed operator key `host-operator-ed25519`;
- the two Nix signing keys `deploy-key.sec` and `spare-key.sec`, with their public
  halves;
- the escrow identity `escrow.age`;
- the secrets store `secrets/`: `escrow create`, `host create app --role app --stage
  host-stage`, `generate`, then `tls/certificate` and `tls/key` set from a P-256 run CA
  leaf for the three `.invalid` names, then `check`;
- `run-ca.pem`, the run CA certificate (the CA and the leaf are valid 30 days: the host's expiry check fails a certificate with fewer than 14 days left, and `prepare` checks that the leaf clears it by a week). The CA key and the leaf files are overwritten
  and removed before it exits;
- the SFTP directory `sftp/` (`rehearsal_sftp.py prepare` with the store's
  `backup/primary/sftp-key` public half);
- the build inputs `lease-inputs.json` and `lease-inputs.nix`.

`pin` writes `host-known-hosts` from the store's host key: `<address>` at port 22,
`[<address>]:<port>` otherwise. The lease tooling's bootstrap root key stays
`operator-ed25519`; the driver uses it only to show that the installed host refuses
it.

`run` refuses (exit 2, nothing contacted) any of these:
- a run directory or key that is not private;
- a known-hosts file that does not pin the store's key at that address and port;
- two equal deploy keys;
- a variants file without exactly `v0`, `v1`, `release`, `v2` to `v5`, or a variant
  store path missing on the build machine;
- a tool (`--rclone`, `--restic`, `--sops`, `--terrace-secrets`, `--curl`, `--ssh`,
  `--nix`) that is not an executable file;
- `--sftp-seconds` outside the helper's 300 to 14400;
- a missing deploy tool, SFTP helper or release file;
- a bootstrap key or operator key that is not an ed25519 SSH private key, an operator
  `.pub` that is not that key's, or a bootstrap key equal to the operator key (the
  2.1 probes would pass on nothing);
- an existing evidence directory, or a leftover `host-steps/` scratch directory.

Before the first step it decrypts the run's store in memory (through a pipe, never a
file) and gives the redactor every value of 16 characters or more, except the public
TLS certificate. Every generated value is far longer; a shorter one would be named in
`summary.json` and not matched. A value of the store that is not secret and is 16
characters or more would make a step fail closed if a command printed it; today the
store holds no such value besides the excluded certificate (the app's store has
generated hex values, the SFTP client's private key, the TLS key and the certificate).

Then it runs one step at a time. It stops at the first non-zero exit or failed guard
with no retry (G1). A reverse forward that died is a failed step, except right after
a reboot (4.1, 5.3, 5.5) or the sshd restart (5.4): there it is opened again and the
receipt says so. After the steps it runs only its own clean-up, every item whatever
the others did:
- the reverse forward, the HTTPS forward and the second session, by recorded PID
  (SIGINT, SIGTERM, then SIGKILL, each after a grace period);
- `rehearsal_sftp.py stop` whenever a start was attempted. The helper's unit names
  are derived from this run's SFTP directory (`rehearsal_sftp.py units`), so the
  driver then lists exactly this run's two units; any still loaded (a `start`
  interrupted before it wrote its receipt, which `stop` needs) it stops itself by
  those exact names with `systemctl --user stop` and lists them again. Another run's
  units are never listed or stopped. Still loaded after that, or a listing that
  fails: exit 3. The helper itself treats TERM and HUP like INT, so an interrupted
  `start` stops what it launched before it exits;
- the repository password file and its scratch `host-steps/`, each verified gone.

A first signal interrupts the running step (it gets a receipt saying so); later
signals are ignored until the clean-up and the evidence are written.

It never touches the host in clean-up, and never deletes the run directory or the
caller's material.

Exit codes:

| Code | Meaning |
| --- | --- |
| 0 | Every selected step passed |
| 1 | A step failed (or the store could not be loaded into the redactor); clean-up ran and was verified |
| 2 | Inputs refused |
| 3 | Clean-up could not be verified (escalate) |
| 4 | Interrupted; clean-up ran and was verified |

The evidence directory holds:
- `steps.log`, one line per step and exit (the final audit, 7.5, included), plus the start, redactor, interruption and
  clean-up lines;
- `transcripts/<step>.log`, with every command, exit code and output. Output that
  carries a PEM, OpenSSH or age private key marker, a line of the run's private key
  files, a Nix secret key, or a value of the run's store fails the step and is never
  written. The redactor does not know secrets that are not in those files or the store
  (for example a value a host service derives and logs), and does not catch a value
  split across lines or encoded differently;
- `receipts/<step>.json`;
- `ledger.json` with the durations;
- `summary.json`;
- `SHA256SUMS`, written last.

SSH is always pinned: `StrictHostKeyChecking=yes`, no global known hosts, `BatchMode`,
`IdentitiesOnly`, ed25519 host keys only, and no agent. Unit tests (CI):
`python3 -B infra/nixos/test_lease_host_steps.py -v`; they drive every step's body
with a scripted host (a good transcript passes; a failing transcript for each
assertion fails the step). Mutation check (any machine, several minutes; every mutant
must be killed): `python3 -B infra/nixos/host_steps_mutants.py`. Besides its listed
mutants it generates one for every assertion site of the driver (each call of its
assertion helper, in the steps and in the driver's own methods), making that one
assertion always hold: every assertion site is killed by a unit test, with no site
left to the VM rehearsal alone (the runner's allow-list `VM_ONLY` is empty). It also
runs the SFTP helper's tests, for the helper's mutants.

Asserted only by the VM rehearsal, not by a unit test: that the real hosts and tools
answer as the scripted transcripts do. Among them: the installed sshd's refusals and
its per-source penalties; the listeners and DHCP facts; the signatures read on the
host; what `activate`, `rollback` and the boot loader really do for V1 to V5; the real
reboots; restic against the real repository; TLS through the forward; sshd's restart
in 5.4 and what the sessions see; that the pinned OpenSSH accepts `ssh-keygen -y -P ""`
on the unencrypted installed host key (step 3.2's push uses it); and the SFTP helper and
`systemctl --user` under interruption.

What each step does, by the documented operator commands
([host updates](host-updates.md), [production profile](production-profile.md#cold-start-of-a-new-deployment)):

| Step | Commands and assertions |
| --- | --- |
| 2.1 first-boot window | Pinned operator SSH, then the refusal probes 7 s apart (sshd's per-source penalties: four back to back lock the source out for about 15 s, see [production profile](production-profile.md#invariants-enforced-at-evaluation)), then the operator login again. A wrong pin, `root@`, password and keyboard-interactive (the host lists only `publickey`) and the bootstrap key (as `operator` and as `root`) are refused. Booted and current system V0; `not adopted: no writer starts at boot`; `terrace-production.target` and every unit it wants inactive; `sops-install-secrets` not succeeded; only TCP 22 listens; TCP 443 at the host's address does not answer (not applicable through the VM's loopback forward); `/sys/firmware/efi`, `bootctl status` names systemd-boot; a global IPv4 address leased by DHCP; `df`; closure size |
| 3.1 | `rehearsal_sftp.py start` (runtime 14400 s, the helper's maximum), then `ssh -N -o ExitOnForwardFailure=yes -R 127.0.0.1:<backup port>:127.0.0.1:<endpoint port>` as `operator`; the host binds it on loopback only and it answers with the endpoint's SSH banner. Reopened after each reboot |
| 3.2 | `terrace-secrets push app --address --port --identity` (no `--rehearsal`: the store has no `rehearsal/*` entries), `Installed <n> encrypted secrets.` and `Host state: not adopted`; `host unstage`; on the host `terrace-secrets verify` PASS, `sops-install-secrets` succeeded |
| 3.3 | `sudo terrace-production adopt --new` (it reads the repository through the forward: not initialised, so new); every wanted unit active except the CMS and website, skipped by their migration condition |
| 3.4 | `systemctl start terrace-cms-migrate.service`: marker and ledger the installed release's (`680ad56`); start the CMS and website; `terrace-backup init primary`; `systemctl start terrace-backup.service`; one snapshot of host `app`; the hourly freshness check run once after it (it fails until the first backup exists); on the build machine `restic check --read-data` of the endpoint's repository directory, the password decrypted with the run's escrow into a 0600 file removed at once |
| 3.5 | An SSH local forward to the host's `127.0.0.1:443`; `curl --cacert run-ca.pem --resolve`: OIDC discovery (issuer `https://identity.terrace.invalid/realms/terrace`), the CMS `/api/events?limit=1`, the website `/events/`, each 200 |
| 4.1 | No busy unit or job; `sudo systemctl reboot`; back with the same pinned key and a new boot ID; `systemctl is-system-running --wait` says `running`; V0 booted; adopted; every wanted unit active; nothing failed |
| 5.1 | Guard: no writer timer within 10 minutes, deploy path on with two keys. `terrace-deploy.sh` with the working key; step 5's record; `activate V1 --dry-run` exits **0** (the release does not change, so no NOT READY); step 6's quiesce without a backup; dry run; `activate`; the timers stopped again (H10); record `success`; the marker file; `rollback --dry-run`, `rollback` to V0; restart after quiesce |
| 5.2 | The release system with the working key; dry run with the site up exits 3 (`NOT READY`); step 6 with the pre-update backup (a second snapshot the same day, against H2: synthetic data); dry run 0; `activate` records `switched; down until the CMS migration` naming exactly the CMS and website; timers stopped again; step 10 twice (marker and ledger the pin's, the second run applies nothing); steps 11 to 13 (verify, `terrace-tls check`, the timers); HTTPS again. Step 9 (realm) is not run: no administrator account on this host |
| 5.3 | V2 signed by the **spare key only** (its toplevel on the host carries the spare's signature and not the working key's); `activate V2 --dry-run` and `activate V2` refused (`initrd differ(s) ... repeat with --boot`), nothing changed; `--boot` dry run and activation; `status` warns; reboot through the boot loader; `/run/booted-system` and its initrd are V2's |
| 5.4 | V3; a second session printing once a second; the activation over `ssh -tt`; recorded: the activating session's exit, whether the second session and the reverse forward survived, the sshd PID and invocation before and after, whether the same key reconnects, the switch journal's lines on sshd; asserted: the switch records `success`, sshd runs `LogLevel VERBOSE`, the key reconnects |
| 5.5 | V4: `failed (exit 4)` naming `terrace-lease-broken.service`, `revert` null, `bootDefaultAfter` V4's generation (it runs), then `rollback` to V3. V5: `failed (exit 1)`, `switchExit` 1, `revert {from V5, to V3, result success}`, `bootDefaultAfter` V3, the client's revert line, `status` without WARNING, then a reboot that boots V3 |
| 6 | Generations, the deployments log, boot entries, disk and ESP use, this boot's journal errors, failed units, `status`, closure size, the snapshot count read on the build machine |

Where the run sheet's plan was wrong or silent, the driver follows the tools and this
document says so:
- V1's dry run exits 0, not 3 (NOT READY): V1 does not change the release, and exit 3
  is only for a release change (step 5.2 asserts it).
- Step 5.5 cannot show the automatic revert with V4. V4's switch does switch (exit 4)
  and the new system runs and is the boot default, so nothing is set back. V5, a
  switch that fails at the boot loader step, was added for the revert (both cases in
  [host updates, section 1.5](host-updates.md#15-the-deploy-path-option-1-of-u0-opt-in)).
- `push` needs no `--rehearsal`: the store has no `rehearsal/*` entries.
- `terrace-deploy.sh` takes no port. Through a forwarded port the driver passes
  `--address 127.0.0.1:<port>`, which Nix's `ssh-ng` store URL turns into `ssh -p`
  (Nix 2.35.2, checked); the command the script prints is then wrong (backlog).
- TCP 443 at the host's address cannot be probed through the VM's loopback forward
  (recorded as not applicable); at a lease it is asserted.
- Step 9 of the update procedure (the realm) is not run: there is no administrator
  account on this host (no rehearsal harness).
- Step 5.2's pre-update backup is the day's second snapshot, against H2: harmless on
  synthetic data.
- The hourly backup freshness check fails until the first backup exists; step 3.4 runs
  it once after that backup.
- The run sheet's G7 window (the sweep at 03:30 UTC and the arming block) stays the
  wrapper's; the driver guards only "no writer timer within 10 minutes" before each
  update step.
- One activation is signed by the spare key only: V2, in step 5.3.
- `systemctl --user` (the SFTP helper) needs `XDG_RUNTIME_DIR`. The lease driver
  passes `/run/user/<uid>` to every child (below); this driver derives the same value
  only when it is missing, so the two cannot disagree.

## VM rehearsal of the host steps

`infra/nixos/test_lease_host_vm.py`, run by `infra/nixos/lease-host-vm-run.sh`, gives
the driver a host installed the lease's way. One UEFI/KVM guest is shaped like the
CPX42 except for its memory:
- OVMF with a private variable store;
- 8 vCPUs and 8 GiB, because the builder is shared (`platform/heavy-room`); until
  adoption the fixture shows the size check the declared size in `/proc/meminfo`;
- one 320 GiB sparse qcow2 disk on virtio-SCSI (`/dev/sda`) beside a CD-ROM;
- a virtio NIC on QEMU's user network, whose built-in DHCP server hands out the
  address.

It boots the pinned Debian 13 stock image. Then the fixture:
- runs `lease_host_steps.py prepare` and builds V0's install outputs and the seven
  variants with `lease-host.nix`;
- proves the stock guest's host key by the keyed banner, kexecs the RAM installer
  (`stock_kexec.dispatch`, `verify_ram`) and records the disk receipt
  (`inspect_ram_target`, 320 GiB);
- writes the plan and the installed key with `lease_install_plan.py` from the store's
  staged key;
- installs V0 with `rescue_install.install` and the approved digest (store copy,
  `FORMAT`, target copy, `FINISH`);
- resets the guest (the provider's reboot into the disk). The firmware boots
  systemd-boot through `\EFI\BOOT\BOOTX64.EFI`, and the installed production system
  takes its address by DHCP (`networking.useDHCP`, the Hetzner hardware module's
  path);
- runs `pin` and `run` against `127.0.0.1:<port>`, a loopback forward to the guest's
  port 22. `run` gets the command and the whole environment that the lease driver
  gives it (`rehearsal_lease_driver.py`, `run_steps` and `child_env`).

`APPLICATIONS=1` rehearses the demonstration of the full profile instead: the host steps of `lease_host_steps.py list --applications`.

The reboots in steps 4.1, 5.3 and 5.5 are real reboots of the guest through the
firmware and the boot loader. Only the provider binding, the bootstrap review and the
store copy's address are substituted, as in `test_stock_kexec_native.py`. The guest is
stopped when the fixture ends, pass or fail.

How the VM differs from the provider:

| | VM | Hetzner CPX42 (leases 2 to 5) |
| --- | --- | --- |
| NIC | virtio-net-pci on QEMU's user network, `restrict=on` (no way out) | virtio NIC on Hetzner's network |
| Address | IPv4 from QEMU's DHCP server, `10.0.2.15/24` with a gateway at `10.0.2.2`; no IPv6 | public IPv4 from Hetzner's DHCP (a /32 with an on-link gateway); IPv6 disabled on the run server |
| Reached at | `127.0.0.1:<port>`, a forward of port 22 only, so TCP 443 cannot be probed from outside | its public IPv4, port 22 open to the build machine only by the provider firewall |
| Disk | qcow2 overlay on virtio-SCSI, `/dev/sda`, 320 GiB (sparse) | `/dev/sda`, 327,684,194,304 bytes |
| Firmware | the pinned nixpkgs OVMF with an empty variable store | Hetzner's UEFI |
| Console | serial captured by the fixture (bounded, scanned for key material); VGA unread | the provider console, which no tool here uses (H4) |
| Clock and timings | the build machine's load, KVM, local copies | real network copies and provider timings |

What it cannot show:
- the provider's create, binding and cleanup;
- the provider firewall (TCP 443 filtered);
- Hetzner's DHCP, NIC and disk;
- the provider console;
- real copy and reboot timings;
- anything about a second server.

Rerun on the Linux build machine, from a clean clone of the revision under test. The
command checks for 100 GB free on both datasets, runs the evaluation check, builds
the pinned tools and the kexec archive, and holds the shared heavy lock for the
evaluation, the build and the VM run. It writes the run's disks and keys only under
`~/work/terrace-rehearsal/<run>` and purges them by exact path at the end, pass or
fail. It keeps the evidence (fixture facts, driver evidence, build logs) in the
evidence directory:

```sh
infra/nixos/lease-host-vm-run.sh RUN_NAME EVIDENCE_DIR TFC_SOURCE NEXT_RELEASE_DIR PREVIOUS_RELEASE_DIR DEBIAN_IMAGE PORT
```

Before the fixture the runner waits out the hours in which the host steps would meet a writer timer (the backup at 03:15 UTC, the sweep at 03:30, the weekly check on Sunday at 05:30), because the update steps refuse to start within 10 minutes of one. It is heavy (seven system builds per run, because the run's keys are build inputs,
and an 8 GiB guest for about an hour) and is not a CI job.

**What ran (2026-11-27, on the Linux build machine, synthetic data, no provider).**
Development runs, each failure with its cause:

| Run | Ended | Cause | Fixed by |
| --- | --- | --- | --- |
| dev1 | `prepare` | the runner took `ssh-keygen` from openssh's `man` output (a multi-output package) | each tool by its `out` output, checked as an executable before the long stages |
| dev2 | `prepare` (the runner's preflight) | `terrace-secrets check` needs `TERRACE_ESCROW_RECIPIENT`, the recipient pinned in the host parameters | `prepare` and the driver set it from the store and `lease-inputs.json` |
| dev3 | step 2.1 | OpenSSH's per-source penalties dropped the fifth probe: four refusals back to back accrued 16 s | the probes 7 s apart, the operator login proven before and after ([production profile](production-profile.md#invariants-enforced-at-evaluation)) |
| dev4 | step 3.2 | **product defect**: the installer writes no `.pub` host key, and the host side of `terrace-secrets` read one (`FileNotFoundError during install`) | `terrace-secrets` derives the public key from the private key (unit tests) |
| dev5 | step 5.2 | the run's leaf was valid 7 days; the host's `terrace-tls check` wants 14 | a 30-day leaf, checked in `prepare` |
| dev6 | step 6 | the driver's own second read of the repository password matched its leak guard (nothing on the host printed a secret) | that read kept out of the guard; refusals name the command and the rule |
| dev7 | **pass** | | |

dev7 (a development head) passed every step:
- install 71 s; boot from disk 25 s; host steps 404 s;
- 2.1 40.9 s (the probe pauses), 3.3 56.5 s, 3.4 27.1 s, 4.1 35.0 s, 5.1 24.7 s,
  5.2 75.7 s, 5.3 49.8 s, 5.4 24.9 s, 5.5 58.0 s, 6 4.9 s;
- each of the three reboots: TCP 22 after 25.4 s, SSH after 26 s, `running` after
  32 to 34 s (the driver probes every 5 s);
- 2.1: DHCP leased `10.0.2.15/24` on the installed system's NIC, and only TCP 22
  listened;
- the V0 closure was 2.76 GB, and the ESP held 72 MB after seven generations.

What step 5.4 recorded:
- `sshd.service` restarted, with a new main PID and invocation;
- the activating session stayed open and printed the result;
- the second session kept printing and the reverse forward kept answering;
- the same key reconnected.

What step 5.5 recorded:
- V4: `failed (exit 4)`, `revert` null;
- V5: `failed (exit 1)`, `revert {from 7, to 5, result success}`, `bootDefaultAfter`
  5, and the reboot booted generation 5.

One passing run, or a few, is not a failure rate.


## Throwaway SFTP repository for the production lease host

The production backup module accepts only an `sftp:` restic repository with a pinned known-hosts entry, so a lease
that runs the production profile needs an SFTP repository the leased host can reach. `infra/cloud/rehearsal_sftp.py`
provides one on the build machine for the length of the lease; `infra/cloud/rehearsal_sftp_probe.sh` proves its
confinement. Lease 6 was approved once on 2026-11-26 and stopped at step 0.8a; lease 7 stopped at step 1.2a. The [Lease 8](#lease-8-result-2026-12-18) app host wrote to this endpoint.

**Design.** The client key will sit on a rented machine on the public internet, so the endpoint must confine a
holder of that key by construction, without root. A user-level `sshd` with `ForceCommand internal-sftp` cannot: there
is no chroot, so the account's whole home would be readable. The endpoint is instead `rclone serve sftp` from the
repository's pinned nixpkgs (`github:NixOS/nixpkgs/31ecbaca1bdefa45dffc409f0250bd8039ea0010#rclone`, 1.75.2;
`restic` and `openssh` come from the same pin). It is a userspace SFTP server with exactly one filesystem root: it
has no shell or command execution, accepts only session channels with the `sftp` subsystem, rejects port forwarding,
resolves every path (`..`, absolute) inside the served root, does not follow symlinks, does not create symlinks or
hard links and cannot rename out of the root. It authenticates with the single key in the authorized-keys file (it
advertises a password method but has no user or password configured, so every password is refused; the user name is
ignored, so any name reaches the same root) and offers one ed25519 host key. It is started as a transient
`systemd --user` unit with a hard `RuntimeMaxSec`, `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome=tmpfs`,
`MemoryMax`, `TasksMax`, `LimitNOFILE`, AF_INET/AF_UNIX only, and a mount namespace in which the served root is an
empty read-only directory holding only the repository (`app`, writable) while the run directory shows only the host
key and keys (read-only) and the log. The server's own rooting and the namespace are independent layers, and the
probe runs against both (the second with the namespace off). `start` also verifies the namespace after the server
is up, through `/proc/<pid>/root`: the served root must hold exactly `app` and the run directory view exactly the
host key, the authorized keys and the log directory; if not, or if it cannot be checked, it stops the unit and
fails.

**Size limit.** Nothing without root can set a disk quota, so a companion unit (`<server unit>-watch`) measures the
repository plus the server log every 2 seconds and stops the server when the total exceeds `--limit-mib` (default
2048) or when the number of files and directories exceeds `--max-entries` (default 200000). Every file and directory
counts at least 4096 bytes, so empty files and directories use up the limit too (they cost real storage). The two
units are bound to each other: the watcher has the same runtime limit, ends when the server ends, and the server has
`BindsTo=` the watcher, so neither outlives the other. The server's log is at error level and rotates at 5 MiB
keeping two old files. A tripped limit is recorded in `sftp-limit-tripped.json`; `status` shows the repository and
log sizes, the counted bytes and entries, the limits and whether one tripped, and the receipt records both limits.
The limit is checked between measurements, so a client can overshoot it by about what it can write in 2 seconds; it
is a bound on exposure, not an exact quota. Measured on loopback, a client wrote 64 MiB in 0.7 s against a 16 MiB
limit (about 48 MiB over) before the server stopped; a real reverse forward over the internet is much slower, but
choose `--limit-mib` with that margin. Put the run directory on scratch storage with ample free space that is not
snapshotted (a deleted file's space stays allocated while snapshots hold it); the limit protects the disk, it does
not make snapshotted storage a good place for it.

**Commands** (run from a checkout on the build machine; `RCLONE`, `KEYGEN` are the pinned store paths):

```sh
python3 -B infra/cloud/rehearsal_sftp.py prepare --directory RUN --ssh-keygen KEYGEN --client-public-key CLIENT.pub
python3 -B infra/cloud/rehearsal_sftp.py start   --directory RUN --rclone RCLONE [--seconds 7200] [--limit-mib 2048] [--max-entries 200000] [--port N]
python3 -B infra/cloud/rehearsal_sftp.py forward --directory RUN [--host-port N]
python3 -B infra/cloud/rehearsal_sftp.py status  --directory RUN
python3 -B infra/cloud/rehearsal_sftp.py stop    --directory RUN
bash infra/cloud/rehearsal_sftp_probe.sh RUN CLIENT_PRIVATE_KEY EVIDENCE_DIR OPENSSH_BIN_DIR RESTIC
```

`RUN` is a caller-supplied 0700 directory. `prepare` creates a fresh ed25519 host key, an authorized-keys file with
exactly the one supplied public key, and an empty `app` directory, and refuses any existing file. `start` prints
the receipt as JSON (units, pid, port, host key, `knownHosts` as `[127.0.0.1]:<port> ssh-ed25519 ...`, repository
`sftp:terrace@127.0.0.1:app`, expiry, size limit) and saves it in `RUN`. The default runtime is 2 hours (maximum 4
hours, the lease expiry): the endpoint is needed from the first backup to teardown of a lease planned at about 90
minutes, and the client key is only as safe as the time it is live. `forward` prints the option for the operator's own ssh to the
host, for example `-R 127.0.0.1:<port>:127.0.0.1:<port>`: it binds on the host's loopback only and ends at the
endpoint's loopback port; the helper never opens it. Run the probe against the started endpoint before the real
backup. `stop` stops both units and verifies that they are inactive, no process remains and the listener refuses
connections; if it is forgotten the runtime limit ends the units. The two unit names are derived from the run
directory (`rehearsal_sftp.py units --directory RUN` prints them), and SIGTERM and SIGHUP end the helper like SIGINT,
so an interrupted `start` stops what it launched. Only if it was killed outright (SIGKILL) between starting the units
and writing the receipt: stop those two names with `systemctl --user stop`.

**After `stop`, delete `RUN`** (it holds the private host key, the repository data and the log) **and the client
private key**, by exact path, and verify both are gone (`test ! -e RUN`, `test ! -e CLIENT_PRIVATE_KEY`). Nothing is
written outside `RUN`, no sudo is used, and private key material is never printed. Unit tests:
`python3 -B infra/cloud/test_rehearsal_sftp.py -v` (also in the GitLab/GitHub `check-supervision` job).
`infra/cloud/rehearsal_sftp_nonamespace_check.py` removes the namespace from a prepared run directory and passes only
if `start` refuses.

**Known limits.** The unit takes a loopback port on the build machine while it runs. The helper needs a systemd
user manager and a `/var/empty` directory on the build machine. The user name is ignored, and `chmod`/`chown`
requests are accepted and ignored.

**What ran** (on the Linux build machine, throwaway client key, no provider): restic `init`, `backup`, `snapshots`,
`check` and `restore` through the endpoint with the production invocation shape (`sftp.args` with `IdentitiesOnly`,
`BatchMode`, `StrictHostKeyChecking=yes` and a pinned known-hosts file), restore checksums equal; refused: shell,
exec, `-L`, `-R`, agent/X11, other subsystems, reads outside the repository by absolute path, `..`, the endpoint's own
key files and a symlink planted inside the repository, client-created symlinks, hard links, renames out of the root,
writes outside, an unlisted second key, password authentication and a non-ed25519 host key; the namespace check
passed on a real start and `start` refused with the namespace removed; a write past a small size limit stopped both
units within seconds, and so did 6000 empty files against a small limit and an entry cap; `stop` left no listener, process or unit; a 300 s runtime limit ended the unit by itself.
Evidence is kept on the build machine, not in the repository.

**What was only read or evaluated:** the production profile's sshd settings were read in `platform/production/base.nix`
and evaluated on the build machine for the lease host of the unmerged lease-host change (the V0 system, repository
`sftp:terrace@127.0.0.1:app`, port 22433, no failed assertion out of 1624): sshd sets no `AllowTcpForwarding`,
`PermitListen` or `Match`, and `GatewayPorts` is `no`, so the OpenSSH defaults apply (forwarding on, remote forwards
bound to the host's loopback). That evaluation is not the full production evaluation check. The later [Lease 8](#lease-8-result-2026-12-18) test
verified a working reverse forward and both snapshots on the builder.

## Production lease driver (lease 6)

`infra/cloud/rehearsal_lease_driver.py` sequences the existing lease tools for one single-host production app lease:
run sheet steps 0.3 to 1.7, then the host-steps driver `infra/nixos/lease_host_steps.py` (`pin`, then `run` for steps
2.1 to 6), then teardown (step 7). It adds no provider or host logic of its own: every step is a subprocess of an
existing tool with its documented arguments, and the driver writes only the inputs those tools read (the bootstrap
root key, the foundation and cohort inputs, the proof nonce through `rescue_install.write_proof_nonce`, and the
private `rehearsal_lease.py` copy the timer runs).

**Status.** The driver's tests use a fake tool layer and real child processes, and a mutation check (below). Lease 6
was approved once on 2026-11-26. It was started on 2026-11-30 (UTC) and stopped at step 0.8a, before anything was armed
or created, because the provider had removed the datacenters endpoint (HTTP 410). Its `plan` refused until
`infra/nixos/lease_host_steps.py` was on trunk; that file lands with the host steps driver (above).

**Lease 7 (2026-12-01).** Lease 7 was started on 2026-12-01 (UTC) and stopped at step 1.2a, the foundation preview,
0.3 s after the bounded unit started. Steps 0.8a (the stock check), 0.8b, 1.0 and 1.1a to 1.1c passed against the real
provider for the first time, and `sudo -n systemd-run` started the bounded unit. The preview child
(`rehearsal_apply.py preview foundation`) exited 1 and printed only its fixed rejection line. Cause: `operate()` in
`rehearsal_apply.py` refuses every action, a preview included, unless `--source-sha` is the 64-hex fingerprint of the
staged project, and the driver's two preview steps (1.2a and 1.3c) were built without `--source-sha` (the two creates
carried it). The driver's tests used stand-in children, so no test had parsed a step's argv with the real tool's
parser or run it through the tool's code. Teardown then verified clean: three absence reads, the independent
inventory, the final audit and the disarm passed, `lease-closed.json` records "verified absent, baseline preserved",
and nothing was created at the provider. The lease was consumed. Teardown step 7.1 printed "FAILED" because
`systemctl stop` exits 5 for units that are not loaded, although the close record said every clean-up verified, and
`steps.log` held no line for step 7.5. Both are corrected (below); the tests now parse every command the driver
builds with the real argument parser of the tool it runs and check the combinations the tools' code requires (a
`--source-sha` on every preview and create, `--review-sha` on a create, `--role` on a binding, the exact bounded unit
name). At that point no step beyond 1.2a had run at the provider.

**Step order 1.7 to 2.1 (changed after lease 7).** The wait after the installed boot used to test only that TCP 22
answered. Step 1.7a returns when the provider accepts the reboot, not when the guest is down, so the RAM installer's
sshd could still answer and the host steps' first `ssh true` (no retry) could meet a host that was rebooting. The
order is now 1.7a boot, 1.7c binding, 2.0 pin (it needs only the address), then 1.7b: `rehearsal_lease_driver.py
wait-ssh ADDRESS --run-directory RUN --ssh SSH --seconds 300`, which runs `ssh operator@ADDRESS true` with the host
steps' own option list (`lease_host_steps.pinned_ssh_options`: the operator key, `StrictHostKeyChecking=yes` against
the one pinned installed host key, no other known-hosts file). The RAM installer has another host key, so it cannot
satisfy it. Attempts start at least 7 s apart (OpenSSH's per-source penalties dropped a fifth quick probe in an
earlier development run), the step's bound is 360 s, and ssh's output is discarded. Nothing is trusted before the
pin. [Lease 8](#lease-8-result-2026-12-18) passed this check on Hetzner.

**Fixed choices.** CPX42 in nbg1, `debian-13` then kexec, one IPv4, no IPv6; the single-host cohort
(`"roles": ["app"]`); the provider firewall allows TCP 22 from the build machine's /32 only; the lease expires at
`now + 14400` and its cleanup timer is armed before anything is created; no build inside the lease; a lease that
stops early is finished (no second attempt in the same run). The host steps start their own SFTP endpoint and
forwards; the driver does not.

**A demonstration of the full profile.** `--applications` (with material from `lease_host_steps.py prepare --device`) rents a
CX53, or with `--server-type` a CPX62 or CCX33, for `now + 18000`, allows 4500 s for the install (3900 s of them to copy the system) and 11700 s for the host steps, and expects two systems instead of the
seven variants: the start with each application's previous release, and the update to the current ones. `--location` chooses nbg1, hel1 or fsn1. `platform/production-demo-server` prepares and runs it
([how](production-demo.md#on-a-rented-server)).

**One change to an existing tool.** `infra/cloud/rehearsal_lease.py availability --directory D --credential-file F
--server-type cpx42 --location nbg1` is new. It makes one GET listing (server types by name), writes
nothing (no lock file, no manifest) and exits 0 only if that row's `locations` lists the location with `available`
true. It refuses separately when the type is unknown, when the location is absent from the row ("not offered") and when
it is listed but not available now; a deprecation of the type or of its entry in the location does not refuse, and is
printed as a note (any `deprecation` value other than null counts, including `{}` and `false`). This replaces the
datacenters listing the first version used: the provider removed that endpoint on 2026-10-01 and it answers HTTP 410.
The provider calls `available` only an indicator, not a guarantee. A refused provider request
now names its HTTP status and, when well formed, the provider's error code, nothing else of the response (the error body is read for about 3 seconds plus at most one socket timeout of 8 seconds, so roughly 11 seconds in the worst case, and at most 8 KiB). The driver calls it at 0.8, before anything is armed, and again right before the cohort preview. **Passing
it does not guarantee that the create succeeds**: stock can change in between, and a create that fails after its
dispatch still ends in the documented unresolved-dispatch state, in which cleanup cannot verify absence and disarm
stays refused (see the table below).

**What runs as root.** Only these, through `sudo -n` (sudoers must allow them without a password): `systemd-run` of
the five bounded writer units `terrace-cloud-<run>-{foundation,original}-{preview,apply}` and
`terrace-cloud-<run>-original-app-apply`, which drop to the invoking user (`--uid`), with `RuntimeMaxSec=230`,
`KillMode=control-group` and `NoNewPrivileges`; `systemctl stop` of those five exact unit names in teardown; and
`rehearsal_timer.py`'s own fixed calls, `systemd-run` of the expiry timer `terrace-cloud-<run>.timer` (its service
runs as the invoking user) and `systemctl stop` of that timer and its service. `rehearsal_escrow.py`'s sudo calls are
not used. No sudo argument comes from an input file: the unit names derive from the validated 32-hex run id, the
user from the process's own uid, and the rest are fixed. The driver itself refuses to run as root.

**Environment.** Every child gets exactly `PATH` (from `--child-path`, which must contain `sudo` for the timer tool,
`ssh`, `ssh-keygen`, `nix`, `bash` and `curl` for the tools), `HOME`, `USER`, `LOGNAME`, `LANG=C.UTF-8`, `TZ=UTC` and
`XDG_RUNTIME_DIR=/run/user/<uid>`, nothing inherited. The last one reaches the user's systemd manager (`systemctl
--user` in the plan's idle check, the teardown's unit check and the SFTP helper); `plan` refuses, naming the cause, when
that directory is missing, not owned by the user or open to others, and the value is part of the plan's digest.
Before 2026-11-29 it was missing, and the idle check could never pass on a real machine (`systemctl --user` fails
without it); the idle check now names loaded units, and says separately when `systemctl` could not tell (its exit code
and first line). Not verified: if the user's manager goes away after the plan (a logout without lingering), the variable is left out
and later `systemctl --user` calls fail closed as "could not tell"; and a warning that `systemctl` prints with exit 0 is
taken for a loaded unit named by its first word (closed too, but the name misleads). Python tools run with `-E -s -B` (not `-I`: it implies `-P`, which drops a tool's own directory
from `sys.path` and breaks every sibling import). Every executable is given by absolute path and resolved once at
plan time to its real path, with its sha256 when it is outside the Nix store. A tool outside the store that
cannot be read cannot be hashed: the NixOS setuid wrapper `/run/wrappers/bin/sudo` (mode 4511) is one, and
before 2026-11-27 `plan` refused its own default `--sudo` with `PermissionError`. Such a tool is bound by
its file attributes instead: path, resolved path, device, inode, mode (with the setuid bit), uid, gid, size
and modification time in nanoseconds. `run` re-reads them like a digest, and any difference refuses. This is
accepted only when the file and every directory on its resolved path are owned by root and not writable by
group or others, so that only root could have changed it; anything else unreadable is refused, naming the
path and the reason. The plan says, for each such tool, that it is bound by its file attributes and not its
content. A reboot or a system update of the build machine rebuilds `/run/wrappers`, which changes the
wrapper's device, inode and modification time: the plan is then invalid, `run` refuses (exit 2, nothing
armed) naming each tool whose binding changed and which fields, and the plan must be made and approved
again. What the binding does not cover, for hashed and attribute-bound tools alike: ACLs, the sticky bit,
symlinks on the path as given above the resolved file, and a swap between the check and the execution
(backlog). Every directory in `--child-path` and
`--unit-path` (the bounded units' whole PATH: the pulumi package's bin, the `pulumi-nodejs` package's bin, which holds the
`pulumi-language-nodejs` language host that `pulumi` starts for the TypeScript creator, and the node package's bin; `plan` refuses, naming
each, a directory set in which `pulumi`, `node` or `pulumi-language-nodejs` does not resolve) is resolved too: a store path by its real path (a system profile directory such as
`/run/current-system/sw/bin` resolves into the store, so a profile switch changes it), any other directory by a
digest of its entries (each name's target, size and modification time). Those, the child environment and the host
steps' own step list are part of the approved digest, and `run` refuses if any differs. Use only root-owned
directories in `--child-path`: the timer tool calls `sudo` by name. Every child runs in the run directory.

### Before the plan

On the build machine, as the operator, in a private 0700 directory named by a fresh 32-hex run id (outside any Git
checkout, on scratch storage that is not snapshotted), with `umask 077`:

1. Stage the revision: `git archive <rev> | tar -x -C STAGE`. Compute its digest on both machines from the same
   archive and compare: `python3 -B STAGE/infra/cloud/rehearsal_lease_driver.py manifest STAGE`.
2. Build the kexec archive from `STAGE/infra/nixos/kexec-installer.nix` (see
   [cloud-rescue-install.md](cloud-rescue-install.md#pinned-debian-to-ram-bootstrap)) and record its sha256.
3. `python3 -B STAGE/infra/nixos/lease_host_steps.py prepare RUN ...` (step 0.6), then build `install` and
   `variants` with out-links `RUN/lease` and `RUN/variants` (step 0.7, under the shared lock).
4. Copy the provider token by file to `RUN/provider-token` (mode 0600). Never print it.
5. `python3 -B STAGE/infra/cloud/rehearsal_lease_driver.py stage-project --run-directory RUN --source STAGE --bun BUN`
   (copies the reviewed creator with 0600 files and runs `bun install --frozen-lockfile --ignore-scripts`, which
   fetches the locked packages).

### Plan (contacts nothing)

```sh
python3 -B STAGE/infra/cloud/rehearsal_lease_driver.py plan --run-directory RUN --source STAGE \
  --python /abs/python3 --revision <40-hex> --source-manifest-sha256 <digest> \
  --kexec-archive <store path>/nixos-kexec-installer-x86_64-linux.tar.gz --kexec-archive-sha256 <sha256> \
  --ssh-cidr <build machine IPv4>/32 --unit-path <pulumi bin>:<pulumi-nodejs bin>:<node bin> --child-path <dirs> \
  --expect-baseline servers=N,primary_ips=N,ssh_keys=N \
  --ssh-keygen /abs --nix /abs --nix-store /abs --rclone /abs --restic /abs --sops /abs --terrace-secrets /abs \
  [--sudo /run/wrappers/bin/sudo] [--curl /abs] [--ssh /abs] [--queue-idle-command /abs] [--start YYYY-MM-DDTHH:MM]
```

`--nix-store` must be the `nix-store` link itself (for example `/run/current-system/sw/bin/nix-store`), not the `nix` binary it resolves to: Nix selects the command by the name it is called by. It refuses (exit 2) unless: it is not run as root; the run directory is fresh and private and no other lease beside
it is open (a `<run>.open` pointer or a lease directory without `lease-closed.json`); the token copy is a 0600 file in
the run directory (it is never opened by the driver); the host-steps `prepare` layout is complete and was made for
this revision; the staged tree's manifest equals the approved digest and contains `lease_host_steps.py`; every tool
resolves; the staged creator equals the tree's (0.4); the kexec archive is exactly the output of this revision's
`infra/nixos/kexec-installer.nix` (evaluated offline), its digest matches and its path names no diagnostic build
(G5); `--rclone` matches the throwaway SFTP helper's own store-path pattern, every bare command name the tools run
(`sudo`, `ssh`, `ssh-keygen`, `nix`, `bash`, `curl`) resolves on `--child-path` and the run directory is its own real path (each
refusal names the cause: these would otherwise fail after a server exists); the install and the seven variants are valid store paths, rooted by `RUN/lease` and `RUN/variants`, so nothing
is built inside the lease (G6; a refusal names each missing path and what it is); free space suffices; no `terrace-cloud-*` or `terrace-lease-sftp-*` unit is loaded;
and the planned lease, from start to the timer's own cleanup after expiry (4 h 40 min worst case), does not overlap 03:30
UTC +-15 min or 22:25 to 03:10 UTC (G7). The latest start is therefore 17:45 UTC and the earliest 03:45 UTC; the
window is checked again just before arming, over the lease plus the timer's cleanup. Any unexpected error while
checking also exits 2 with nothing started. The plan prints the expected baseline counts, every prestaged store path,
the kexec archive, each resolved tool, the children's environment, who runs what as root, the exit codes, the cost
(expected about 0.55 USD, cap 5 USD; if the driver and the timer both failed, up to the monthly price until
deleted), the expiry, every check (the heavy-queue check shows `NOT MADE` when no command was supplied) and the
ordered steps, each with its exact command (`{name}` values are filled at run time from the step named in its guard),
guard, expected observation, evidence and stop condition, with the host steps' own list under step 2.1-6. It writes
`RUN/lease-plan.json`; its last line is the digest to approve.

**What a person checks before approving:** the revision and manifest digest are the reviewed ones; the kexec digest
is the one recorded at build time; the SSH source is the build machine's own /32; the expected baseline is the
current provider inventory (the existing server, its addresses and key); the store paths are the ones built for this
run; the window and expiry; the heavy-queue line; the tools and environment; and that every command names only the
run directory, the staged tree and the expected tools.

### Run

```sh
python3 -B STAGE/infra/cloud/rehearsal_lease_driver.py run <the same arguments> --approved-plan-sha <digest>
```

`run` recomputes the plan and refuses if the inputs, tools, steps or teardown differ from the approved file. It then
creates the `<run>.open` pointer beside the run directory and executes the steps in order, recording each command
(paths only), exit code, duration and output (read with a cap while the child runs) in `RUN/driver/`. It stops at
the first non-zero exit or failed guard, with no retry, and goes to teardown (G1). Before each step after 1.1a it
requires the step's bound plus 1500 s before expiry. It refreshes the provider binding every 40 s while pin,
dispatch, verify, inspect, plan and install run (a failed refresh stops the running step), and stops the refresher
before any step that takes the lease lock. SIGINT, SIGTERM and SIGHUP only set a flag and record the signal (the
handler writes nothing); the main flow reports them at the end. The running child is then
stopped (SIGTERM to its process group, a grace period, SIGKILL; the host steps get 240 s for their own clean-up) and
its real exit status is kept, its output is still read while it shuts down (a child that prints a lot on SIGTERM is
not mistaken for a hung one); further signals are ignored. After the child exits, the rest of its process group is
watched for 1 s, then sent SIGTERM and watched for 3 s, then SIGKILL and 5 s; only a group verified empty counts as
gone, and a group the operator may not signal is "unknown", never gone. A descendant that leaves the process group
(for example a backgrounded ssh forward in a new session) is not tracked by the driver; the host-steps driver owns
and verifies its own forwards and reports through its exit status. The PATH-directory digest uses each entry's
target, size and modification time, not its content: a same-size edit that keeps the modification time is not seen,
which is why only root-owned directories belong in `--child-path` and `--unit-path`. A child that exits while a descendant still holds its
output pipe is reported with its own status and the descendants in its group are stopped.

Exit codes: 0 pass; 1 a step failed and every clean-up was verified; 2 inputs refused before anything was armed;
3 escalate: some clean-up is not verified (the provider side, the host steps' local clean-up, the SFTP endpoint, a
child the driver could not verify gone, a unit, or a deletion), recovery commands are printed first, before any
receipt is written; 4 interrupted and every clean-up verified. The code comes from the state, not from whether a
receipt could be written; an unexpected error after the run started also exits 3. The host steps' codes are recorded
with their meaning: 0, 1, 2 and 4 mean their own clean-up was verified; 3, a death by signal (including a SIGKILL
after the grace) or no status make the driver exit 3.

**Teardown** has one entry, which no exception or signal can bypass, and runs whenever the lease was prepared or its
arming dispatched; every sub-step is guarded on its own and receipts are best effort:

1. wait up to 240 s for a running writer unit to finish, then `systemctl stop` the five units by exact name and read
   each with `systemctl show --property=ActiveState --value` (without sudo). The step passes when every unit reads
   `inactive` or `failed` (a unit that is not loaded reads `inactive`), whatever the stop exited with:
   `systemctl stop` exits 5 for a unit that is not loaded. A unit that is still active, a failed read or anything
   unexpected fails the step and the run exits
   3; wait for any child the driver could not verify gone (if one stays, the run exits 3);
2. stop the SFTP endpoint if its receipt shows it still started;
3. `rehearsal_lease.py cleanup` (three absence reads; a firewall that goes on listing the run's deleted server is
   [detached](#a-firewall-that-still-lists-a-deleted-server));
4. an independent read-only inventory (`rehearsal_lease.py prepare` in a fresh `RUN/audit-*` directory under a new
   run id) that must equal the lease's baseline;
5. the final audit: `closed.json`, the newest absence receipt (this run, three reads, baseline preserved, no
   unresolved dispatch), the inventory, the read-only inventory of 0.8 against the lease's baseline, and the writer
   units inactive;
6. only then `rehearsal_timer.py disarm`, and the timer and its service read inactive afterwards;
7. deletion by exact path inside the run directory (below), a check that no unit of ours remains, the closing
   receipt `RUN/lease-closed.json`, and removal of the pointer.

The inventory and the audit run before disarm (a change from the run sheet's order), so the timer stays armed until
absence has been confirmed twice.

**What is deleted when.** Deletion attempts every path and reports each failure (a failure means exit 3).
- Nothing was armed (a failure or interrupt before 1.1a): the token copy and every key, escrow, deploy-key, store and
  CA file this run holds are deleted, and only then is the run called clean.
- The provider side is not verified (escalate): the token copy, `rehearsal_lease.py`, `lease.json`, `lock` and the
  create, dispatch, action and owned receipts are kept, because the armed timer and `resume-teardown` need them; the
  key, escrow, deploy-key, store, CA and Pulumi secret material is deleted, because no recovery step needs it; the
  recovery text lists both.
- The provider side is verified but a local clean-up is not (host steps exit 3, a failed SFTP stop, a child not
  verified gone): the token copy and all key, escrow, deploy-key, store and CA material are deleted; `sftp/`,
  `host-steps/` and the evidence are kept for diagnosis, and the text lists the local checks to make (units, the
  endpoint, forwards).
- Everything verified: all of it is deleted, including `sftp/` and `host-steps/`.

### Interruption and failure analysis

| State when interrupted or failed | What teardown does | Ends | If teardown itself fails |
|---|---|---|---|
| Before 1.1a: checks, bootstrap key, inputs, availability, read-only inventory, window | Nothing armed or created: unit check, deletion of the token copy and all run secrets, closing receipt, pointer removed | exit 1 or 4 | A deletion or unit check that fails: exit 3, nothing at the provider |
| During 1.1a `prepare` | If `lease.json` was written: cleanup finds nothing, inventory, audit, disarm (no timer yet) | verified-clean | Exit 3; nothing was created |
| 1.1b arm to 1.2a preview | Cleanup (nothing owned), inventory, audit, disarm stops the timer | verified-clean | Exit 3, timer armed (as read); it fires at expiry and finds nothing |
| During 1.2b foundation create | Waits for the apply unit (up to 240 s). If it wrote `foundation-created.json`, cleanup deletes the key and firewall | verified-clean | Cut off or failed after dispatch: unresolved dispatch, **exit 3, timer armed** (row below) |
| 1.3a to 1.3c (foundation exists) | Cleanup deletes the key and firewall | verified-clean | Exit 3, timer armed; expiry cleanup deletes them |
| During 1.3d cohort create, including a create refused for stock after the availability check | As 1.2b: wait, then cleanup deletes server, IPv4, firewall, key | verified-clean if `original-created.json` was written | **Unresolved dispatch: exit 3, timer left armed.** The person: let the timer fire at expiry (its cleanup deletes anything run-owned it finds), then run `resume-teardown --delete-after-person-check`: it stops the SFTP endpoint if needed, checks the writer units, runs the independent inventory and requires it to equal the baseline and both timer units to read `not-found`, and only then deletes the run material, writes `lease-closed.json` and removes the pointer. If the inventory shows a run resource, delete only `terrace-r-<run>-…` resources in the console and record it |
| 1.4 to 1.6b (server exists) | Refresher stopped; the child's process group stopped; cleanup deletes server, IPv4, firewall, key | verified-clean | Exit 3, timer armed; expiry cleanup deletes them |
| 1.7a boot, 1.7c, 2.0 pin, 1.7b SSH wait | Wait for the boot unit, then cleanup | verified-clean | As above |
| 2.1 to 6 host steps | SIGTERM to the host steps and up to 240 s for their clean-up; their real exit status is kept through further signals; the driver stops the SFTP endpoint itself if its receipt is still open; then cleanup | exit 4 or 1 when the host steps report 0, 1, 2 or 4 | Host steps report 3, die by signal or are SIGKILLed after the grace: exit 3 after the provider side is verified and disarmed; token and secrets deleted, `sftp/` and `host-steps/` kept |
| Any signal while stopping a child or during teardown | Recorded and ignored | as above | — |
| A receipt, transcript or closing write fails (disk full) | Ignored for behaviour; teardown continues to cleanup; recovery text printed before the closing writes (a fixed minimal text if the full one cannot be built) | from the state | — |
| A teardown child cannot be started, raises, or is not verified gone | Read as a failure, never as success: no disarm after a failed cleanup, inventory or disarm child | exit 3 | `resume-teardown` |
| An unexpected error in the driver after the start | The single teardown entry still runs; `main` maps an error that escapes to exit 3 with the recovery text | exit 3 unless verified | — |
| Driver killed hard (SIGKILL, lost machine) after 1.1b | Nothing runs; the transient timer fires at expiry and runs cleanup. A reboot of the build machine loses the transient timer | timer-clean, unverified by the driver | The `<run>.open` pointer stays, so no new plan passes; a person runs `resume-teardown` |
| Teardown: a writer unit not read inactive, cleanup fails, inventory differs, final audit fails | No disarm; token and recovery files kept; secrets deleted; recovery commands printed | **exit 3**; the timer is read and stated as found: ARMED, NOT armed (for example a baseline mismatch at 1.1a, before arming) or UNKNOWN | `resume-teardown` |
| Teardown: disarm fails, or the timer is not read inactive after it | Token and recovery files kept | exit 3, the timer stated as read | Check the timer by hand, then `resume-teardown` |

### A firewall that still lists a deleted server

The provider can go on listing a server on the run's firewall long after the server is gone, and refuses to delete the
firewall meanwhile (almost three hours on 2026-12-29). Every clean-up (the driver's, the expiry timer's and
`resume-teardown`'s) first waits 180 s. It then takes the listed servers off the firewall (`remove_from_resources`)
and deletes it, only when all of this holds: the firewall carries the run's lease label; every entry is a server that
this run recorded as its own; none is in the server list or answers by its ID. It asks once per clean-up and writes the
provider's HTTP status and answer (never the token) to `RUN/final-detach-*.json`. In every other case it deletes
nothing further and names the reason in its output: detach by hand only after establishing whose the listed servers were.

The expiry timer's own worst case is 1331 s (three starts of 420 s, each with 10 s to stop, 20 s apart); the driver
allows 1500 s for it after expiry.

**Tried on Hetzner on 2026-12-30** (trunk `43461fe`), on two CPX12 that were deleted before anything was installed. A wrapper outside the
repository allowed that server type and, for the second, a 55-minute lease; the rest was the shipped code.

| Path | Result |
| --- | --- |
| Run stopped by SIGTERM, normal teardown | Finished in two minutes with exit 4, every clean-up verified |
| Driver and clean-up killed (SIGKILL) before the server was deleted, left to the expiry timer | The timer started within the second and deleted everything at Hetzner in 111 s, at its first start |
| `resume-teardown` after that | Exit 0; `receipt.json` went from "not closed" to closed, equal and absent, keeping the earlier result |

Not shown: **the wait and the detach.** Hetzner listed the deleted server for less than 20 seconds, and no longer when the clean-up came to the
firewall. So neither they nor the timer's second and third start have run against Hetzner. `resume-teardown` had nothing left to delete there, only local files.
Both runs stopped before the host steps, so stopping those, and the teardown after a completed run, were not part of this.

### Recovery for a lost runner

```sh
python3 -B STAGE/infra/cloud/rehearsal_lease_driver.py resume-teardown --run-directory RUN --source STAGE
```

An unexpected error in `resume-teardown` once a lease exists exits 3, never 2.
This is the documented recovery sequence (controller cleanup, the final audit, then disarm) with the independent
inventory and the final audit before disarm, the deletion policy above and the closing receipt. After a verified
resume it also restates a demonstration's `receipt.json`, keeping the earlier result in it. It exits 0 when
everything verified, 3 otherwise (the commands are printed). After an unresolved dispatch, see the table row above.

### Offline proof

```sh
python3 -B infra/cloud/test_rehearsal_lease_driver.py -v   # also in the check-supervision CI job
python3 -B infra/cloud/test_rehearsal_lease.py -v          # includes the availability action
python3 -B infra/cloud/lease_driver_mutants.py             # each mutant must fail the tests
```

The `ToolContracts` and `RealValidators` tests close the gap that stopped lease 7: they strip the `sudo`/`systemd-run`
and interpreter prefix from every command the driver builds (the step list and every call of a full fake run), parse
the rest with the real argument parser of the tool it runs (each tool exposes `build_parser()`, or `parser()`), and
check what the tools' code requires beyond argparse: `--source-sha` (64 hex) on every `rehearsal_apply.py` preview and
create, `--review-sha` on a create, `--role` on a binding, the exact bounded-unit name `require_run_unit` expects,
`--server-type` and `--location` for `availability`, `--run` and an `--expires` between 5 minutes and 6 hours for
`prepare`, 64-hex digests for the kexec dispatch and the install approval, IPv4 addresses for the host steps and the
SSH wait. The inputs the driver writes also pass the real preview's first checks (`bootstrap_material`, `cohort_roles`,
`phase_targets`, the staged source digest) and the real proof-nonce reader.

The tests replace every tool with a fake layer that records each call with its arguments and environment, writes the
receipts the real tool would write, and can fail, hang or deliver real signals at any step; some steps are handed to
the real runner with real child processes (a sleeper past its bound in a step and in cleanup, host steps that trap
SIGTERM and report 3 through two signals, host steps that ignore SIGTERM and are killed, a grandchild holding the
pipe, output past the cap, a process group that cannot be signalled). They pin the happy-path call sequence as a
literal list; fail every step and every guard in turn; interrupt each phase; fail every teardown sub-step, every
unit read and every closing write; check the deletion cases, the G7 window at its edges and across midnight, the
re-check at arming with the timer's tail, G5 and G6 refusals, the open-lease refusals, root refusal, that the plan
digest binds steps, teardown, tools and host steps, that no step is retried, that planted token and key values appear
in no argument, environment, log or receipt, and that files outside the run directory (and behind links inside it)
survive deletion; and check the bounded units against what `rehearsal_apply.require_run_unit` requires. Provider behavior and timings require separate [live evidence](#lease-8-result-2026-12-18).

**A possible false escalation that cannot be tested offline.** The driver calls a child "gone" only when its whole
process group is verified gone, by signalling the group. A bounded writer step runs `sudo`, which may keep running
as root; if the operator account is not allowed to signal that process group, the driver cannot verify it and
reports "the child or its process group could not be verified gone" (or "a child the driver started (for example a
sudo client) is not verified gone"), so a run whose every other check passed exits 3. This is the safe side and is
accepted. What the operator does: read the closing summary (`problems` names the step); check
`ps -o pid,pgid,user,args -g <pgid>` shows nothing and `systemctl show terrace-cloud-<run>-*` reads inactive; if the
provider side is reported verified and the timer disarmed, nothing remains at the provider, and only the local check
is left; then remove the `<run>.open` pointer by hand.
