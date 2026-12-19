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
