# Official-to-Nix migration, recovery and rollback rehearsal

This rehearsal moves synthetic data from the published application artifacts
to the Nix-built candidates, recovers the migrated state from an off-site
copy on an empty guest, and returns to the published artifacts. It changes no
pin, host profile or real data.

| Service | Official artifact | Nix-built candidate |
| --- | --- | --- |
| Documenso | Published 2.21.1 image | [2.21.1 source image](documenso-source.md) |
| Windmill | Published 1.861.0 CE image | [1.917.0 source image with the Terrace Keycloak handler](windmill-host.md#first-install-bindings-and-sign-in-audit-for-the-source-build) |
| Vaultwarden | Upstream web vault archive | [Source-built web vault](vaultwarden-source-webvault.md), same server and version |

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
export PATH="/run/wrappers/bin:$PATH"
roots=$HOME/terrace-work/nix-migration-roots
mkdir -p "$roots"
direnv exec . nix build --impure -j 2 --cores 10 -f platform/vaultwarden/web-source.nix -o "$roots/webvault"
direnv exec . nix build --impure -j 2 --cores 10 -f platform/windmill/source image -o "$roots/windmill"
direnv exec . nix build --impure -j 2 --cores 10 -f platform/documenso/source image -o "$roots/documenso"
direnv exec . nix build --impure -j 2 --cores 10 -f platform/nix-migration-check.nix driver -o "$roots/driver" \
  --argstr runId 00000000000000000000000000000000 --argstr tfcSource $HOME/terrace-work/website-bundle-d3a7ba3

install -d -m 0700 $HOME/work/terrace-rehearsal/nix-migration
direnv exec . env BUILD_LOCK=$HOME/.falcon-heavy.lock ./platform/nix-migration-rehearsal \
  --output $HOME/work/terrace-rehearsal/nix-migration \
  --tfcSource $HOME/terrace-work/website-bundle-d3a7ba3
```

Take the shared lock for these builds. The rehearsal takes it itself,
so do not wrap that command in the same lock. It refuses to start with less
than 100 GB free. When the run ends, pass or fail, it purges the guest disks
once every guest is off. If a guest survives, or the controller is killed, use
the [failed-run purge](full-rehearsal.md). The final message does not say that
disks remain, so check `state/` in the run directory after any failure. It keeps `receipt.json`, the logs and `evidence/`. The evidence directory is
private. A failed run adds bounded guest logs and masked screenshots under
`evidence/failure`.

The run needs passwordless sudo for one transient system unit and about 40
minutes after the builds. The guests use up to 17 GB of memory.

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
   activate the published artifacts and repeat the checks. Each round also
   requires that no sign-in code reached the gateway journal. Remove one approval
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
sessions and tokens. One that was ended or revoked after the snapshot works
again until it expires. After a real rollback, revoke them again and have each
person sign in.

## Cloud leg

Not run. It needs a new owner approval for a disposable Hetzner lease. The
smallest useful leg moves only the backup target off the builder: one storage
host in Helsinki, with the application guests still on the builder. Approval
must cover one CPX22 server, one IPv4 address, one firewall and one SSH key in
the dedicated project, for one lease window with teardown.

1. Acquire the host with the [storage lease](production-pair-storage-lease.md)
   and create its accounts with the [SFTP host adapter](production-pair-sftp-host.md).
   The adapter is a library without a command, so this step needs a short
   reviewed caller that supplies the app and relay public keys.
   Its firewall admits only the builder's reviewed address.
   The lease was written for a pair and its plan names a pair window. Using it
   for storage alone has not been exercised, so review that plan first.
2. Write a mode 0600 target file. `hostKey` is the key pinned by the lease and
   `identityFile` is the mode 0600 producer key of the app account.

   ```json
   {"host": "IPV4", "port": 22, "user": "tr-app-w-RUN8", "repository": "repository/app",
    "hostKey": "ssh-ed25519 KEY", "identityFile": "/absolute/private/producer-app"}
   ```

3. Run the same rehearsal against it.

   ```sh
   direnv exec . env BUILD_LOCK=$HOME/.falcon-heavy.lock ./platform/nix-migration-rehearsal \
     --output $HOME/work/terrace-rehearsal/nix-migration \
     --tfcSource $HOME/terrace-work/website-bundle-d3a7ba3 \
     --offsiteStore /absolute/private/offsite-store.json
   ```

4. Purge the synthetic repository, close the lease and verify the provider
   inventory equals its baseline.

This proves off-site recovery only. Running the applications on cloud hosts
is a separate lease and needs its own plan.

## Result

2026-12-22, synthetic data, commit `05b5eab` before squash: 46 steps passed on the
builder with the recovery store on a second guest, and every guest disk was
purged. For `--offsiteStore`, unit tests cover only the target file checks. The
connection and the guest wiring for an external store have never run.

## Limits

The gateway log check counts lines with a sign-in code and has no positive
control in the run. The referrer policy check is the stronger guard. The private
backend check shows that the client cannot connect, not which layer refuses:
for ports 18001, 18002 and 18222 it may be the guest firewall alone.

The guests share one builder and one virtual network. This does not show a
provider install, a different site, public DNS or certificates, real data, or
production load. Passing it does not lift the vulnerability gates on the
[Documenso](documenso-source.md#security-review-before-promotion) and
[Windmill](windmill-source-audit.md) candidates.
