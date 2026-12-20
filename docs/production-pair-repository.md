# Paired Restic repository setup

`rehearsal_pair_repository.PairRepository` establishes the two role-specific
repositories and supplies the exact repository config digest used by backup
evidence. The constructor is:

```python
PairRepository(endpoint, credentials, runner, restic, *, sftp="sftp", now=time.time)
```

`endpoint` is the approved `StorageEndpoint`. `credentials` is an ordered pair
of `RoleCredential(role, username, storage_run, storage_host, identity,
password_file, known_hosts, repository)` values. Roles must be `app`, then
`relay`; account names are exactly `tr-{role}-w-{storage_run[:8]}`; repositories
are exactly `repository/app` and `repository/relay`. Each private identity,
repository password and known-hosts file must be private owner-only regular
files. Each role pin must match the storage endpoint pin. The endpoint must be
the IPv4 storage host directly reachable on SSH port 22 by the approved builder.

Call `initialize(storage_call)` in the storage workspace with
`storage_call.step == "initialize-storage"`. It checks each remote role
directory is empty, runs bounded `restic init` with `RESTIC_PASSWORD_FILE`, and
records the SHA-256 of the raw SFTP-downloaded `config` file for each role. A
private receipt prevents retries; any remote files, previous receipt or
partial init block a second attempt.

Call `verify_configs(pair_preflight_call)` under the paired plan. It re-downloads
both configs through strict pinned SFTP, checks them against the init receipt,
and binds the digests to the pair run, builder scope and storage scope in the
pair workspace. The backup operation calls
`repository_config(call, host, snapshot_id)` after Restic backup. That method
confirms the exact full snapshot ID is present in the role repository,
re-downloads config and returns its unchanged digest for the `Snapshot` record.

All child commands use argument vectors through `Call.run_child`, caller
deadline and cancellation, exact SSH options (`-F /dev/null`, no agent,
`IdentitiesOnly`, strict host checking and only the approved known-hosts file),
and a minimal environment. No credential value is placed in argv or sent to a
shell. The adapter does not run backups or restores.

Run offline synthetic boundary tests with:

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_repository.py -v
```

Tests cover both empty-role initializations, durable scoped digest binding,
post-backup snapshot verification, duplicate credential refusal, rerun refusal
and non-empty directory refusal. They use a fake child runner; remote SFTP and
Restic transport are separately covered by the Linux-only
`test_rehearsal_pair_export_integration.py` test.
