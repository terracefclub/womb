# Independent Mac Restic witness

`MacWitness` consumes the builder's JSON request over the caller's authenticated
SSH transport, independently reads repository config twice per role, downloads
fresh repository copies through the pinned SFTP exporter, then runs
`PairReadback` and the Restic reader on the Mac. Separate export directories
for both checkpoints make file and inode reuse detectable.

Request times use whole UTC seconds. If the builder has reached the next
second first, the reader waits once for its own clock to reach that second
within the original monotonic deadline. It rechecks the timestamp and lease
before any SFTP operation. A larger lead, a stalled clock or an exhausted
deadline stops the run. Neither machine adjusts the evidence timestamps.

The public constructor is:

```python
MacWitness(directory, storage_run, host, pin_bytes, reader_keys, passwords,
           repository_digests, plan)
```

The directory must be an owner-only `0700` directory named for `plan.run`, with
the manually established `production-pair-started.json`. `reader_keys` and
`passwords` are exact app/relay maps of owner-only files. The host key pin is a
single normalized `host ssh-ed25519 key` line. `repository_digests` is the
producer's detached config hash for each role.

On Linux, `make_request(call, snapshots, producer_manifests)` returns a
JSON-safe request with exact plan approval, scopes, snapshot rows and base64
detached manifest bytes. The Mac calls `readback(step, request, deadline)` and
returns the exact two ledger records. Linux calls
`verify_response(call, snapshots, request, response)` after authenticated
transport; that function rechecks scopes, all hashes, role order, checkpoint
uniqueness and file-map consistency, writes the same started/verified ledger
records into the workflow directory, and returns a typed paired `Readback`.

No signatures or transport are implemented here; the caller owns both. Every
SFTP operation uses the pinned host key, one role's read-only key, fixed
`/repository/{role}/config` and repository paths, a private `known_hosts` file,
and a monotonic deadline. Restic uses the detached per-role password file.

Tests cover JSON-safe producer requests, response replay rejection and both
ledger writes. Real encrypted SFTP/Restic transport is covered separately by
the Linux-only `test_rehearsal_pair_export_integration.py` using OpenSSH's
`sftp-server` test mode. No network listener or cloud action is started here.
