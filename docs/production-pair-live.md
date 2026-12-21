# Linux rehearsal control handoff

The trusted controller imports
`Live(root, prepared_digest, storage_path, storage_digest, placement,
reader_keys, exchange)` from `infra/cloud/rehearsal_pair_live.py` and
calls `run()` on the unprivileged Linux builder. Supply the externally
reviewed preparation receipt and storage configuration digests, approved
placement, two independent Ed25519 reader public keys and an authenticated
exchange with the independent controller. The storage creator and pair
prewarm must already be staged. The prewarm provides the exact Pulumi,
SSH, SFTP, Restic and Tailscale executables.

The exchange receives a name, JSON object, absolute Linux monotonic deadline
and interruption callback. It returns a JSON object. The transport must
authenticate the independent controller and preserve the exact request and
response bytes. It is responsible for translating deadlines across machines
and treating a canceled or lost response as an unsuccessful operation.

| Event | Request and accepted response |
| --- | --- |
| `storage-foundation`, `storage-original`, `pair-foundation`, `pair-original`, `pair-replacement` | The exact preview bundle with `phase`, `review`, `input`, `saved`, and `stack`. Return `phase`, `run`, `sha256` and the armored detached OpenSSH `signature` for that review. The local writer independently verifies the signature. |
| `prepare-pair` | The verified stage receipt in `materialized`, plus storage `host`, the full pinned SSH `pin` line, `server_id`, `ip_id`, repository `digests`, `storage_scope` and `baseline_sha256`. Return the full approved pair writer configuration. |
| `inspect` | The two encrypted repository configuration `digests`. Return exactly `{"verified": true}` after verifying the independent reader can open the scoped repositories. |
| `check-before-retire`, `check-before-restore` | The scoped independent witness request with the exact snapshots and detached producer manifests. Return the corresponding authenticated witness response. The Linux adapter checks its scope and installs the validated receipt ledgers. |

The Linux operator materializes install closures with the actual proven
stock storage key. It keeps time for the independent writer approval inside
the bounded composition window. The configuration returned over the
authenticated channel must match the materialized tools, host stages and
installer targets and bind the exact run, expiry, storage scope and baseline.
The operator writes that configuration into the private `pair-settings`
sibling directory and passes its exact digest to the signed writer.

The callback sends protected producer manifest bytes in role order and
receives the independent readback ledgers. Independent reader private keys,
Restic exports and restored files stay on the independent machine. The
[session controller](production-pair-session.md) owns cleanup on failures
and interruptions.

Run the Linux handoff fixture from the combined Womb checkout.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_live.py -v
```

The fixture exercises the preview bundle, exact writer configuration,
signed review reply shape and independent readback callback with synthetic
materialization and exchange responses.

## Supervised start

Use an approved private, non-Git run directory on each machine. The Linux
side uses the exact prewarmed Git archive, the dedicated provider token
file and the builder's existing shared build lock. Before starting, compare
the archive's tree manifest, Pulumi source digest, release revision, both
website artifact hashes and installer digest against the reviewed sources.
Verify the full project inventory against the preserved baseline.

The independent operator keeps the private Ed25519 files `approver`,
`reader-app` and `reader-relay`, their adjacent `.pub` files, and two
distinct `app.password` and `relay.password` files. All eight files use
mode 0600. Use 64 random lowercase hex digits followed by a newline for
each password. Provide only the passwords to Linux preparation. Deliver the
provider credential through the protected run-local file channel. Never
copy the approver or reader private keys to Linux.

1. Over the pinned connection, run the reviewed Python interpreter with
   `-B -u infra/cloud/rehearsal_pair_run.py ready ROOT PREPARED_SHA256`.
   Keep the JSON on a private pipe. Compare it with the preflight pins.
2. On the independent machine, construct a read-only resolver and call
   `rehearsal_pair_launch.operator(local, ready, token, inventory, builder_cidr,
   reader_cidr, resolver=resolver)`. Check stock for both CPX42 and CPX22
   in Nuremberg (`nbg1`, original pair) and Falkenstein (`fsn1`, replacement
   pair). The temporary CPX22 store stays in Helsinki (`hel1`) throughout.
   The independent reviewer checks each server and Primary IP against the
   site for its phase before signing. After retirement the provider can
   reissue a released address with a new resource ID. Before installation,
   the controller rejects either replacement address if either original
   host used it. The final peer check also requires a changed relay address.
   Both controllers may share a public NAT address. Their identities,
   privileges and signing roles are separate. Check current capacity,
   both IPv4 /32 addresses, clock agreement and the maintenance window.
3. Construct the SSH argument list with `rehearsal_pair_remote.ssh_command`
   using the pinned host file, builder identity, source and run paths,
   reviewed Python, preparation digest and absolute shared lock path.
   Call `connect(argv, operator, prepared_digest, private_error_log)` from
   that module, keeping the process supervised. The lock covers storage
   setup and the final build. The materialization and approval period
   is capped at 1,200 seconds and ends earlier if required to preserve
   the complete pair and teardown budgets.
4. Require a passed session, both encrypted reads, a passed replacement,
   verified file purge, storage deletion and independent agreement with
   the initial project inventory. Verify all run-scoped timers and writer
   units are absent. Only then remove run-local secrets and synthetic
   state. On a lost connection retain the exact source, expiry authority
   and credential until the scoped cleanup and reconciliation finish.
   Failure locations include only module names and line numbers.
