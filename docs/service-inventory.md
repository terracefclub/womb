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
| Both hosts | nginx, TLS, encrypted restic backup | TLS can use delivered certificates or ACME. The primary restic target is SFTP (planned Hetzner Storage Box), with an optional S3-compatible second target on the app host. Escrow recovery credentials separately. |

The NixOS profiles cover these roles and have VM evidence. No Womb production
apply, public cutover or restore from a production off-site repository is
recorded. [Production profiles](production-profile.md),
[website host](website-host.md), [identity recovery](identity-recovery.md),
[access relay](access-relay.md), [backups](backups.md).

## Optional services and external dependencies

| Service | Placement and readiness |
| --- | --- |
| Documenso | Pinned Podman service with native PostgreSQL and Keycloak OIDC. The database includes document bytes. Retain protected inputs and optional signing material. Synthetic signing uses an isolated mail sink. Production still needs approved signing, storage and mail configuration. [Documenso host](documenso-host.md) |
| Windmill | Pinned Podman server and one bounded worker with native PostgreSQL and Keycloak OIDC. Retain the database, migration state and protected inputs. The native roster proof uses pinned SDKs with fake Sheets transport. Live Sheets, webhook and payment-email cutover remain open. [Windmill host](windmill-host.md), [membership roster](membership-roster.md) |
| Vaultwarden | Native service with PostgreSQL and Keycloak OIDC. Retain the database, attachment state and protected inputs. The VM restore checks vault decryption with the synthetic user's master password. Establish the current instance's inventory and backups before migration. [Vaultwarden host](vaultwarden-host.md), [revival](revival.md) |
| Home Assistant and Frigate | Planned for the on-premises LAN. Current VM demos use template entities and a synthetic camera. Device and camera inventory, accelerator and storage sizing, device integrations and retention are open. Frigate shutdown diagnostics remain open. [Demos](demos.md), [operator prerequisites](manual-steps.md) |
| K3s | Single-node foundation with a retained-volume probe in rehearsal. The production roles omit K3s. A real workload and coverage for the datastore, token and persistent volumes would justify enabling it. [Production profiles](production-profile.md#decisions-waiting-on-the-owner), [full rehearsal](full-rehearsal.md) |
| Google Workspace/Drive, Stripe and external monitoring | Workspace/Drive is the chosen shared-file platform, with Sheets used by membership workflows. The replacement website's Stripe receiving account remains unconnected. External alerts for service health, certificate expiry, capacity and backup freshness are planned. [Revival](revival.md#service-decisions), [operator prerequisites](manual-steps.md) |

Documenso, Windmill and Vaultwarden have synthetic replacement-host evidence.
Enable them individually after measuring the combined stack and wiring
production secrets, OIDC, backup ownership and application-level restore checks.
[Production prerequisites](production-profile.md#decisions-waiting-on-the-owner),
[all-services coverage](full-rehearsal.md#all-services-composition),
[official-to-Nix migration, recovery and rollback](nix-migration-rehearsal.md).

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
direnv exec . nix eval --offline --raw --impure --option builders "" --option max-jobs 0 \
  --file infra/nixos/production-eval-check.nix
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

`.github/workflows/services.yml` runs on changes under `platform/`,
`infra/nixos/` and `tools/`: the VM tests that need no private input
(`single-node`, `relay`, `backup`, `demos`, `identity`, `identity-restore` and
the host monitor), the production profile evaluation and the build tool tests.
It scans every deployed service closure weekly and on demand. The scan is not a
pull-request gate until the current findings are cleared. Windmill and Documenso
keep their own source audits.

`tools/service-closures.nix` names one root per service from the platform lock
and the module recipes. `tools/service-scan.py` runs the
[closure audit](closure-sbom-audit.md) on each root and fails on any finding
with a listed fix, and on any Critical or High finding. An exception goes in
`platform/vulnerability-exceptions.json` with exactly `service`, `id`,
`package`, `version`, `reason`, `owner` and `expires` (at most 60 days ahead).
Wildcards are refused and an expired entry stops applying.

On an x86-64 Linux machine with Nix, from a clean checkout:

```sh
tools/service-scan-ci /absolute/new/private/directory [service...]
```

### Findings by service, 2026-12-22

Counts are findings with a listed fix, from `tools/service-scan-ci` with the
2026-12-22 Grype database. They are not triaged and can include false
matches. No exceptions are recorded, so every service except go2rtc currently
fails the scan. Windmill and Documenso are tracked by their own audits.

| Service | Packaging | VM test | Fixable findings: trunk lock / [#192](https://github.com/terracefclub/womb/pull/192) lock |
| --- | --- | --- | --- |
| Keycloak | nixpkgs package of the upstream release archive | `identity`, `identity-restore` (CI) | 17 / 8 |
| PostgreSQL 18 | nixpkgs, built from source | `identity`, `backup` (CI) | 96 / 22 |
| nginx | nixpkgs | `relay`, `identity` (CI) | 38 / 7 |
| Headscale | local Nix recipe | `relay` (CI) | 7 / 7 |
| restic | nixpkgs | `backup` (CI) | 24 / 22 |
| OpenSSH | nixpkgs | `backup` (CI) | 23 / 22 |
| Tailscale | nixpkgs | no dedicated VM test in CI | 44 / 22 |
| K3s | nixpkgs | `single-node` (CI) | 55 / 22 |
| sops-install-secrets | pinned sops-nix | production proof (builder only) | 7 / 7 |
| Vaultwarden | nixpkgs server and web vault, built from source | functional check (builder); weekly alert proof | 44 / 22 |
| Home Assistant | nixpkgs | `demos` (CI); no identity-provider login | 73 / 49 |
| Frigate | nixpkgs with local patches | `demos` (CI); no identity-provider login | 106 / 56 |
| nginx for Frigate | local Nix composition | `demos` (CI) | 75 / 35 |
| FFmpeg for Frigate and go2rtc | nixpkgs | `demos` (CI) | 44 / 35 |
| go2rtc | nixpkgs | `demos` (CI) | 0 / 0 |
| Podman | nixpkgs | service checks (builder); weekly Documenso alert proof | 88 / 34 |
| Website Node runtime | nixpkgs, held at the release the bundles require | website checks (builder) | 35 / 35 |
| Website and CMS applications | prebuilt bundles from the TFC source, not built by Nix | website checks (builder) | [release audit](release-audit.md) |

Open gaps: no upgrade test for Keycloak or Vaultwarden; restoring Home
Assistant and Frigate is covered only by the [full rehearsal](full-rehearsal.md);
the static web vault has no runtime closure, so its JavaScript is not scanned.
