# Temporary paired SFTP host

`rehearsal_pair_sftp_host.SftpHost` is the bounded stock SSH setup and teardown
adapter for the temporary synthetic storage lease. It consumes the lease's
`StorageEndpoint` (`run`, `host`, `admin_identity`, pinned `known_hosts`, and
`expires_at`) plus distinct producer and read-only public identities in app/relay order.
The caller supplies an authenticated endpoint executor; the included
`pinned_ssh_execute` uses `ssh` with batch authentication, the stock endpoint
pin, no forwarding, and a fixed helper on the stock root account. Private credentials are never
passed in command arguments. Role public keys and run-owned path names are the
only provisioning payload.

The helper creates one account per role, `tr-{role}-w-{run8}`, under the
root-owned chroot `/srv/terrace-pair/<run>`. The role repository is
`repository/app` or `repository/relay`. Each account has separate producer and
reader keys in its root-owned authorized-keys file. `restrict` disables key
forwarding, agent forwarding, and PTY allocation; key-level forced commands
run `internal-sftp -d /` for producer keys and `internal-sftp -R -d /` for
reader keys. The SSH Match block disables password login and all forwarding.
The helper validates `sshd -t` before reloading SSH and returns a narrow host
witness.

Purge requires the exact prepared `HostWitness` and an explicit
`synthetic_only=True` call. It removes the two users, their keys, the exact
run-scoped chroot and sshd fragment, validates sshd, reloads it, and requires a
remote absent-state witness. Never use this adapter for a repository containing
real data.

Offline tests use a synthetic endpoint and fake executor:

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_sftp_host.py -v
```

The real synthetic data-path test creates a Restic repository and transfers a
fresh copy through the OpenSSH `sftp-server` test process (`sftp -D`). On Linux,
run:

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_export_integration.py -v
```

On systems missing Restic or the OpenSSH SFTP server, the test is
reported as skipped. It validates actual SFTP protocol transfer and Restic
readability; it does not verify stock sshd account key restrictions or mutate a
host. No shared SSH config, user accounts or processes are touched.

The separate [stock Debian proof](pair-sftp-vm.md) exercises the account restrictions and purge.
