# Local production snapshot reader

`rehearsal_pair_reader.py` verifies one selected snapshot from a provider-exported
local Restic repository. The provider export, escrow password file, and expected
manifest must be staged in a new owner-only directory (`0700`); files must be
owner-only regular files (`0600`) with no links. The expected manifest must come
from an authenticated source independent of the repository.

Schema 1 binds the exact Restic identity and the restored payload:

```json
{
  "schema": 1,
  "host": "app",
  "tag": "terrace",
  "snapshotId": "<64 lowercase hex characters>",
  "configSha256": "<64 lowercase hex characters>",
  "escrowSha256": "<64 lowercase hex characters>",
  "files": {
    "/var/lib/terrace-backup/dumps/created-at": "<64 lowercase hex characters>"
  }
}
```

The file map contains every expected regular file at its absolute archive path.
The reader compares the exact Restic host, tag and full snapshot ID, checks the
repository config and escrow digests, runs a cacheless full-data check, restores
with Restic verification into a new directory, then compares the complete file
set and hashes. It rejects links, special files, extra files, noncanonical paths,
wrong keys and pre-existing outputs. Restic receives only fixed local-repository
commands. One monotonic deadline bounds the entire operation; interruption kills
its process group and removes temporary output. The returned directory contains
restored archive paths beneath the supplied output root.

```sh
direnv exec . python3 -B infra/cloud/rehearsal_pair_reader.py \
  --repository "$export/repository" --password-file "$export/escrow" \
  --expected "$private/expected.json" --output "$private/restored"
```

Run the actual-Restic synthetic integration with:

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_reader.py -v
```

This proves local repository reading and file-level recovery only. It does not
restore databases, validate application consistency or establish a third-party
provider's availability. Do not pass real credentials or an untrusted bundle.

## Production pair workflow

`rehearsal_pair_readback.PairReadback.readback` supplies the workflow's
`check-before-retire` and `check-before-restore` operations. Configure it with
the approved reader, storage and producer scopes from the pair plan, a separate
private scratch directory, and a trusted `receive(call, snapshots)` function.
The producer scope is the plan's builder scope. The receive function must
honor the current call's deadline and cancellation. It supplies two
`RoleExport` records in app, relay order.

Each record identifies the current run and checkpoint, the exact approved
snapshot, the reader and producer scopes, a fresh export ID and observation
time, and private paths to the repository, escrow and schema-1 manifest.
Receive the manifest SHA-256 and export metadata from the authenticated
source. Computing an expected digest from inside the repository would let
the repository supply its own evidence. Stage private, distinct copies of
the repository, escrow and manifest for each role and each checkpoint.
The observed time must fall within the current call and follow the snapshot.

The adapter checks the detached manifest digest and approved role, snapshot,
config and escrow bindings before invoking the real Restic reader. It tracks
each checkpoint with exclusive private receipts. The second checkpoint must
cover the same snapshots and canonical source file maps using new export IDs,
paths and file identities. Keep the first exports until both checks finish to
prevent filesystem reuse of the old inode numbers.
Both role restores use the caller's single deadline, and the adapter removes
the restored files before returning the typed paired readback. A failed
started checkpoint goes to workflow cleanup.

Run the two-role local workflow fixture with:

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_readback.py -v
```

The caller owns authentication and acquisition of the artifacts. The
fixture exercises local encrypted repositories and file reconciliation.
Remote reader execution, transport, and provider availability require
separate evidence.
