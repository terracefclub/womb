# Terrace service inventory

Snapshot as of 2026-12-18, based on the Womb `2a2b448` release, the
December 17 VM results and the December 18 cloud rehearsal.

## Current service and legacy infrastructure

- **Public website:** WordPress on Kinsta is the current site and migration
  source. Preserve the full database and files, media and provider settings.
  Historical Gravity Forms submissions are outside the import scope.
  [Migration operator steps](owner-runbook.md#part-1-things-only-you-can-provide).
- **Existing Hetzner Womb server:** The inventory records one pre-existing
  server. The old repository declares nginx and Vaultwarden. Its installed
  OS, workloads, data, service health and recoverable backups remain
  unverified. The repo also preserves the Documenso → Windmill → Google
  Sheets and payment-email integration contract. Production endpoints,
  credentials and workflow health need operator verification.
  [Revival](revival.md), [membership roster](membership-roster.md).

## Womb production profiles

| Placement | Service | State and dependencies |
| --- | --- | --- |
| Application host | SvelteKit website, Payload CMS and community pilot | Immutable web/CMS bundles behind nginx. CMS and web require the matching explicit migration. PostgreSQL holds editorial and private community collections. Retain CMS uploads and the lifecycle outbox. Community accounts require approval and directory visibility and mentorship are opt-in. |
| Application host | Keycloak and PostgreSQL 18 | Keycloak supplies per-user OIDC to the website/CMS. PostgreSQL holds the separate CMS and Keycloak databases and roles. Restore the realm, issuer and signing keys. Emergency operator access uses SSH independently of SSO. |
| Independent access relay | Headscale with embedded DERP, behind nginx | Retain the Headscale SQLite database and Noise/DERP keys so peer identity survives replacement. Keep the relay independent of the app host. |
| Application host | Documenso, Windmill and Vaultwarden | The Nix builds, signed in to through Keycloak, each opened by an explicit [release step](production-profile.md#applications). PostgreSQL holds one database per service, documents included. Their inputs are composed in memory from the encrypted secrets. |
| Both hosts | nginx, TLS, encrypted restic backup | TLS can use delivered certificates or ACME. The primary restic target is SFTP (planned Hetzner Storage Box), with an optional S3-compatible second target on the app host. Escrow recovery credentials separately. |

The NixOS profiles cover these roles and have VM evidence. No Womb production
apply, public cutover or restore from a production off-site repository is
recorded. [Production profiles](production-profile.md),
[website host](website-host.md), [identity recovery](identity-recovery.md),
[access relay](access-relay.md), [backups](backups.md).

## Optional services and external dependencies

| Service | Placement and readiness |
| --- | --- |
| Documenso | Pinned Podman service with native PostgreSQL and Keycloak OIDC. The database includes document bytes. Retain protected inputs and optional signing material. Synthetic signing uses an isolated mail sink. Real use still needs a signing certificate and mail delivery. [Documenso host](documenso-host.md) |
| Windmill | Pinned Podman server and one bounded worker with native PostgreSQL and Keycloak OIDC. Retain the database, migration state and protected inputs. The native roster proof uses pinned SDKs with fake Sheets transport. Live Sheets, webhook and payment-email cutover remain open. [Windmill host](windmill-host.md), [membership roster](membership-roster.md) |
| Vaultwarden | Native service with PostgreSQL and Keycloak OIDC. Retain the database, attachment state and protected inputs. The VM restore checks vault decryption with the synthetic user's master password. Establish the current instance's inventory and backups before migration. [Vaultwarden host](vaultwarden-host.md), [revival](revival.md) |
| Home Assistant and Frigate | Planned for the on-premises LAN. Current VM demos use template entities and a synthetic camera. Device and camera inventory, accelerator and storage sizing, device integrations and retention are open. Frigate shutdown diagnostics remain open. [Demos](demos.md), [operator prerequisites](manual-steps.md) |
| K3s | Single-node foundation with a retained-volume probe in rehearsal. The production roles omit K3s. A real workload and coverage for the datastore, token and persistent volumes would justify enabling it. [Production profiles](production-profile.md#decisions-waiting-on-the-owner), [full rehearsal](full-rehearsal.md) |
| Google Workspace/Drive, Stripe and external monitoring | Workspace/Drive is the chosen shared-file platform, with Sheets used by membership workflows. The replacement website's Stripe receiving account remains unconnected. External alerts for service health, certificate expiry, capacity and backup freshness are planned. [Revival](revival.md#service-decisions), [operator prerequisites](manual-steps.md) |

Documenso, Windmill and Vaultwarden are part of the application profile.
[Production demonstration](production-demo.md),
[all-services coverage](full-rehearsal.md#all-services-composition),
[official-to-Nix migration, recovery and rollback](nix-migration-rehearsal.md),
[promotion command](nix-promotion.md).

## What has run

- **Lease 5, November 20:** Temporary Hetzner rehearsal profiles booted from
  disk, then restored synthetic state from an encrypted repository on the
  builder onto a replacement pair. Compute was torn down. The run exercised
  private rehearsal endpoints, with liveness checks for Windmill and Vaultwarden.
  [Lease 5 result](cloud-rehearsal.md#lease-5-result-2026-11-20).
- **December 17 release:** Womb `2a2b448` pins TFC website `d3a7ba3`.
  The evidence records passing synthetic builder recovery, update/rollback,
  native website and HTTPS checks, with zero guests left.
  [December 17 evidence](https://github.com/terracefclub/womb/issues/11#issuecomment-7804293745),
  [release pin](https://github.com/terracefclub/womb/pull/101).
- **December 18 [Lease 8](cloud-rehearsal.md#lease-8-result-2026-12-18)**
  verified installation, signed website migration, two full snapshot reads,
  rollback and teardown on a temporary app host. The single-host plan did
  not perform a fresh cloud restore. [Next replacement test](cloud-rehearsal.md#next-replacement-test).

## Checking service coverage

[Service coverage](../platform/service-coverage.json) records enabled Terrace
modules and configured backup targets, PostgreSQL databases, media, named file
sets and Headscale state. It covers the default production backup targets and
the all-services rehearsal. The check also verifies critical service
definitions, including the individual Home Assistant and Frigate services, and
compares backup roots with the application state they must cover. Update the
inventory when approved service placement or backup policy changes.

```sh
direnv exec . infra/nixos/production-eval-check.py
direnv exec . nix eval --offline --raw --impure --option builders "" --option max-jobs 0 \
  --option allow-import-from-derivation false --file platform/service-coverage-check.nix
```

The commands compare the inventory with evaluated NixOS options. The
all-services VM fixture enforces the same check before running the rehearsal.
The offline fixture also tests that missing roles or datasets, wrong backup
roots, and disabled demo services are rejected. For adoption, timers and
backup age, run the [host health check](production-profile.md#host-health-check).
Application recovery and remote storage integrity need separate proof.

## Operational patterns to reuse

- Run a small set of external probes independently of the application host.
  Start with origin HTTPS, certificate expiry and backup freshness, with an
  operator response for each signal. [Terrace service decisions](revival.md#service-decisions).
- During a replacement drill, retire the original hosts and restore from an
  independent backup. Verify identity continuity and a representative
  application operation before teardown.
  [Terrace replacement drill](full-rehearsal.md#all-services-composition).

## Vulnerability scan and VM test gate

`.github/workflows/services.yml` runs on every pull request (no path filter, so
its checks always report) and on `trunk` pushes that change `platform/`,
`infra/nixos/` or `tools/`: the VM tests that need no private input
(`single-node`, `relay`, `backup`, `demos`, `identity`, `identity-restore` and
the host monitor), the production profile evaluation and the build tool tests.
It scans every deployed service closure and the web vault's npm lockfile on every pull request, on pushes to
`trunk`, weekly and on demand.

A pull request fails only for what it introduces. It scans only the services whose
closure inputs or exception file differ from its base, because an unchanged closure
under the same database cannot differ; a change to the scan tooling, the platform
lock or `platform/security-fixes` scans them all. Inputs are compared by each
service's store path before security rewrites, which evaluates without building.
The scans of `trunk` cover every service. Services that fail are scanned
again at its base with the same database, and a Critical or High finding (or an
exception that no longer matches) that blocks the base too is left to trunk.
Findings are matched by advisory, package and version: a change that brings in
another version of a blocked package needs that version fixed or excepted, even
when the advisory already blocked the old one. Every
day `.github/workflows/trunk-scan.yml` scans `trunk` itself; when it fails, the
run fails and opens or updates the one issue titled "Trunk vulnerability scan is
failing", and a passing run closes it. To exercise that path without a finding,
run `gh workflow run trunk-scan.yml --ref BRANCH -f drill=fail`, then
`fail-changed`, then `pass`: it plants a result and keeps its own issue, titled
"Drill: …", which `pass` closes. A newly published advisory therefore turns
that red until it is fixed or triaged, without blocking unrelated work.

### What the daily scan covers

| Part | Read from | Exceptions |
| --- | --- | --- |
| Every service closure and the web vault's npm lock | built or fetched from the pins | `platform/vulnerability-exceptions/` |
| Documenso and Windmill source images, closure and archive | SBOMs of the last build, cached under `tools/source-image-key`; rebuilt only when that key changes | each recipe's exception file |
| Tooling locks: `infra/cloud/bun.lock` (Pulumi), `bun.lock`, `uv.lock` | `tools/lock-scan.py` | `platform/lock-exceptions/` |
| Website and CMS `bun.lock` at the pinned release revisions | the public website repository | `platform/lock-exceptions/` |
| Windmill workspace script locks (`windmill/**/*.lock`) | `tools/lock-scan.py` | `platform/lock-exceptions/` |
| Windmill's patched `frontend/package-lock.json` and `backend/Cargo.lock` | the recipe's patched source, not compiled | `platform/lock-exceptions/` |

Not covered: the NixOS system closures beyond the listed service roots (kernel,
systemd and the like), the official Documenso and Windmill images that only the
migration rehearsal starts, and Documenso's build-time npm and Cargo locks
beyond what its image holds. To try a change to the scan, dispatch the workflow
on the branch: it then writes the "Drill: …" issue instead of the real one.

`tools/service-closures.nix` names one root per service from the platform lock
and the module recipes, with the
[patched libraries](evidence/exceptions-audit-2026-12-23.md) the modules deploy. `tools/service-scan.py` runs the
[closure audit](closure-sbom-audit.md) on each root and judges it with the
[release gate](closure-sbom-audit.md#release-gate-and-exceptions): every Critical
or High finding needs its own entry in
`platform/vulnerability-exceptions/<service>.json`, with a reason, evidence and
an expiry at most 60 days ahead. An entry that no longer matches fails the scan.
Medium and lower findings, fixable or not, stay in the audit and do not block.

On an x86-64 Linux machine with Nix, from a clean checkout:

```sh
tools/service-scan-ci /absolute/new/private/directory [service...]
# As CI judges a pull request, against a checkout of its base:
tools/service-scan-ci /absolute/new/private/directory --base /path/to/base-checkout
python3 -B tools/test_service_scan.py
```

### Web vault packages

The [web vault](vaultwarden-source-webvault.md) is static JavaScript with no
runtime closure. The `webvault` service fetches its pinned source without
building it, and [`tools/webvault-audit.py`](../tools/webvault-audit.py) scans
the npm packages in `package-lock.json` with the same Grype and database. Its
findings are judged like any other service's, with
`platform/vulnerability-exceptions/webvault.json`, and a pull request rescans it
when the web vault derivation or that file changes. The daily trunk scan covers it
with every other service. It has its own verdict beside the server's
`vaultwarden`, and [promotion evidence](nix-promotion.md#evidence) needs both.

The inventory is every lockfile entry that is not dev-only, plus `webpack`,
`path-browserify`, `process` and `url`, which the bundle carries although they
are listed as dev dependencies.

- It over-counts: the lockfile covers all of the upstream monorepo, so packages
  of the CLI and desktop apps, build tools and binaries for other platforms are
  scanned. A finding in one still needs an exception that says why.
- It under-counts: any other dev dependency whose code reaches the bundle (the
  four were found in the built source maps of 2026.10.1+0; recheck on an
  upgrade), JavaScript copied into the source tree, the Rust crates inside the
  `@bitwarden/sdk-internal` WebAssembly and the licensed fonts and images.
- That recheck can miss some: a package that ships its own source maps appears
  in the bundle's maps under its original paths (such as `../src/index.ts`), not
  under `node_modules`, so compare those paths too.

### Findings by service, 2026-12-22

Critical and High findings at womb `5c46b4e`, from `tools/service-scan-ci` with
the 2026-12-22 Grype database. "Fixable" counts those with a listed fixed
version. None of them was fixed by a change here; each has an exception. Those
for fixes still on their way (OpenSSL 3.5.10, unbound 1.26.3, two glibc 2.44
patches) were dated 2027-01-12; they have since been patched and removed. The website Node runtime row was rescanned on
2026-12-23, after it moved from its own pin to the platform nixpkgs.
Windmill and Documenso are tracked by their own audits. The table is from that
date; [what is left now](vulnerability-exceptions.md) is shorter.

| Service | Packaging | VM test | Critical and High / of those fixable |
| --- | --- | --- | --- |
| Keycloak | nixpkgs package of the upstream release archive | `identity`, `identity-restore` (CI) | 9 / 1 |
| PostgreSQL 18 | nixpkgs, built from source | `identity`, `backup` (CI) | 26 / 10 |
| nginx | nixpkgs | `relay`, `identity` (CI) | 9 / 1 |
| Headscale | local Nix recipe | `relay` (CI) | 8 / 1 |
| restic | nixpkgs | `backup` (CI) | 20 / 10 |
| OpenSSH | nixpkgs | `backup` (CI) | 20 / 10 |
| Tailscale | nixpkgs | no dedicated VM test in CI | 26 / 10 |
| K3s | nixpkgs | `single-node` (CI) | 27 / 10 |
| sops-install-secrets | pinned sops-nix | production proof (builder only) | 8 / 1 |
| Vaultwarden | nixpkgs server and web vault, built from source | functional check (builder); weekly alert proof | 26 / 10 |
| Vaultwarden web vault (2026-12-26) | npm packages bundled into static files | functional check (builder) | 0 / 0 after [the security patch](vaultwarden-source-webvault.md) |
| Home Assistant | nixpkgs | `demos` (CI); no identity-provider login | 36 / 16 |
| Frigate | nixpkgs with local patches | `demos` (CI); no identity-provider login | 46 / 16 |
| nginx for Frigate | local Nix composition | `demos` (CI) | 34 / 15 |
| FFmpeg for Frigate and go2rtc | nixpkgs | `demos` (CI) | 33 / 15 |
| go2rtc | nixpkgs | `demos` (CI) | 0 / 0 |
| Podman | nixpkgs | service checks (builder); weekly Documenso alert proof | 35 / 14 |
| Website Node runtime | nixpkgs, the release the bundles require | website checks (builder) | 18 / 10 |
| Website and CMS applications | prebuilt bundles from the TFC source, not built by Nix | website checks (builder) | [release audit](release-audit.md) |

Open gaps: no upgrade test for Keycloak or Vaultwarden; restoring Home
Assistant and Frigate is covered only by the [full rehearsal](full-rehearsal.md).
