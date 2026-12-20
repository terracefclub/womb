# Linux production pair operator

`infra/cloud/rehearsal_pair_operator.py` composes the signed storage lease,
restricted SFTP accounts, encrypted repositories, paired writer, sealed host
inputs and synthetic application and peer checks. The operator runs on the
builder. The independent approvals and full reader operations run through
the controller's separate authenticated channel.

Construct `PairOperator(storage, placement=..., roles=..., restic=...,
storage_review=..., prepare_pair=..., pair_review=..., inspect_reader=...,
readback=...)` and call `run()`. Use the approved `StorageLease` and
`Placement` and an absolute reviewed Restic executable. Supply the ordered
app and relay `RoleMaterial(role, writer_identity, writer_public_key,
reader_public_key, password_file)` records. The role writer private keys
and passwords must be distinct protected files. Transfer only public reader
keys to the builder. The storage host assigns role-specific read-only
and writer commands independently.

The controller supplies these bounded callbacks.

| Callback | Contract |
| --- | --- |
| `storage_review(phase, review_sha256, deadline)` | Coordinate the external storage preview signature |
| `prepare_pair(context, repository_digests)` | Return `PreparedPair(writer, host_stage_sha256, relay_ca, relay_ca_sha256, tailscale, tailscaled)` for the live storage identity and approved pair plan |
| `pair_review(call, phase, review_sha256)` | Return true once the exact independently signed pair preview is available |
| `inspect_reader(call, context, repository_digests)` | Return true from the authenticated independent reader after checking both role repositories |
| `readback(call, snapshots, producer_manifests)` | Have the independent machine perform full encrypted readback and return the authenticated `Readback` covering the exact snapshots and producer manifests |

The builder initializes the two Restic repositories directly over pinned
SFTP. The installed hosts use the approved reverse SSH forward from their
own loopback port 22433 to storage port 22 only during repository commands.
The independent reader uses its own authorized public /32 and read-only
role keys. Before the pair starts, the builder verifies the two encrypted
configuration digests again and requires the independent reader check.
The installer and secrets adapter must agree on all four original and
replacement stage paths and SSH host keys.

The reader callback gets the two exact protected producer manifest paths
in app and relay order. The controller delivers those bytes independently
of the storage download path. Keep the independent reader's credentials
and its repository exports on the independent machine. The builder
rechecks its source manifest bytes after the signed observation returns.
Both the pre-retirement and pre-restore checkpoints require a verified
readback for the exact pair of snapshots.

The operator adds the private peer units to local teardown. The
[session receipt](production-pair-session.md) records separate file purge,
scoped storage VM deletion and initial inventory checks.

Run the composition fixture from the combined Womb checkout.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_operator.py -v
```

The fixture uses the real operation composition with synthetic storage,
application, peers and independent-reader callbacks. It verifies exact
repo inputs, host stage binding, both manifest transfers, refusal on reader
drift and local cleanup when one writer group fails to stop.
