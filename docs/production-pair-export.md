# Production pair SFTP export adapter

`rehearsal_pair_export.SftpPairExport` implements the `receive(call, snapshots)`
callback consumed by `PairReadback`. Configure exactly one explicit `SftpSource`
for each role. Each source includes its role, hostname, port, username, absolute
remote repository directory, pinned OpenSSH `known_hosts` bytes, owner-only
identity file, and detached manifest and escrow bytes obtained from the
independently authenticated source channel. The repository is never trusted to
provide its own expected manifest or password.

Each call makes a new role and checkpoint directory in a private staging root,
uses `sftp` in batch mode with `IdentitiesOnly` and strict host key checking,
and writes separate private evidence files beside (never inside) the copied
repository. The export ID is newly generated each time. The detached manifest
must bind role, selected snapshot, repository config digest and escrow digest.
The adapter checks the escrow digest before opening SFTP. The paired reader
subsequently verifies the exact Restic snapshot and all restored file hashes.

The transfer is bounded by the workflow deadline and cancellation callback,
with a 600 second adapter cap. The 8 GiB and 500,000-entry limits per role
are checked on the completed copy. Use a quota on the private scratch filesystem
to limit disk consumption during the transfer. After transfer it walks the copy without following links
and rejects symlinks, special files, hard-linked files, wrong ownership, loose
permissions, missing repository config and excess files or bytes. Failed
transfers leave only private partial staging for the workflow's cleanup; do not
reuse it. Re-run a checkpoint with a newly created staging root.

Offline boundary tests use synthetic detached manifests and a synthetic local
copy operation:

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_export.py -v
```

Run `test_rehearsal_pair_export_integration.py` in the same directory for the
real OpenSSH subsystem and two independent Restic reads. See the
[stock Debian fixture](pair-sftp-vm.md) for account and SSH policy checks.
