# Official-to-Nix migration, recovery and rollback rehearsal

This rehearsal moves synthetic data from the published application artifacts
to the Nix-built candidates, recovers the migrated state from an off-site
copy on an empty guest, and returns to the published artifacts. It changes no
pin, host profile or real data. [`terrace-promote`](nix-promotion.md) does the
move on a running host and only accepts artifacts that a finished rehearsal used.

Runs between Womb PR 191 and the promotion change had the source-built web vault
on both sides, so their Vaultwarden switch compared a build with itself.

| Service | Official artifact | Nix-built candidate |
| --- | --- | --- |
| Documenso | Published 2.21.1 image | [2.21.1 source image](documenso-source.md) |
| Windmill | Published 1.861.0 CE image | [1.917.0 source image with the Terrace Keycloak handler](windmill-host.md#first-install-bindings-and-sign-in-audit-for-the-source-build) |
| Vaultwarden | Upstream web vault archive | [Source-built web vault](vaultwarden-source-webvault.md), same server and version |

No Terrace server runs the official artifacts: they stand in for services hosted
elsewhere today. The [production profile](production-profile.md#applications) installs the
Nix builds from the start.

The Vaultwarden server, Keycloak, PostgreSQL and nginx already come from the
platform package set and stay the same. They run on the same guest, and their
data moves with every backup.

The candidate system sets `terrace.documenso.runtime = "source"`,
`terrace.windmill.sourceBuild.enable = true` and the source-built
`services.vaultwarden.webVaultPackage`. Nothing else differs.

## Run

Use the x86-64 Linux builder, the shared build lock and the
[launcher preflight](full-rehearsal.md#run-from-a-clean-checkout). Build the
three candidates and one driver first. A cold build exceeds the 20 minute limit
on the driver build inside the run.

```sh
export PATH="/run/wrappers/bin:$PATH" BUILD_LOCK=$HOME/.falcon-heavy.lock
direnv exec . ./platform/nix-migration-prewarm $HOME/terrace-work/nix-migration-roots $HOME/terrace-work/website-bundle-d3a7ba3

install -d -m 0700 $HOME/work/terrace-rehearsal/nix-migration
direnv exec . ./platform/nix-migration-rehearsal \
  --output $HOME/work/terrace-rehearsal/nix-migration \
  --tfcSource $HOME/terrace-work/website-bundle-d3a7ba3
```

Both commands take the shared lock themselves, so do not wrap them in it.
The rehearsal asks `heavy-room` for its guests' 17 GB once it holds the lock, and gives the lock back between looks for
at most an hour.
The rehearsal refuses to start with less
than 100 GB free. When the run ends, pass or fail, it purges the guest disks
once every guest is off. If a guest survives, or the controller is killed, use
the [failed-run purge](full-rehearsal.md). The final message does not say that
disks remain, so check `state/` in the run directory after any failure. It keeps `receipt.json`, the logs and `evidence/`. The evidence directory is
private. A failed run adds bounded guest logs and masked screenshots under
`evidence/failure`.

The run needs passwordless sudo for one transient system unit and about 40
minutes after the builds. The guests use up to 17 GB of memory.

### With a separate off-site host

`nix-migration-local-offsite` runs the same rehearsal against a stock Debian
guest that is not part of the test network. It boots the image that the leased
storage host uses, proves its SSH host key, and creates the restricted accounts
with the [SFTP host adapter](production-pair-sftp-host.md). The application
guests reach it through the builder's loopback. Afterwards the read-only account
lists the snapshots, and the accounts, keys and repository are purged.

Download the [pinned Debian image](cloud-rescue-install.md#the-offline-stock-to-ram-proof)
first. The command checks its digest.

```sh
install -d -m 0700 "$private_output"
direnv exec . ./platform/nix-migration-local-offsite "$debian_image" "$private_output" 24022 \
  --output $HOME/work/terrace-rehearsal/nix-migration \
  --tfcSource $HOME/terrace-work/website-bundle-d3a7ba3
```

## What it does

Three guests run: the application host, an SFTP-only backup target, and a
client that stands for a member's device and the operator's separate escrow.
The backup target has neither the repository password nor a login shell for
the backup account.

1. Bootstrap the published artifacts. Real browser sign-ins create a signed
   document, encrypted account data, a private Windmill secret, completed
   worker jobs, and encrypted vault items with attachments.
2. Load the candidate Windmill image while the old release still serves. Then
   stop every writer, take an encrypted snapshot over SFTP and read back the
   whole repository. The snapshot gets the `rollback-hold` tag.
3. Activate the candidate system, migrate each service and compare identities
   and data before first use. Then sign in again and use the original data.
4. Take a second snapshot. Destroy the original guest and its disk, boot an
   empty one, restore from SFTP and repeat the checks.
5. Take a safety snapshot. Restore the held snapshot, return Windmill to it,
   end every restored Windmill session, activate the published artifacts and
   repeat the checks. Each round also requires that no sign-in code reached the
   gateway journal. Before the first sign-in on each
   application guest, the real gateway logs one planted code, and every check
   must find it. Remove one approval
   and require that its old session and a new sign-in both fail.
6. Back up again and require that the held snapshot survived retention.

## Rollback differs by service

- **Documenso** opens the current database. Both builds carry the same schema
  migrations, so data written under the candidate stays. The rehearsal checks
  this with the account security log. It holds only while the versions match.
- **Vaultwarden** serves the current data with the other web vault.
- **Windmill** needs the pre-migration snapshot. Its schema only moves forward.
  Jobs, scripts and variables written after the migration are lost from the
  live database, and so is the candidate's sign-in audit. The safety
  snapshot holds both. The rehearsal verifies that snapshot but restores only the
  earlier candidate one. Run the official migration unit once after the restore. It
  checks the old schema and records the running release.

Hold the pre-migration snapshot before the first candidate backup. Ordinary
retention keeps the last three snapshots and one per day, so a few runs on the
migration day can remove it. Retention groups by tags, and an extra tag keeps
the snapshot in its own group:

```sh
terrace-backup restic TARGET tag --add rollback-hold SNAPSHOT_ID
```

Tagging gives the snapshot a new ID. Record the new one. Remove the tag when
the rollback window closes.

The candidate adds one private file, `subjects.json` in the Windmill inputs
directory. It binds each approved person to their Keycloak subject and returns
with the ordinary backup. The rehearsal provisions it with
[`terrace-windmill-bindings`](windmill-host.md#provision-the-bindings) and
requires an unchanged proposal on the replacement. Approving first bindings
ends existing Windmill sessions, so each person signs in again after the
migration.

Restoring the pre-migration Windmill database on rollback also restores its
sessions and tokens, including ones that were ended or revoked later. With
Windmill still stopped, end them all before the first start:

```sh
terrace-windmill-end-sessions
```

It refuses to run while the server or worker runs. Everyone signs in again,
and API tokens must be issued again. The rehearsal requires the restored
snapshot to hold a session, runs this command, and then requires that session to
be denied. Do the same after any restore of an older Windmill database.

## Cloud leg

Passed on 2026-12-26 at `e6e5443` (see [Result](#result)). Every new run needs
its own owner approval for one disposable Hetzner lease: one CPX22 server, one
IPv4 address, one firewall and one SSH key in Helsinki, for at most six hours,
with teardown. Only the backup target leaves the builder. The application guests
stay there.

Run this from a Mac checkout of the reviewed commit:

```sh
direnv exec . python3 -B infra/cloud/rehearsal_storage_launch.py \
  --builder tristan@BUILDER --identity ~/.ssh/BUILDER_KEY --known-hosts ~/.ssh/known_hosts \
  --root /home/tristan/work/terrace-rehearsal --tfc-source /home/tristan/terrace-work/website-bundle-d3a7ba3 \
  --lock /home/tristan/.falcon-heavy.lock --revision "$(git rev-parse HEAD)" --workspace "$new_private_directory" \
  --owner-approved-lease --builder-cidr BUILDER_PUBLIC_IPV4/32 --credential-file "$provider_token_file"
```

Leave out the last line to prepare the builder only. That reads no credential
and contacts no provider. With it, the command:

1. sends the reviewed commit to the builder, creates run-scoped keys and builds
   the candidates before any lease exists
2. reads the provider inventory as the baseline, then checks and signs each
   create-only preview on the Mac with a key made for this run
3. acquires the host through the [storage lease](production-pair-storage-lease.md),
   whose expiry timer deletes it if the run is lost
4. creates the restricted accounts, runs the rehearsal and lists the snapshots
   through the read-only account
5. purges the repository, deletes the host and requires the provider inventory to
   equal the baseline.

The lease contract names an application pair. Here that window only bounds the
rehearsal. A lease must end before 22:25 UTC, so start between 03:45 and 16:00
UTC. Keep the Mac awake and online for the whole run, for example with
`caffeinate -i`. The builder ends the run and deletes the host after 60 seconds
without contact, which wastes the lease.

After a failure, read `result.json` in the workspace before retrying. The
command removes the provider token from the builder once the lease is closed.
Otherwise it prints the path of the token that remains, because the expiry
timer may still need it.

This proves off-site recovery only. Running the applications on cloud hosts
is a separate lease and needs its own plan.

## Result

Synthetic data only. Builder-run commits are from before the squash.

| Run | Recovery store | Commit | Outcome |
| --- | --- | --- | --- |
| Cloud leg, 2026-12-26 | Disposable Hetzner host in Helsinki | `e6e5443` | 46 of 46 steps passed, 09:02 to 09:59 UTC, 2 snapshots read back |
| `458559f2`, 2026-12-31 | Second test guest | `bd8b733` | 46 steps passed in 1,618 s |
| `89dded30`, 2026-12-31 | Second test guest | trunk `6510d61` | 46 steps passed in 1,619 s |
| `caed5416`, 2026-12-30 | Separate stock Debian host on the builder | trunk `43461fe` | 46 steps passed in 1,591 s, 2 snapshots read back |
| `7bb95f4e`, 2026-12-29 | Second test guest | `d26775e` (trunk `3ef77c4` and a `heavy-room` change) | 46 steps passed in 1,538 s |
| `eb6034b5`, 2026-12-23 | Second test guest | `ddf9f1f`, on the 2026-12-16 nixpkgs revision | 46 steps passed in 2,235 s |
| `965995af`, 2026-12-22 | Separate stock Debian host on the builder | `8b022f2`, on the previous nixpkgs revision and without the planted code on the replacement guest | 46 steps passed in 2,346 s, 2 snapshots read back |

Every builder run purged its guest disks. `965995af` and `caed5416`
also purged their accounts, keys and repository.

From the nixpkgs update merged on 2026-12-22 (#192) until `bd8b733`, the steps that switch a guest off watched the wrapper that starts
QEMU, not QEMU. The driver's separate search for guests of the run did cover QEMU in those runs. A first attempt at `bd8b733` ended before its
guests started: `cache.nixos.org` did not answer.

In the cloud leg the backups went to Hetzner while the application guests stayed
on the falcon builder. Documenso, Windmill and Vaultwarden each moved from the
official build to the Nix build, were recovered on an empty guest from the
Hetzner copy and were rolled back with the original data intact. The repository
was purged, the host deleted, and the provider inventory then equalled the one
taken before the run
([record](https://github.com/terracefclub/womb/issues/92#issuecomment-8090286287)).
Applications running on cloud hosts remain unproven.

## Limits

The guests share one builder and one virtual network. Apart from the cloud leg's
off-site store, this does not show a provider install, a different site, public DNS or certificates, real data, or
production load. Passing it does not lift the vulnerability gates on the
[Documenso](documenso-source.md#security-review-before-promotion) and
[Windmill](windmill-source-audit.md) candidates.
