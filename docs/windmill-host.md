# Optional Windmill runtime

The prototype consumes the official unchanged Community Edition image. Its
OAuth authentication includes non-public proprietary code, unlike the pure OSS
Nixpkgs package whose OAuth implementation is a stub. The upstream free CE
limits SSO to ten users; this is not an Enterprise trial or a paid license.
See the [exact upstream license](https://github.com/windmill-labs/windmill/blob/v1.861.0/LICENSE).
The [separate Nix candidate](#source-built-keycloak-integration-check)
builds the public source with a Terrace login handler. The official image stays
unchanged.

Inspect a proposed official image pin from a clean checkout (public metadata
only, bounded network requests, registry bearer tokens never printed):

```sh
direnv exec . bun platform/oci-image.ts windmill-labs/windmill 1.861.0
```

The Linux/amd64 manifest digest is verified against its bytes before reporting.
This metadata lookup is not runtime or functional acceptance.

Fetch/verify the pinned archive on the Linux builder, without starting a service:

```sh
direnv exec . env BUILD_LOCK=/absolute/private/shared-build.lock CHECK_TIMEOUT=900 CHECK_BUILD_TIMEOUT=900 ./platform/run-check --impure --file platform/windmill-image-check.nix
```

For reviewed pin updates that expression also accepts `--argstr version`,
`--argstr imageDigest` and `--argstr archiveHash`. These override only a private
preflight evaluation, leaving the runtime pin untouched. An intentional dummy
archive hash can identify the actual fixed-output hash; its expected mismatch
is never a passing verification. Commit the measured hash and repeat the
default check, then run the full runtime/SSO acceptance before claiming support.

## Native PKCE release prerequisite

Upstream [1.861.0](https://github.com/windmill-labs/windmill/releases/tag/v1.861.0)
(November 4, 2026) introduces per-provider SSO PKCE. The bootstrap explicitly
sets `pkce: true` beside the Keycloak client credentials, matching the
[upstream implementation contract](https://github.com/windmill-labs/windmill/pull/12189).
The flag is opt-in for existing providers: merely changing the image does not
enable it. Upstream describes a fresh verifier per login, S256 challenge and
HTTP-only cookie, and callback verifier exchange. Our strict Keycloak client
and browser acceptance remain required; static authorization parameters are
not substituted for native verifier binding.

The previous 1.839 functional trial observed an authorization request failing
S256/challenge validation. No per-user SSO acceptance was established. The new
image requires its own runtime and browser proof before enabling any profile.
Source review found 16 added forward migrations, including older timestamps;
the new latest version is 20261102180907 and the three background migration
identifiers are unchanged. Image-bound migration markers force explicit stopped
writer migration on this pin change. No live database upgrade is performed by
these disposable checks.

Checked November 5, 2026: the five published upstream
[security advisories](https://github.com/windmill-labs/windmill/security/advisories)
list patched versions no later than 1.782.0. This is a dated advisory check,
not a claim of vulnerability absence. The 1.861 license adds explicit terms for
internal unchanged CE/API use and commercial redistribution/embedding; this
prototype uses the unchanged official image internally, with no license bypass,
image modification or commercial embedding. Actual rollout remains separate.

## Runtime and bootstrap boundary

`nixosModules.windmill` is optional and disabled in every actual profile. It
runs the original hash-checked image as UID44123, with no capabilities, no
privileged mode, no Docker socket, a read-only image filesystem and bounded
writable `/tmp`. Server/worker bind loopback; nginx adds a distinct non-default
HTTPS vhost. External TLS files are systemd credentials. Host/container UID
matching and a read-only PostgreSQL socket mount provide peer authentication as
`terrace_windmill`; no database password or bridge listener is introduced.
The mandatory upstream `windmill_user`/`windmill_admin` group roles have no login.

Supply a root-owned0700 `inputsDirectory` (default
`/var/lib/terrace-windmill-inputs`) containing root-owned0400 `bootstrap.json`:

```text
adminPassword: independently generated32–4096UTF8bytes, trimmed/no controls
origin: exact configured https://hostname, no trailing slash
issuer: exact canonical https://identity-host/realms/terrace
clientId: terrace-windmill
clientSecret: independently generated32–4096UTF8bytes, distinct from adminPassword
approvedUsers: [{email, name, role: admin | operator}]
```

Unknown keys, duplicate accounts, the factory account in the approval list,
control characters, weak/equal secrets and more than ten SSO users fail closed.
At least one individually named administrator is required. This is operator
approval input, not a seeded/shared human administrator. The upstream factory
account is retained solely for protected local bootstrap/break-glass; its
factory password is rotated and explicitly rejected. Public password login is
blocked. Approved users use their own Keycloak accounts; unlisted existing
Windmill accounts are disabled without deleting their data.

Bootstrap writes/read-checks the closed OAuth signup policy, disables telemetry,
Hub synchronization and SMTP, keeps finished jobs for `terrace.windmill.jobRetentionDays`
(7 by default; Windmill deletes older ones for good), and configures the named Keycloak provider. Every
bootstrap begins by removing the public readiness marker, including invalid
inputs and failed reconciliation. nginx returns503 until successful rotation
and approval/provider reconciliation. Server restart and stop also remove that
marker; nginx may start concurrently without exposing a first-run window.

During reconciliation, send an empty object to disable automatic workspace
invitations. The [pinned settings implementation](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-api/src/workspace_settings_document.rs#L1195-L1206)
uses this form. The [CLI](https://github.com/windmill-labs/windmill/blob/v1.861.0/cli/src/core/settings.ts#L324-L359)
uses `invite_all: false` in the enabled, domain-limited case. Always verify
the persisted policy before publishing readiness. A fixed read-only query
under the application role reads just the workspace ID and invitation
policy. A missing workspace, an enabled policy, unknown fields, automatic
enrollment or group mappings all keep the gateway closed. One of ten
PostgreSQL connections is reserved for this check. The guest blocks the
bootstrap unit's PostgreSQL socket to verify that a read failure closes
ingress. It then repeats bootstrap with access restored and requires the
gateway to recover.

Initial user-free realm composition must call the pure
`platform/windmill/policy.ts` `windmillClient(origin, clientSecret)` helper:
confidential authorization code with S256 PKCE, exact
`/user/login_callback/keycloak`, no password/implicit/service-account grant,
profile/email scopes and optional offline_access. Append it to the existing TFC
production realm; do not duplicate the four website/CMS clients or seed users.
Keycloak startup import skips an existing realm: this helper is initial input,
not ongoing client reconciliation. Complete real SSO/denied-unapproved browser
proof is a separate release gate; a registered provider is not that proof.

## Explicit operator sequence and rerun

Enable the module only in a disposable configuration with runtime inputs/TLS
already delivered. Run `terrace-windmill-migrate.service` explicitly before
starting `podman-terrace-windmill-server.service` and
`podman-terrace-windmill-worker.service`. The migration unit conflicts with and
orders after both writers, runs the original server privately, waits for the
pinned SQLx ledger **and three resumable background migrations**, then stops its
exact container. Normal runtime has `SKIP_MIGRATION=true` and rejects a missing
or different-image migration marker. Upgrades/downgrades require separate schema
compatibility review; HTTP readiness alone does not mark a release migrated.

`terrace-windmill-bootstrap.service` repeats the same bootstrap used in server
startup. Both paths use the same root-private serialized ownership lock; wait
time is bounded at30seconds (exit75 if busy). Cancellation/failure removes the
readiness marker. Before success the owning run re-reads the protected input
and requires identical bytes and secure ownership/mode, so a long older run
cannot publish stale approval after an input update, even if a newer caller's
lock wait expires. A busy caller with unchanged input does not supersede an
identical successful reconciliation. It never needs a browser wizard. All diagnostics are fixed stage labels;
raw account/provider/token responses stay private. App/container logs use the
bounded16MiB volatile privileged `terrace-apps` journal. Server and worker have
explicit memory/CPU/PID bounds and PostgreSQL pools of 5 and 4 connections (`DATABASE_CONNECTIONS`).

Run the disposable real-image VM check on the Linux builder under the shared lock:

```sh
BUILD_LOCK=/path/to/shared-heavy.lock platform/windmill-check /path/to/accepted/tfc-source
```

The first cold image archive can be verified independently, with bounded
queue/build time, before VM execution:

```sh
cd platform
BUILD_LOCK=/path/to/shared-heavy.lock ./run-check --impure --file windmill-image-check.nix
```

To measure host systemd's completed-failure/stop/reset behavior without another
guest, create a root-owned0700 evidence directory and run on the Linux builder:

```sh
sudo -n python3 platform/windmill-unit-probe /private/root-owned-directory/probe.json
```

It creates one unique test-owned `false` unit (5s runtime bound), records the
original failure and post-stop state, then stops/resets only that unit in
`finally`. Main/control PIDs and the recursive cgroup must be empty, and the
final unit inactive, before success. The receipt is0600 and never overwritten;
controller commands have3s deadlines and the diagnostic phase has a30s bound.
On November 5, 2026, systemd261.3 returned stop status0 while retaining the
original failed state/status 1; resetting the exact stopped unit then made it
inactive/collected. The VM helper therefore preserves its original result,
requires zero main/control PIDs and an empty cgroup, resets only a known failed
test unit, and requires an inactive final state.

The check hash-verifies the same three secret-free TFC producer files as the
gateway check. It composes the reviewed `windmillClient` into a user-free realm,
boots actual native Keycloak, and checks trusted HTTPS discovery both as root
and as the restricted Windmill UID. No master administrator or identity users
are needed for this runtime proof. Per-user sign-in remains a separate check.
The wrapper is the acceptance entry point because this test requires the external
reviewed producer input; it is not exported as an input-free flake check.

The planned VM acceptance checks explicit real-schema migration, repeated
bootstrap, delayed/failed bootstrap503, rejected factory credentials, per-user
account records, one real bounded Bash worker job, unprivileged/read-only
container state, UID-scoped egress and retained data after exact service stop.
Record final passing source/result before considering these checks verified.
A generic job proves runtime only; it does not migrate membership flows.

### Official CE comparison with native Keycloak

This separate two-guest test starts with the deployed configuration's
1.861.0 pin. It loads the unchanged
[1.917.0 release](https://github.com/windmill-labs/windmill/releases/tag/v1.917.0)
from a test-only linux/amd64 manifest and Nix archive hash. The
[public source build](windmill-source-audit.md) has a different OAuth
implementation. A successful CE test cannot qualify that binary or change
the deployment pin.

Run on the Linux builder with the same private disk-backed scratch,
queue and accepted website source as the source-image test below.

```sh
direnv exec . env BUILD_LOCK=/absolute/shared-heavy.lock \
  BUILD_LOCK_TIMEOUT=1200 CHECK_TIMEOUT=2400 CHECK_BUILD_TIMEOUT=1800 \
  CHECK_STOP_GRACE=45 ./platform/run-check --impure \
  --file platform/windmill-ce-check.nix --argstr tfcSource /absolute/accepted/tfc-source
```

Before a repeat run, verify the pinned platform manifest via Cosign with
the GitHub Actions issuer and the exact tag workflow identity.

```sh
cosign verify --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity 'https://github.com/windmill-labs/windmill/.github/workflows/docker-image.yml@refs/tags/v1.917.0' \
  ghcr.io/windmill-labs/windmill@sha256:e4aa3beab8029de383163c15d13cfc36218c19f93328a6b25fdbbda9d31b09b6
```

The guest snapshots the original database after real synthetic jobs,
runs the new migration with ingress closed, checks the foreground and
background ledgers and starts the pinned server and worker. A browser
checks individual logins, denial, variable isolation and the original
roster job after migration and a fresh restore. Version 1.917 requires the
code capability for plaintext access to secrets. The individual administrator
must read the original value by digest. The operator who owns the variable
must receive 403 and the other operator 401. After rollback, the original
owner must again read the value. The test removes approval
and checks the original warm session and fresh sign-in. It restores the
pre-upgrade database and approval list and repeats the checks on 1.861.0.

The destructive helper is restricted to the marked guest. It checks both
generations of service units, containers, database sessions, archive
integrity and database identity before replacement. Discard guest disks at
exit. Never point this helper at a live database. This rehearsal covers a
local dump. Off-site recovery and the independent release security gate
are separate requirements.

### Source-built Keycloak integration check

The Nix recipe builds the public Windmill 1.917.0 code with Terrace's AGPL
Keycloak handler. It uses Windmill's existing login button, callback page,
account roles and native session cookies. The check enables it only on the
candidate server by setting `TERRACE_WINDMILL_KEYCLOAK_ISSUER` to the configured
HTTPS `/realms/terrace` URL and setting `DISABLE_RESPONSE_LOGS=true`. It uses
the existing `BASE_URL`, mounted `SSL_CERT_FILE` and protected bootstrap
settings. `TERRACE_WINDMILL_KEYCLOAK_SUBJECTS_FILE` points to the read-only
approval file in the server container. The gateway disables access logging and suppresses request-bearing
error logs on the callback page, which also returns `Referrer-Policy: no-referrer`.

The public [workspace implementation](https://github.com/windmill-labs/windmill/blob/e7fdc4a6f7c4afaa993f59f17353252bf4b647e3/backend/windmill-api-workspaces/src/workspaces_oss.rs)
cannot change automatic invitation settings. Only the candidate bootstrap
unit sets `TERRACE_WINDMILL_VERIFY_AUTO_INVITE_ONLY=1`. It verifies the same
stored invitation policy as the original bootstrap and skips the unsupported
write. The original image still sets the policy before migration. This test
starts with existing accounts and a rotated recovery password. The public
source also lacks the [account creation and password rotation handlers](https://github.com/windmill-labs/windmill/blob/e7fdc4a6f7c4afaa993f59f17353252bf4b647e3/backend/windmill-api/src/users_oss.rs)
used on first install. Terrace adds both, described under
[first install](#first-install-bindings-and-sign-in-audit-for-the-source-build).

The handler binds each authorization-code exchange to the issuing realm, the
confidential `terrace-windmill` client and a single browser's Secure, HttpOnly
cookie. It uses OIDC discovery and signing keys over verified HTTPS, S256
PKCE, and the library's ID token validation with RS256 and a nonce. The
five-minute login attempt is held in memory on the single server. The
server checks its deadline when consuming the callback, after token
validation and after database locks, before starting the native session write. Restarting
that server requires starting a new sign-in attempt. The approval file contains
the exact `issuer` and an `accounts` list of objects containing `email` and
`subject`. Each subject is the OIDC `sub` obtained from trusted Keycloak enrollment
records for that person. The root-provisioned file must be owner `root`, mode
`0440`, and readable via the Windmill server's dedicated group. Preserve it with
the private application configuration through restore. A missing or invalid file
disables the provider. The verified token must match both the email and approved
subject of an enabled Windmill Keycloak account. Reassigning an email in Keycloak
does not transfer application access. Login cannot create accounts or issue a
session for the private `admin@windmill.dev` recovery user.

Subject bindings govern new logins. Before removing or replacing a
binding, revoke the original Windmill account through the approved-user
bootstrap. Confirm the account is disabled, all of its native tokens have
been removed and its existing browser session is denied. Only then rotate
the binding and review a new approval. The restore test exercises revocation
with an active session.

Run on the x86-64 Linux builder with the reviewed website source, shared build
queue and disk-backed private scratch described below. Keep the candidate image
rooted while the two-guest test runs.

```sh
direnv exec . env BUILD_LOCK=/absolute/shared-heavy.lock \
  BUILD_LOCK_TIMEOUT=1200 CHECK_TIMEOUT=2400 CHECK_BUILD_TIMEOUT=1800 \
  CHECK_STOP_GRACE=45 ./platform/run-check --impure \
  --file platform/windmill-source-keycloak-check.nix --argstr tfcSource /absolute/accepted/tfc-source
```

The test binds the running server, worker and migrator to the exact Nix image.
It runs browser login for individual administrator and operator accounts,
checks S256 and native session cookie attributes, and requires denial for
unknown users, absent browser binding, wrong state and reuse of a completed
attempt. It repeats login, existing job and roster execution and permission
checks after migration and a fresh PostgreSQL restore with the original subject
bindings. The restored server starts without the binding file. The guest
requires an empty provider list, a 404 on the login route and a 503 at the gateway, then
reinstalls the protected copy before opening ingress. This tests recovery
on the same guest. The [first install check](#run-the-first-install-and-replacement-check)
covers a replacement host.

A valid Keycloak sign-in with an approved, verified email and a
different bound subject receives 401 and creates no Windmill session. Another
approved account can sign in during that check. It then removes an approval
and tests fresh login and revocation of a warmed session issued by the restored
source candidate. It stops Keycloak and checks public sign-in denial and
root-only administrative readback, then confirms approval enforcement after
Keycloak restarts. The original database and approvals are restored and proven
with the original Windmill image during rollback.

The browser requires `Cache-Control: private, no-store` and
`Referrer-Policy: no-referrer` on the callback document. The guest checks the
current boot's Windmill, nginx and Keycloak journal scopes for callback URLs
carrying query strings and for codes observed by the browser. It compares
transient code digests inside the guest and emits a fixed verdict. This is a
journal check for the tested path and configuration.

On 2026-12-21 the Linux guest completed this sequence in 1,170 seconds for
Windmill 1.917.0, archive SHA-256
`46f625f8bf2d25e776f887a6473c0794a4790a8a8a63e80e419b65b3a9aa40be`.
All five journal checks passed. After approval removal, the first probe
denied the restored candidate session in 27 ms and the original session
after rollback in 627 ms. These are observations from one synthetic run.

The public CE native audit API is a no-op. The Terrace handler writes its own
[sign-in audit](#sign-in-audit). Promotion requires passing upgrade and first
install runs on the exact source-built image and the independent release
security checks. The upstream CE comparison has its
own separate result. The [production profile](production-profile.md#applications)
uses the source build; no production server exists.

### First install, bindings and sign-in audit for the source build

`terrace.windmill.sourceBuild.enable` selects the Nix-built image in the
ordinary module. It is off in every profile. The option adds the Keycloak
handler settings, the callback page policy, the binding delivery and the
sign-in audit. A rebuilt image requires the explicit migration unit again.

The source build adds two handlers behind Windmill's existing superadmin
routes. One creates a password account and the other rotates the password of an
existing password account. Bootstrap then assigns the Keycloak login type.
Password rotation refuses Keycloak accounts unless a superadmin first changes
their login type. The gateway blocks password login either way. Passwords need 32
to 4,096 bytes, and creation stops at 50 accounts. The unauthenticated reset
route keeps the upstream refusal.

#### Provision the bindings

Enroll each approved person in Keycloak and write `bootstrap.json` first. Then
run these commands as root on the host that runs both services.

```sh
systemctl start terrace-windmill-migrate.service
terrace-windmill-bindings propose
terrace-windmill-bindings approve <SHA-256 printed by propose>
systemctl start podman-terrace-windmill-server.service podman-terrace-windmill-worker.service
```

`propose` pairs every address in `bootstrap.json` with its enabled, verified
Keycloak account and writes `subjects.proposed.json` in the inputs directory.
It prints counts and a digest. Read the file and check each person before
approving that digest. `approve` accepts only those exact bytes for the current
approval list and writes `subjects.json`, owned by root with mode 0400.

Every server start installs `subjects.json` into
`/run/terrace-windmill-subjects` for the container. The server does not start
when the file is missing, belongs to another issuer or omits an approved user.
Run `terrace-windmill-bindings install` to apply a removal to a running server.
Removing someone from `bootstrap.json` withdraws their binding at the next
install. Run the bootstrap unit too, which disables the account and ends its
sessions.

`approve` refuses to add or change a binding while the server runs. A changed
subject means a different Keycloak account now holds that address. A new
binding has no record of who used the address before. In both cases the command
deletes that address's sessions, API tokens and MCP grants. Start the server to
install the result. When an existing deployment gets its first bindings, every
approved person must sign in again and recreate their API tokens.

#### Recover the bindings on a replacement host

The inputs directory is part of the backup, so the approved bindings return
with the database and the Keycloak accounts they name. Follow
[restore promotion](restore-promotion.md). Restore the inputs directory before
starting the server. Confirm with `terrace-windmill-bindings propose`, which
must report no new, changed or removed bindings. If Keycloak was rebuilt
instead of restored, every subject changes. Review and approve a new proposal
with the server stopped.

#### End every session after a database restore

A restored database also restores its sessions and tokens, including ones that
were revoked after the backup. After restoring an older database, keep the
server and worker stopped and run `terrace-windmill-end-sessions` before the
first start. Everyone signs in again, and API tokens must be issued again. The
[migration rehearsal](nix-migration-rehearsal.md#rollback-differs-by-service)
runs it during rollback and requires the old session to be denied.

#### Sign-in audit

Each granted sign-in, and each refusal of a person whom Keycloak has verified,
adds one row to `terrace_audit.windmill_login`. A row holds the time, the outcome, a reason, the
email address and the Keycloak subject. The granted row commits in the same
transaction as the Keycloak session. If the table is not writable, sign-in
returns 503. The gateway also blocks password logins and superadmin login links,
which create sessions without a row. Refusals use `not-bound`, `not-approved`
or `email-not-verified`. Requests that fail before Keycloak verifies a person,
such as a wrong state, and requests that end in a server error are not
recorded. Windmill can renew a live session without a new sign-in or row.

PostgreSQL's `postgres` role owns the schema and table. The role shared by the
server and its worker jobs can only insert the four descriptive columns. It
cannot read, change or delete rows or choose the time. A job has the
application's own database access. It could still add a false row, insert a
session token directly or drop the whole database. Only trusted authors may
write jobs. Compare surprising entries with Keycloak's own login events. The
private `admin@windmill.dev` recovery login is not in this table.

The server stays stopped with `Windmill sign-in audit is not available` when
the table cannot be created or `postgres` does not own the schema and table. If
the database is healthy, a job may have claimed the names first. Treat that as a
security incident. Keep a private copy of the schema and find the job that
created it. Then drop `terrace_audit` as `terrace_windmill`, never as
`postgres`, and start the server again.

```sh
terrace-windmill-logins 50
```

This root-only command prints the newest entries as JSON lines. They contain
email addresses, so keep the output private. The rows are in the database backup.
A daily timer deletes entries older than `sourceBuild.loginAuditRetentionDays`,
400 by default. Backups keep them for their own retention period.

#### Run the first install and replacement check

```sh
direnv exec . env BUILD_LOCK=/absolute/shared-heavy.lock \
  BUILD_LOCK_TIMEOUT=1200 CHECK_TIMEOUT=3000 CHECK_BUILD_TIMEOUT=2700 \
  CHECK_STOP_GRACE=45 ./platform/run-check --keep-failed --impure \
  --file platform/windmill-source-install-check.nix --argstr tfcSource /absolute/accepted/tfc-source
```

Four guests run a first install with no official image present, individual
browser sign-ins, Bash and roster jobs, and the audit checks. The test then
backs up over SFTP, shuts the original down and restores onto a guest with an
empty disk. The same people must sign in there with their earlier jobs, private
values and audit rows. A missing binding file must keep the gateway at 503.

### Optional source-image migration and rollback proof

Run the upgrade proof on the configured x86-64 Linux builder after the source
image closure is available. This check leaves the Terrace Keycloak handler
disabled and verifies that the source candidate advertises no login providers.

```sh
direnv exec . env BUILD_LOCK=/absolute/shared-heavy.lock \
  BUILD_LOCK_TIMEOUT=1200 CHECK_TIMEOUT=1800 CHECK_BUILD_TIMEOUT=1500 \
  CHECK_STOP_GRACE=30 ./platform/run-check --keep-failed --impure \
  --file platform/windmill-upgrade-check.nix --argstr tfcSource /absolute/accepted/tfc-source
```

For direct driver debugging outside the sandbox, set `XDG_RUNTIME_DIR`
and `TMPDIR` to separate, fresh, mode-0700 directories on the builder's
disk-backed scratch volume before launching the driver. The driver places
both guest disks in the runtime directory. A user runtime tmpfs can fill
during the first image load even with ample space in `TMPDIR`. Require at
least 30 GiB free for the two disks and scratch, in addition to the Nix build
closure. After all guest processes have exited, remove only the directories
created for this invocation. Treat any guest I/O error as a failed run and
start fresh with empty disks.

The standalone check uses the same synthetic Keycloak and 1.861 Windmill
functional fixture to create distinct accounts and execute a persisted job.
Before stopping the old server, it reads back the original script, the
decrypted synthetic private variable and the exact completed job identified
by the browser receipt. It compares values in memory and omits them from
test output. It stops its existing writers, takes a custom PostgreSQL archive, then runs
the pinned 1.917 source image against the existing database via its Unix
socket. The candidate has an independent loopback listener and keeps the
existing restricted UID and egress policy. The proof requires the exact
successful SQLx migration and all three recorded background migrations,
unchanged approved identity and workspace rows, native private readback, and
real Bash and Python 3.12 jobs. The Python check counts supplied rows with the
standard library. It needs no external package index. Candidate readback also checks the script, private variable
and completed job from the original fixture. A second candidate start must
keep the migration ledger stable.

With candidate writers stopped, the test dumps the migrated database and
restores it at the normal name with a fresh database OID. The candidate must
read back the same identities, original script, private variable and completed
job, plus both new candidate jobs. A new worker must complete both languages
again on the restored database with distinct job IDs. The test then drops the
fresh synthetic copy, restores the pre-upgrade custom archive with another
new OID, and checks the original schema, identities and database privileges.
The original 1.861 services resume and run the existing browser verification
and removal checks, including the retained login and token revocation. Candidate
readback is through native loopback authentication. The test does not qualify
the candidate's browser or SSO support. A QEMU firmware marker, stopped-writer
check and exact synthetic database OID guard each rename or drop. The test
removes its archives on success and retains available archives inside the
disposable guest on failure. Archive contents never enter test output.

### Individual sign-in and worker acceptance

The separate functional check uses the pinned image, explicit migration and
reviewed initial client, with the approved-state bootstrap described below. Its
shared identity
fixture enrolls distinct synthetic administrator and operator accounts, an
initially approved operator for revocation, and an unapproved IdP account. No
account, password or generated realm enters the Nix store. It uses native
Keycloak login through the Windmill button and requires authorization code with
S256 PKCE and the exact callback; it never substitutes a shared admin session.
The official [Keycloak setup](https://www.windmill.dev/docs/advanced/setup_oauth#keycloak)
requires the `offline_access` scope already present in the reviewed client.
Community license limits and lack of automatic role/group reconciliation above
still apply; the fixture uses three individually approved app users.

From a clean checkout, allow its credential-free shell once with `direnv allow .`.
Run only on the configured x86-64 Linux builder with its shared heavy-job lock:

```sh
direnv exec . env BUILD_LOCK=/absolute/shared-heavy.lock \
  BUILD_LOCK_TIMEOUT=1200 CHECK_TIMEOUT=1500 CHECK_BUILD_TIMEOUT=1200 \
  CHECK_STOP_GRACE=30 ./platform/windmill-functional-check /absolute/accepted/tfc-source
```

`platform/test-identity-contract.nix` verifies the three accepted TFC producer
source hashes. The check requires no provider credentials or license bypass.
Its initial scope is native browser sign-in, exact per-user identity and role
readback, operator administration denial, private variable isolation between
operators, and an approved operator running a persisted Bash script on the real
worker. Public password login and anonymous identity reads must fail. Removing
approval must preserve the account but remove tokens and reject both its stored
session and a fresh IdP login. Token-cache invalidation is measured with a
130-second bound; it is not claimed to be instantaneous.

The private browser helper's `create` and `verify` modes retain a stable
workspace/script path, completed job identity/result digest, per-user identities
and private variable digest. The receipt contains no cookies or passwords.
`verify` starts fresh individual sign-ins, checks retained data and runs a NEW
worker job. A separate protected old-session file exists solely for the
`disabled` phase. These modes can bracket a later originals-off restore. The
standalone check covers restart continuity; it does not establish fresh-host
recovery, actual membership-flow execution, capacity under production load or
live Sheets/mail/payment integration. The source-matched native result is
recorded below; pure tests alone do not prove SSO support.
Measured November 5, 2026 at source `88842ca` on the old 1.839 image: the native browser flow emitted a
provider authorization request, but that request failed both the exact S256
method and challenge-format checks. The test stopped before individual login,
permission, worker and restart acceptance; all 15 recorded host identities were
gone afterward. This differs from the earlier loading-screen failure, whose
unobserved defaults established no PKCE result. Raw queries were not retained,
so these facts do not distinguish absent from malformed parameters.
The merged [PKCE prerequisite](https://gitlab.com/terrace/tech/womb/-/merge_requests/36) (historical GitLab MR)
now pins official 1.861 and enables its native per-provider setting. Its fresh
runtime check passed; the browser proof below establishes individual SSO against
the same strict S256 client policy.
Static extra parameters are not a substitute for per-login verifier binding.
Evaluating the driver requires retained native kernel/initrd, shared-filesystem
and test-network options on both guests. Ownership tags append a distinct key;
they never replace the framework's QEMU option list.
Pinned 1.861 returns exact 401 for superadmin and private-variable denials via
[`NotAuthorized`](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-common/src/error.rs),
the [superadmin gate](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-api-auth/src/lib.rs)
and [variable gate](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-store/src/variables.rs).
Its [script creation](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-api-scripts/src/scripts.rs)
now calls [check_role_can_code](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-common/src/workspaces.rs),
whose `PermissionDenied` maps to exact 403 for an operator. The public password endpoint still requires nginx 403;
successful per-user identity checks precede the role denials.

The first supported-version trial (`69c904d`, November 5) reached the worker
submission after native S256/callback-200, individual role checks and private
value isolation, then was denied access to the newly created script. Its
protected native journal showed the operator's cached folder list was empty.
Pinned [authentication caches folder ACLs for 120 seconds](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-api-auth/src/auth.rs),
and [folder creation invalidates only the creator's session](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-api-groups/src/folders.rs).
The check therefore opens another independent native operator session after
creating the shared folder and requires the same identity/role before job
submission. It changes no grant or cache setting. Failure facts distinguish
submission status, UUID validation, bounded polling and boolean result/owner
checks without recording job payloads, identifiers or credentials. The complete
native check exercises worker, restart and revocation together.

Unchanged bootstrap preserves existing sessions: it reads the native global
account inventory and sends only changed privilege/disabled flags. The native
[`superadmin` or `devops` update](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-api-users/src/users.rs#L1553-L1599)
invalidates sessions even when the supplied flag already matches. Real privilege
changes and reactivation still make the explicit native update and require
matching readback. Missing/duplicate approved identities or malformed fields
close readiness. Inventory uses one explicit page of 100 accounts and rejects a
full page as potentially incomplete, so a larger instance needs deliberate inventory
review rather than partial revocation. No unbounded paging is introduced.

Revocation positively resolves the retained alumni cookie at the end of restart
verification, immediately before approval removal. The native
[`disabled` update](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-api-users/src/users.rs)
deletes token rows; the public authentication implementation gives cached
session permissions an expiry up to 120 seconds. The check measures exact 200-to-401
convergence with a 130-second deadline, rejecting other statuses and late
responses, then requires global 401, fresh login denial and fresh approved
administrator/operator positives. It reports the measured delay without
claiming instantaneous revocation. The stable job/data receipt is unchanged.

The wrapper retains failed-build private state. Fixed stage/status facts and a
masked actual-page screenshot are copied only to owner-private failed-build
shared directories, never `$out`; runtime failure capture reuses the bounded
private module evidence path. All guests/writers must stop at completion or
failure through the existing bounded supervisor. Preserve retained data until
investigated; no automatic synthetic purge is added by this check.
Frontend failure facts cover only the latest sign-in page: 64 allowlisted
same-origin static/API path/status/MIME rows, 32 fixed network failures,
16 fixed page-error classes/kinds, pending-route counts and document readiness.
Queries/fragments, bodies, raw headers, cookies, callback codes and raw error or
console messages are omitted. Explicit truncation flags prevent an incomplete
capture being treated as proof of absence. Positive/failing metadata and private
marker suppression have focused tests; all authentication assertions stay active.
Auth facts reset for every person: `null` means a request/check has not occurred,
while observed PKCE and callback facts describe only that current login. Facts
are saved before optional DOM/screenshot calls so a failed renderer cannot erase
the network/error evidence.
The functional check trusts a separate synthetic CA and serves a signed
CA:false/serverAuth leaf for both exact fixture hostnames; OpenSSL verifies
purpose and hostnames before the fixture can build. System and browser trust
only the CA. The system bundle that holds it (Windmill's default
`identityCaFile`) is assembled at boot inside the guest from the public roots
and the CA's store path (`platform/test-system-trust.nix`), never a cached
`security.pki` copy; other test clients reference the store path directly.
This corrects the CA-as-leaf test pattern without asserting that it caused any
earlier frontend loading failure. The baseline runtime check's
default certificate fixture remains unchanged.

The check wrapper uses Nix `--keep-failed`. Before a failed guest is torn down,
it exports protected raw launcher/journal data, exact selected systemd state
(including completion code as well as status), and PID/start-tick observations
into a0700 directory under the failed build's shared directory, with0600 files.
It never uses `copy_from_vm` for these records: that would target substitutable
Nix-store output. Keep the failed build private; inspect only the named failure
artifact and do not publish it. A failed-build directory is retained by the
wrapper, not by an ordinary `nix flake check` invocation. The public summary
uses tested exact message allowlists; an absent message proves no stage or
cause. The fixed provider readback follows the pinned
[CE OpenAPI](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/windmill-api/openapi.yaml):
`oauth` contains provider objects with `type` and optional `display_name`.
Only Keycloak and no alternate provider is accepted.
The provider input also follows the pinned upstream
[Keycloak settings producer](https://github.com/windmill-labs/windmill/blob/v1.861.0/frontend/src/lib/components/KeycloakSetting.svelte):
the canonical realm URL is supplied as `org`, with an explicit fixed display
name and the exact login endpoints. Failure diagnostics expose only bounded
counts, HTTP status and fixed shape categories, never provider response values.
Strict provider readiness has a30s deadline, including per-request deadlines.
The pinned server polls settings invalidations every10s by default
([upstream main.rs](https://github.com/windmill-labs/windmill/blob/v1.861.0/backend/src/main.rs));
a5s readback loop could finish before one refresh. Ingress stays closed until
the exact provider check succeeds; an expired or late result cannot open it.

## Observed 1.861 runtime proof

On November 5, 2026, exact source `1f6b698` passed all nine native subtests
in 332.43 seconds. The default fixed-output archive hash verified, followed by
actual foreground/background migrations, persisted `pkce: true`, repeated
approved-user bootstrap, factory/public password denial, real Bash worker job,
UID/network boundaries, changed-input/concurrent and cancelled-owner failures,
closed ingress after failed rebootstrap, and final service stop/data retention.
All sixteen recorded host identities were gone; the isolated build namespace,
source-process and runtime-tag scans were empty. The immutable result was:

```text
/nix/store/rsskcbi5h8lz5aa5sgdznxb8576p48a3-vm-test-run-terrace-windmill-runtime
```

This is fresh-state runtime acceptance for the earlier bootstrap. The session
preservation follow-up is checked separately below. Existing 1.839 database
upgrade remains unproved. No profile was enabled.

## Observed individual SSO and session preservation

On November 5, 2026, native source `fa9d243` passed all four functional subtests
in **714.30 seconds**. It proved individual native code/S256 logins and exact
roles, unknown-user denial without account creation, operator administration and
authoring denial, private-variable isolation, persisted real-worker execution
with exact caller/result, and a new job after database/identity/app restart.
The original pre-restart session remained valid after unchanged bootstrap.
Removing approval then denied that warmed session after **5,015 milliseconds**,
with global 401, fresh login denial and fresh approved-user positives afterward.
Every writer/listener stopped and all 17 recorded host identities were gone;
source, workload tag and former isolated-namespace scans were empty. Result:

```text
/nix/store/wd5kjppb0wj2rlgv5ihy3lm0r8c703wb-vm-test-run-terrace-windmill-functional
```

Exact source `660035d` also passed the nine-subtest native startup/concurrency/
failure regression in **310.29 seconds**, with actual migration/bootstrap,
factory rejection, worker execution, changed-input/concurrent and cancelled
owners, failure closure and stop/retention checks. All 19 recorded host identities
were gone and owned source/tag/isolated-namespace scans were empty. Its result:

```text
/nix/store/w1zj2kh592f801iirga0m3ds1n27b7m6-vm-test-run-terrace-windmill-runtime
```

The same final snapshot evaluates to the exact successful functional artifact
above. The functional check uses a 1,500-second wall/1,200-second per-build bound;
the baseline regression uses 900 seconds for both. Each uses the existing shared
queue and supervisor, and all test services stop before the next lease.
Live membership/webhook/payment-email integration, encrypted originals-off
Windmill recovery and production load remain separate acceptance gates. The
original roster contract is exercised by the expanded proof below.

## Persistence and remaining gates

The database contains Windmill workspaces, queue/history, scripts, variables and
application secrets. Retain `terrace_windmill`, `/var/lib/terrace-windmill`
(migration marker) and the protected input directory. They are included when
`terrace.backup` is enabled. TLS delivery/independent escrow remains the operator's
responsibility if files live elsewhere. No backup target is enabled here;
actual encrypted restore and old-node-off combined recovery are follow-ups.
Stop the worker then server before taking a consistent database/input snapshot.
Worker `/tmp` and dependency caches are disposable and intentionally excluded.

Before promoting an existing instance to the source image, which carries only
Python 3.12, read what it already records, without changing anything:
`SELECT value FROM global_settings WHERE name = 'instance_python_version'`, and
look for script locks starting `# py: 3.13`. Upstream gives new instances 3.13,
and a stored value outranks the image's `INSTANCE_PYTHON_VERSION`. If either
shows 3.13, set the instance to 3.12 and lock those scripts again first.
[`terrace-promote`](nix-promotion.md) checks both and refuses until it is done.

### Managed Python runtime

The worker exposes the pinned official image's managed interpreter directory at
`/tmp/windmill/cache/py_runtime` through an absolute, read-only image subpath.
The [pinned Dockerfile](https://github.com/windmill-labs/windmill/blob/v1.861.0/Dockerfile)
installs Python 3.11/3.12/3.13 there. Native `uv python find` selects the interpreter;
its path cache and job/log directories remain disposable and writable.
No runtime package download or additional network access is enabled.

Worker explicit `/tmp` limits total 512MiB: 128MiB `/tmp`, 128MiB `/tmp/windmill`,
256MiB `/tmp/windmill/cache`. Both nested parents use mode 0700 and Podman's
[`U=true` tmpfs ownership option](https://raw.githubusercontent.com/containers/podman/v6.1.4/docs/source/markdown/options/mount.md),
which derives UID/GID from the container user without recursively changing the
separate interpreter mount. Server and migrator retain their original 512MiB
layout. Numeric `uid=`/`gid=` tmpfs CLI options are rejected by this Podman.

The full startup regression submits real Bash and Python 3.12 jobs. Python has an
explicit empty dependency lock and must return the exact result, run from the
managed directory and observe `ST_RDONLY` on its interpreter filesystem. The
container readback separately requires the configured user, read-only root and
exactly one `Type=image` mount at the runtime destination with `RW=false`.
Podman also reports a bind representation at that destination; selecting its
canonical image entry follows [GetMounts](https://github.com/containers/podman/blob/v6.1.4/libpod/container_inspect.go#L266-L274).
Failed synthetic results go only to the existing bounded root-private capture;
tokens, credentials and job payloads never enter probe stdout.

On November 5, 2026 exact source `4c0ea87` passed the small mount proof in
**112.70 seconds** and all **nine** native startup/worker/concurrency/failure/stop
subtests in **337.32 seconds**. The image remained unchanged; managed Python 3.12
and actual Bash jobs passed alongside factory rejection, account isolation,
UID-scoped egress, changed/cancelled bootstrap closure and retained state.
All eleven mount-proof and fifteen full-regression recorded host identities
were absent afterward; owned source/tag/former isolated-namespace scans were
empty. Results:

```text
/nix/store/fp549w2mv9pjmg38qg7z47mkxj0d4v43-vm-test-run-terrace-windmill-mounts
/nix/store/vhjj425yilmgdw9lxyzx4693b7bg0bz8-vm-test-run-terrace-windmill-runtime
```

For a small mount-only reproduction from a clean checkout on the Linux builder
with locked tools available:

```sh
BUILD_LOCK=/private/shared-heavy.lock BUILD_LOCK_TIMEOUT=1200 CHECK_TIMEOUT=300 CHECK_BUILD_TIMEOUT=300 CHECK_STOP_GRACE=30 platform/windmill-mount-check
```

It uses one 2GiB disposable guest without PostgreSQL, Keycloak, credentials or the
application. It reproduces the exact unsupported numeric-ownership error, then
checks shared production mount options, positive log/cache writes, native
managed Python, kernel read-only status and selected container readbacks.
Cold image import has a 180s bound; the whole check remains 300s. Exact containers
are removed in `finally`, and only inspection status 1 proves absence. The full
baseline command documented above retains its 900s wall/per-build limits.

This prototype permits only loopback egress for its dedicated UID, including
before telemetry settings are reconciled. Live Sheets, mail and payment access
remain disabled. Encrypted originals-off Windmill recovery and live provider-backed workflow
integration remain separate acceptance gates; original roster/SDK execution is
covered below. General worker code requires
trusted approved authors; privileged namespace/nested-container jobs,
Docker-in-Docker, LSP/multiplayer and hostile multi-tenant code isolation are not
provided. Other languages' hidden caches are unproved. Per-user login does not
make trusted-code execution a sandbox.

Upstream 1.861.0 exceeds the 1.782.0 fix boundary of
[GHSA-2jfj-x8j7-7mfh](https://github.com/windmill-labs/windmill/security/advisories/GHSA-2jfj-x8j7-7mfh);
this is version provenance, not a general security certification. Production
profiles, DNS/provider actions, complete membership/payment-email integration,
real-user enrollment, fresh-host restore, pressure/alert delivery and cloud
deployment remain disabled or unverified until their own acceptance passes.

## Offline roster worker

The synthetic workload uses the original roster source and its real SDK, with
fake Sheets transport and forbidden sockets. Its native proof below covers
execution and retained job/source/result receipts after restart. It does not
activate legacy email/payment delivery or any live provider. Originals-off
Windmill recovery remains the next combined acceptance gate.

Regenerate the public wheel metadata from the existing exact Python 3.12 lock:

```bash
direnv exec . bun platform/windmill-functional/wheel-pins.ts > platform/windmill-functional/membership-wheels.json
```

This bounded tool reads only public PyPI metadata, four requests at a time,
with per-request byte/deadline limits. It chooses universal or compatible Linux
amd64 CPython wheels, rejects yanked or other-host artifacts, and emits exact
filenames, sizes and SHA256 values. Review the resulting public pin diff before
committing it. No package is installed or imported by the metadata tool.

`writeWindmillInputs(sharedFixture)` in `windmill-functional/write-inputs.ts`
prepares exclusive root-private component inputs from one shared user-free
realm producer. Standalone fixture generation remains supported; importing the
writer performs no IO, and browser credentials exclude server/recovery secrets.

The `terrace-windmill-inspect` command uses only protected component
inputs and native loopback login/readback/logout. The installed command has a 45-second total deadline plus 5-second KILL grace. Run it after stopping and verifying Keycloak and its health timer; callers
must separately verify the public password route remains 403 and restart the
identity service cleanly. It reads workspace/account state without changing
approval, passwords or application data; its own native login/logout creates
and removes a temporary session. Tokens remain in memory. This is private
operator recovery, not daily shared administration. The native proof below
exercises it with identity stopped and verifies its additional persisted native
token row is removed; token-cache invalidation is not inferred.

### Original roster worker proof

`terrace.windmill.membershipRuntime` defaults off. Its opt-in immutable SDK closure
contains only hash-pinned Python 3.12 wheels for the exact existing membership lock;
Nix fetches/verifies each archive and the wheel installer validates RECORDs.
The worker receives the closure read-only at `/run/terrace-membership-python`.
Native `ADDITIONAL_PYTHON_PATHS` and exact anchored `PIP_LOCAL_DEPENDENCIES` entries
skip only these preprovided versions; no runtime package download or writable
code mount is introduced. The original lock stays attached to the saved script.

The explicit `--roster` option on existing browser `create`/`verify` modes preserves
their exact stdout and canonical `receipt.json`. It adds
`/root/windmill-functional/roster-receipt.json`, containing only stable operator/job
identities and code/contract/lock/result digests. It executes the eleven existing
roster tests with the real pinned Sheets/auth/HTTP SDK and synthetic transport in
the native Python 3.12 worker as the individual operator. The administrator stores
the reviewed source; the operator runs it. Verify checks retained code, original
job/result and a new job after restart, suitable for an originals-off restore.
The SDK and native extension imports must resolve inside the immutable closure.

From a clean checkout on the Linux builder, with the locked tools available:

```sh
BUILD_LOCK=/private/shared-heavy.lock BUILD_LOCK_TIMEOUT=1200 CHECK_TIMEOUT=1500 CHECK_BUILD_TIMEOUT=1200 CHECK_STOP_GRACE=30 platform/windmill-roster-check /private/reviewed-tfc-source
```

This retains the existing S256, unknown/revoked-user, private-value, operator-role,
Bash job, original-cookie continuity, bounded warm revocation and shutdown gates.
It additionally stops the exact identity units/listeners, runs the bounded private
`terrace-windmill-inspect` read-only recovery command, checks public password 403,
then restores identity without the deleted temporary administrator before verify.
The shared no-IO `writeWindmillInputs(fixture, directory?)` writer uses one reviewed
identity fixture; the standalone entrypoint still creates exactly one realm.

On November 5, 2026 exact source `4e6f87e` passed the expanded native test in
**732.58 seconds**, including all create/verify/disabled phases. It assembled the SDK closure from
twenty pinned wheels, imported real native extensions from the read-only
closure, and executed the eleven original roster cases as the individual
operator. The retained source/lock/old job/result and a new operator job passed
after application/PostgreSQL/identity restart. Private recovery passed while
identity and its listeners were stopped, without adding a persisted recovery-token row or
opening public password login. The original pre-restart alumni cookie remained
valid before removal; warm denial followed in **3862 milliseconds**, then fresh
revoked login failed while the remaining approved users still succeeded.
Final services/ports stopped, retained state checks passed and all fifteen
recorded host identities were absent; source/tag/former-namespace scans were
empty. Both exported-module and expanded-test evaluations passed, with all 140
frozen source files’ bytes and execution modes rechecked after the run. Result:

```text
/nix/store/y36kn3s8ihkdzz4mflwvrp3rp3j8c2f5-vm-test-run-terrace-windmill-functional
```

This proves the synthetic original roster contract and retained restart behavior.
Fresh-host recovery, live webhook authentication, deployment/cutover, legacy
payment-email parity and real provider integration remain separate gates.

The exported platform module consumes its own exact lock copy, checked byte-for-byte
against the original workflow lock by pure tests and the roster assembler. It does
not depend on files outside the platform flake source. Verify this exported-module
closure on the Linux builder without building or starting services:

```sh
flock --timeout 300 /private/shared-heavy.lock timeout --kill-after=15 180 nix eval --raw --impure --file platform/windmill-sdk-module-check.nix
```

The check forces the real exported NixOS module with the optional SDK enabled,
asserting its immutable worker-only mount, twenty exact local dependencies and
default-off option. The expanded native test still consumes the original source
and lock and requires actual package import and original roster execution.
