# Disposable offsite storage lease

`infra/cloud/rehearsal_pair_storage_lease.py` acquires a single stock Debian
relay-shaped host using the existing console-probe cohort profile. The lease
creates one SSH key, one TCP/22 firewall, one IPv4 primary address and one
Debian 13 virtual machine. Its storage sits on the temporary server disk.
The main pair and storage use separate run IDs, approved plans, exact
create-only reviews, signing namespaces, provider manifests and expiry units.

Select an approved site in Finland for a pair in Germany or an approved
site in Germany for a pair in Finland. Review the builder and independent
reader's fixed public IPv4 /32s before preview. Shared NAT egress results in
one firewall source. The pair's producers need the separately verified
builder forwarding path to reach the endpoint using one of those /32s.
The storage lease authorizes only the configured SSH sources.

## Prepare the lease

Use the protected private run directory named for the storage run and a
separate mode 0700 sibling directory for the settings and signatures. Stage
the same reviewed source archive and creator dependencies as for the
[production pair writer](production-pair-writer.md). The source manifest
digest covers the staged checkout and the storage writer. Copy the staged
`rehearsal_lease.py` to the run directory in mode 0600 for the expiry timer.
Stage a fresh mode 0600 stock root Ed25519 private key as `operator-ed25519`
and a fresh `original-relay-bootstrap-nonce` generated with
`rescue_install.write_proof_nonce()`. Pin only the public key and nonce digest
in the plan. Keep the independent approval signing key with the reviewer.

The mode 0600 configuration JSON has exact fields `schema` (1), `plan`
(the fields of `dataclasses.asdict(StoragePlan(...))`), `approved_sha256`,
`credential_sha256`, `config` and `approval_public_key`. The controller pins
the exact file's SHA-256 from the independent review. The `config` object
contains `run_directory`, `source`, `python`, `credential_file`,
`manifest_sha256`, `sudo`, `unit_path`, `child_path` and `ssh_keygen`.
All paths must be absolute. `unit_path` must resolve the reviewed provider
tools and `child_path` must resolve the existing lease SSH and timer tools.
Use the same staged source manifest digest for `manifest_sha256` and the
plan's `adapter_sha256`. Compute `baseline_sha256` over the complete
provider inventory identities before creating the storage host. The pair's
baseline will additionally include the four storage resources.

The storage window must fit the full acquisition budget of 1,500 seconds,
the main pair's minimum lease time, the pair's 900-second independent expiry
cleanup allowance and the storage's 600-second cleanup allowance. The
storage expiry remains within the existing 21,600-second maximum. Window
checks also include the storage's own 900-second expiry cleanup. Check the
planned pair run, site and expiry against the main pair's approved plan
before starting it.

## Acquire and close

The trusted Linux controller constructs
`StorageLease(config_path, config_sha256, runner)` and calls
`start(deadline, cancelled, review)`. Pass a monotonic deadline with the
full acquisition budget and an interruption callback. The review
coordinator is called with the phase, exact preview digest and absolute
monotonic deadline. It returns after the correct detached signature arrives
within that deadline. The signer uses
`storage_approval_message(plan, phase, review_sha256)` and signs those bytes
with the `terrace-storage-lease-v1` OpenSSH signing namespace. Place only
the mode 0600 `foundation-approval.sig` and `original-approval.sig` beside the
configuration. The dispatcher and the bounded writer verify the respective
signature against the pinned key. The existing stock host-key proof binds
the active IPv4 and server ID to the self-generated host key before the
controller returns the endpoint.

The endpoint contains `run`, `host`, `server_id`, `ip_id`, `location`,
`admin_identity`, `known_hosts` and `expires_at`. Use the admin key and
pinned stock known-hosts path for provisioning the temporary SFTP service.
Once the endpoint is ready, `storage_inventory(deadline, cancelled)` produces
the complete storage-plus-initial baseline for the paired lease.

After the pair's independent final audit agrees with that baseline, verify
the synthetic repository purge and call
`cleanup(deadline, cancelled, purge_verified=True)`. Cleanup confirms that
only the approved initial baseline and storage assets remain, settles the
exact storage writer units, uses the existing scoped lease cleanup and
independently reads the initial baseline before disarming expiry. A partial
or ambiguous dispatch keeps its expiry coverage. Storage cleanup can
retire its own resources only. Keep transport, escrow and purge receipts
protected alongside the corresponding run evidence.

Run the fixture from the Womb root.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_storage_lease.py -v
```

The fixture uses actual detached SSH signatures, the stock proof receipt
validator, the Pulumi review validators and the cleanup ledger. It simulates
the stock SSH proof observation, provider inventory and supervised-unit responses. It verifies
scoped deletion and rejection of a foreign signing namespace, lost
acknowledgement, premature purge and paired inventory drift. No live
provider, SSH host or remote storage creation is involved in the fixture.
