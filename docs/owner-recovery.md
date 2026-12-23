# Owner access and recovery

How the owner gets into Terrace on an ordinary day, what to do when that fails,
and how to get the data back without any maintainer, builder or Terrace server.
Proven with synthetic identities only; no production host or real account exists.

## What the owner must hold

Keep two copies of each, in places that do not depend on each other or on a
Terrace server. A password manager that signs in through Terrace does not count.

| Item | Made by | Opens |
| --- | --- | --- |
| Escrow age key | `terrace-secrets escrow create FILE` (keep offline) | every host's secrets in the private store |
| Private secrets store (ciphertext) | `TERRACE_SECRETS_STORE`, kept in a private remote plus an offline copy | nothing without a host or escrow key |
| Operator SSH key, one per person | `ssh-keygen -t ed25519`; the public half goes in `operatorKeys` | `ssh operator@HOST`, then `sudo` |
| Deploy signing key and the offline spare | [secrets](secrets.md#deploy-signing-key) | activating a new build on a host |
| Recovery sheet (no secrets) | written by hand, below | where everything is |
| Storage Box, B2, Hetzner, registrar and GitHub accounts | the providers, with their own MFA and recovery codes | the repositories, servers, DNS and code |

Recovery sheet: each repository URL (`sftp:USER@HOST:PATH`), the Storage Box
port and pinned `known_hosts` line, the host names in the store, the Womb commit
last deployed, and where each item above is kept.

A storage account login is needed too: if every operator and host key is gone,
you can still add a new SSH public key to the Storage Box from the provider
console. Do not rely on the backup SFTP key alone surviving.

## Day to day

| Task | Path |
| --- | --- |
| Shell on a host | `ssh operator@HOST` with your own key; `sudo` for root |
| Health and backups | `sudo terrace-production health`; `sudo terrace-backup age` |
| Accounts, roles, access review | `sudo terrace-identity-admin` ([identity administration](identity-admin.md)) |
| Add or remove an operator | change `operatorKeys` in the private host module and deploy |

## Break-glass

| Lost | Do | Proven |
| --- | --- | --- |
| Every identity administrator or SSO | `sudo terrace-identity-admin break-glass begin` ([section 7](identity-admin.md#7-break-glass-no-administrator-no-sso-no-proxy-g-40)) | VM |
| One operator SSH key | another operator removes it from `operatorKeys` and deploys | written |
| Every operator SSH key | build a replacement host with a new key and restore ([restore promotion](restore-promotion.md)); needs the escrow key | written |
| Working deploy key | sign with the offline spare, then replace both | VM |
| A host | replacement host, `host create --replace`, `rekey`, `push`, restore | VM |
| Escrow key, hosts still running | `escrow adopt` per host ([secrets](secrets.md#escrow-key-lost-or-leaked)) | written and unit tested |
| Escrow key and every host | the backups cannot be decrypted. Nothing recovers this. | by design |

## Get the data back without us

Needs: the private store, the escrow key, the recovery sheet, and any Linux
machine with Nix. No Terrace server.

1. Get the code and tools:
   `git clone https://github.com/terracefclub/womb && cd womb && direnv allow`
   Keep an offline clone as well. The dev shell has no PostgreSQL, so take every tool from the pinned packages:

   ```sh
   nix shell --inputs-from ./platform nixpkgs#postgresql_18 nixpkgs#restic nixpkgs#sops nixpkgs#age \
     nixpkgs#ssh-to-age nixpkgs#openssl nixpkgs#openssh nixpkgs#python3
   ```

   The production databases are PostgreSQL 18; an older `pg_restore` cannot read the dumps.
2. Write one host's backup credentials to a memory-backed directory:

   ```sh
   chmod 700 /path/to/private-store   # a fresh clone is 0755, which the tool refuses
   export TERRACE_SECRETS_STORE=/path/to/private-store
   export SOPS_AGE_KEY_FILE=/path/to/escrow.age   # mode 0600
   platform/production/terrace-secrets recovery-export app /dev/shm/terrace-recovery
   ```

   On macOS use a RAM disk with `TERRACE_SECRETS_SCRATCH_IS_RAMDISK=1`, or pass
   `--on-disk` and delete the directory yourself afterwards. Nothing is printed
   except file names.
3. Put the `known_hosts` line from the recovery sheet in a file. List and restore:

   ```sh
   R=/dev/shm/terrace-recovery
   ssh_args="-i $R/primary-sftp-key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$PWD/known_hosts"
   restic -r "sftp:USER@HOST:PATH" --password-file $R/primary-password -o sftp.args="$ssh_args" snapshots
   restic -r "sftp:USER@HOST:PATH" --password-file $R/primary-password -o sftp.args="$ssh_args" \
     restore latest --tag terrace --target /path/to/restored   # or a snapshot ID from the list
   ```

   Add `-p PORT` to `ssh_args` if the sheet names one. For the B2 copy, export
   the lines of `$R/secondary-environment` and use `secondary-password`.
4. What you get under `restored/var/lib/terrace-backup/dumps/`: one `postgresql/NAME.dump` per database,
   `postgresql/globals.sql` (roles), SQLite copies, row counts, and `manifests/*.sha256` for the media and
   configuration files restored beside them. Load the databases into a new, private, socket-only cluster, then check the
   files:

   ```sh
   D=/path/to/restored/var/lib/terrace-backup/dumps; W=$(mktemp -d)
   initdb -D $W/pg -U postgres --auth=trust --no-locale -E UTF8
   pg_ctl -D $W/pg -o "-k $W -c listen_addresses=" -l $W/pg.log start
   psql -h $W -U postgres -d postgres -f $D/postgresql/globals.sql   # "role postgres already exists" is expected
   for f in $D/postgresql/*.dump; do pg_restore --create --exit-on-error -h $W -U postgres -d postgres "$f"; done
   (cd $D && for m in manifests/*.sha256; do
      [ -s "$m" ] || continue   # a file set with no files
      (cd /path/to/restored"$(cat "${m%.sha256}.root")" && sha256sum --quiet -c "$D/$m") || echo "MISMATCH $m"
   done)
   ```

   Stop it with `pg_ctl -D $W/pg stop`. On a NixOS host `terrace-backup-restore` does these steps and the row-count
   comparison itself ([backups](backups.md#restore-procedure)).
5. Delete `$R`. If someone else has seen these files, rotate the repository
   password and SFTP key.

## Drill

The whole procedure above runs in the backup VM test (`platform/check backup`) with a synthetic owner on a separate
machine that has no Terrace module. The owner creates an escrow key and store, the store's credentials are enrolled in
the repository, the source host is shut down, and databases, media and Headscale state are restored over SFTP from the
store and escrow key alone and compared with the source. Another age key gets nothing. The secrets tool's own tests
cover the same export without a VM:

```sh
direnv exec . python3 -B platform/production/test_terrace_secrets.py -v
```

Not covered: the real Storage Box and B2, a real escrow retrieval, and a macOS machine. Run a real drill with the owner
once the accounts exist, and yearly after that.

The recovery needs a copy of this repository and the pinned packages. A public
clone of GitHub plus the Nix caches is assumed; neither is under Terrace control.
