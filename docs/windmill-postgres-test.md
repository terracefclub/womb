# Windmill PostgreSQL trigger smoke test

This is a test-only harness for a private disposable Windmill v1.917.0
candidate workspace. It exercises the checked-in `tools/windmill-postgres/trigger_tls.rs`
integration fixture against a temporary PostgreSQL 18.7 instance using SCRAM
and TLS. It starts its own temporary database and leaves the deployed pin unchanged.

The fixture has SHA-256
`07617fadf327430d28eb953d2be92e9f6699623513098ad897276a3afe643185`. The
runner copies it into the candidate package test directory only if absent,
refuses a different pre-existing file, and removes only the copy it inserted.
It requires the exact candidate5 `backend/Cargo.toml` hash
`e17cdc8f78cd693c4306eb18e0a8c18c39cb8d6e70d0e21da657eb975b4c27dc` and
`backend/Cargo.lock` hash
`61cacc38b560d76670007ffbba69e1f73a9ffb89723ffc7ca3b8f44c0a701eab` before
and after execution. It also binds `backend/parsers/windmill-parser-wasm/Cargo.lock`,
`frontend/package.json` and `frontend/package-lock.json` to the candidate5
recorded SHA-256 values in `tools/windmill-postgres/pgtest.py`.

## Preconditions

- Run inside a private Linux network namespace where `lo` is the only visible
  interface. The runner verifies this and refuses any additional interface.
- Use the pre-provisioned Nix Rust/Cargo 1.97.1/1.97.0, OpenSSL and PostgreSQL
  18.7 tools. It installs no packages and never runs Cargo online.
- Supply a private disposable candidate source directory with no `.git`
  metadata, a private prewarmed Cargo home, and a private target directory.
  All three paths must be owned by the current user, mode 0700, separate from
  each other, and outside Git worktrees. The shared user Cargo home is refused.
- The cache must already contain the required locked registry and Git inputs.
  The test has no network fallback.

## Run

```sh
umask 077
python3 -B tools/windmill-postgres/pgtest.py \
  --source /private/candidate5/source \
  --cargo-home /private/candidate5/cargo-home \
  --target-dir /private/candidate5/target
```

Launch the command inside the approved private network namespace, for example
with `bwrap --unshare-all` exposing only loopback, the Nix store (read-only),
this repository (read-only), a private temporary filesystem and the three
disposable input directories. Set `PKG_CONFIG_PATH` to the Nix OpenSSL
development output’s `lib/pkgconfig` directory. Use clang and mold 3.0.0.
The helper requires at least 2 GiB free in the private target filesystem,
bounds the integration build to 10 minutes, test execution to 2 minutes, and
each log to 96 MiB. It runs `cargo test --locked --offline` for only
`windmill-trigger-postgres --test trigger_tls` with two jobs.

The harness creates an isolated PostgreSQL 18.7 server with SCRAM on TCP
and a trusted private Unix socket, `ssl=on`, `wal_level=logical`, one dynamically selected
loopback port, and short-lived test CAs. The server certificate has an IP SAN
for `127.0.0.1`. The password and certificate files live in a mode-0700
temporary directory. The password file is mode 0600. It requires the test to
pass and verifies afterward that the temporary server has no remaining
replication slots. PostgreSQL is stopped in a `finally` path, and the
temporary database and credentials are removed with the scratch directory.

The Rust fixture checks verified TLS, rejects a different CA and wrong
password, checks `pg_stat_ssl`, runs replication-mode `IDENTIFY_SYSTEM`, and
creates, verifies and drops a unique `pgoutput` logical slot. Failure labels
are static and do not include passwords, certificate contents or query data.
Logs are private temporary files and are removed with the scratch directory.

This test qualifies only the candidate PostgreSQL trigger TLS/replication
path. It does not build or deploy the Windmill service, test public network
connectivity, or use production credentials or data.
