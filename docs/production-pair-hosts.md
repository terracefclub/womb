# Production pair host lifecycle

The paired controller calls `PairHosts` in
`infra/cloud/rehearsal_pair_hosts.py` with the same installer config and child
supervisor used for the four installed hosts. Keep it within the approved
disposable-pair workflow. The adapter checks the active lease, current
provider cohort, installed receipt, reviewed closure, boot ID and SSH pin
before running the native host commands. The provider inventory callback
must honor the current operation deadline and cancellation signal.

Both primary Restic repositories must already exist, with separate role
credentials and dedicated scope. The production app and relay closures
must use their reviewed repositories, run CA and operator key. The two app
closures must use the same reviewed website/CMS release. The original app
and relay start through `terrace-production adopt --new`. The adapter sets
the existing backup and sweep hold markers before adoption, so scheduled
jobs cannot race the initial synthetic writes.

The controller supplies these operations.

| Operation | Contract |
| --- | --- |
| `deploy_secrets(call, endpoint)` | Deliver the original or replacement encrypted envelope matching the exact installed host pin |
| `observe_seed(call, endpoints)` | Perform the synthetic operations and return `Seeded(state, checks, last_writes)` with the state keys and access decisions from the workflow |
| `repository_config(call, host, snapshot_id)` | Return the raw encrypted Restic config file SHA-256 from the authenticated, role-bound storage endpoint |
| `observe_replacement(call, endpoints)` | Read the same synthetic state, repeat the workflow's access checks and observe the original peer reconnect. Return `Acceptance` with the observed host IDs, state, access decisions and peer result |

The witness endpoints are in app, relay order. Preserve the seed observation
times. Stop the synthetic clients' writes before returning from the seed
operation. The replacement witness must read the restored content and
exercise the same memberships and peer identity using the fresh endpoints.

The adapter stops the original timers, ingress and writers through systemd
and checks their stopped states. After stopping the timers it runs a final
Keycloak readiness check. A failure blocks capture even if the earlier
synthetic sign-in succeeded. PostgreSQL and its setup unit stay up for the app's
read-only final dump, with the app-facing writers held. Its native
`terrace-backup run primary` is bounded over SSH. The controller stops
PostgreSQL before publishing the hold. The relay's final backup runs with
Headscale stopped. For each role the adapter selects the single new exact
snapshot, fetches the file hash map and escrow digest directly over producer
SSH, and writes a private manifest. The adapter exposes that manifest through
`manifest_path(call, snapshot)`. Transfer its exact bytes over the
authenticated source channel separately from the repository export.

The second independent read must verify the same original snapshots and
producer manifests. Each replacement restores its exact snapshot into
`/var/lib/terrace-restore`, verifies the native reconciliation result and
compares the full staged file set against the original producer map before
copying PostgreSQL, the CMS media and outbox, or Headscale's database and
keys. It starts the restored role via `terrace-production adopt --restored`
and runs the app's CMS migration gate. The adapter verifies the persistent
backup and sweep hold markers, skipped timer conditions, and idle maintenance
services before and after replacement acceptance. The app identity-health
timer remains governed by the production profile. The retirement verifier
independently rechecks the original writer hold under the provider lock.

## Prepare host keys and encrypted stores

Run the staging command on the approved Linux controller before building the
four reviewed install targets. Use a fresh canonical 0700 run directory
named for the approved run and a separate private tmpfs directory. The tool
path is the resolved, packaged `terrace-secrets` executable. Prepare a
private 0600 input JSON with `schema` set to 1 and a `roles` map containing
`app` and `relay`. Each role maps the following names to canonical absolute
paths of single-link 0600 files in private directories.

- `tls/certificate`
- `tls/key`
- `backup/primary/repository-password`
- `backup/primary/sftp-key`

Use the synthetic TLS material issued by the reviewed run CA and the
distinct producer credentials from storage setup. Review the input document
and pass its independently checked digest. The command invokes the native
secret store tool to create a synthetic escrow identity, generate the two
original profiles, and re-encrypt each role to its distinct replacement
host key. The private files and encrypted stores stay outside Git.

```sh
direnv exec . python3 -B infra/cloud/rehearsal_pair_hosts_secrets.py \
  --directory "$pair_run_directory" --scratch "$pair_private_tmpfs" \
  --tool "$pair_terrace_secrets" --inputs "$pair_secrets_inputs" \
  --approved-input-sha "$pair_approved_secrets_inputs_sha"
```

The stage receipt records the escrow public recipient, four staged SSH-key
paths and fingerprints, and four ciphertext digests. Use the escrow recipient
in both production-profile builds. Keep the escrow identity and approved
storage recovery files private and available for independent recovery. After
reviewing the receipt independently, supply its digest to
`PairHostSecrets(directory, approved_stage_sha256, transfer)`. Use
`PairHostSecrets.stages()` to resolve the installer's `host_stage` and
`host_public` paths. Its `deploy_secrets` callback verifies that the staged
store key and encrypted envelope still match both the receipt and the
installed pin. Connect `transfer` to `PairHosts.deliver_encrypted`. The
guest accepts the ciphertext through the native `terrace-secrets install`;
replacement delivery sets the native replacement marker.

Once each installed host has been verified, remove its exact temporary stage
with `terrace-secrets host unstage ROLE --stage STAGE_PATH`. Use the stage path
recorded for that phase and role. On an aborted run, account for all four
temporary stages after local activity has stopped, and preserve the protected
encrypted receipts and recovery references.

## Application acceptance

Construct `PairApp` with the bounded installed-host SSH runner from
`PairHosts`. Call `seed(call, app_endpoint)` at `seed-and-check` and
`observe(call, app_endpoint)` at `verify-replacement`. Each returns
`AppObserved(state, checks, observed_at)` for the controller to combine with
the relay evidence. The paired closure includes Python and makes the
reviewed public run CA available to the probe. The app's production
profile maps the three synthetic HTTPS names to its gateway loopback
addresses.

The probe requires the installed deployment manifest to say `rehearsal` and
`app`. Its seed command brings up a native temporary Keycloak administrator,
enrolls only the three synthetic users through the loopback API, then removes
the temporary account and verifies that its password no longer signs in.
The editor completes the HTTPS authorization-code login, creates and edits
a synthetic CMS event, and uploads a private PNG through the CMS. Each
checkpoint reads the edited event and original PNG bytes, fetches the
published OIDC signing keys over TLS, and binds the current member to the
same issuer and provider subject. The member portal, guest refusal,
member-to-editorial refusal, denied cross-origin mutation, and anonymous
private image refusal use the native gateway. The controller also attempts
only the three known private service ports from outside the host, with SSH
reachability checks before and after.

## Offline verification

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_hosts.py -v
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_hosts_secrets.py -v
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_app.py -v
```

The tests use synthetic inventory, a fake SSH runner and a fake native secret
store. They cover exact command paths, phase identity checks, duplicate
snapshots, failed app backup, writer drift, an unverified restore, a changed
manifest, a damaged staged tree, a failed reconnect and a released timer.
The app tests check the role gates, redirect and PKCE handling, upload
request, and private listener decisions with local doubles. The private-stdin
test runs a real local subprocess. The production recovery
VM evidence for the native commands is linked from the
[restore-promotion runbook](restore-promotion.md).
