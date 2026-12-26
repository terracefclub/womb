# Isolated Documenso source candidate

The Linux amd64 candidate builds Documenso 2.21.1 from the public
[release commit](https://github.com/documenso/documenso/tree/8707e33c124e4b1a68dde92d5e05178c9aabd0be).
It uses the exact-version [Nixpkgs recipe at the candidate pin](https://github.com/NixOS/nixpkgs/blob/85ad338343c310af7152290c75b502628792a125/pkgs/by-name/do/documenso/package.nix),
with a distinct application derivation, the pinned workspace npm cache and
pinned Prisma engines. It removes the two npm binaries for Sharp and
libvips and compiles the Sharp addon against Nixpkgs libvips using
hash-pinned node-addon-api headers. The existing [host runtime](documenso-host.md)
continues to use its published image.

## Dependency updates

The scoped package set pins [Nixpkgs staging-next at 85ad338](https://github.com/NixOS/nixpkgs/commit/85ad338343c310af7152290c75b502628792a125).
It supplies Node 26.15.1, the matching slim runtime, and OpenSSL 3.5.10.
Both the application and the Prisma engines remain at the original versions.
Re-evaluate this isolated pin when the normal platform channel carries the fixes.

Checked on 2026-12-22: nixos-unstable was `23bf3288` (2026-12-16), older than
this pin, with glibc 2.44-79 and Node 26.15.0, so moving to it would be a
downgrade. `master`, `staging` and `staging-next` carried the same SQLite
3.54.1 and no newer glibc patch series.

SQLite is the one package ahead of nixpkgs. Its
[command-line shell flaw, CVE-2026-119586](https://www.vulncheck.com/advisories/sqlite-cli-through-3.54.1-command-injection-via-recover-output),
covers releases through 3.54.1. The overlay builds 3.55.0 for the four runtime
consumers (Documenso, Node, OpenSlide and the Prisma engines). Drop it when the pin
reaches 3.55.0.

The [graphics overlay](../platform/documenso/source/graphics.nix) pins
[15.2.0](https://github.com/harfbuzz/harfbuzz/releases/tag/15.2.0) for the
Documenso graph only. Rebuilding its consumers preserves each library's
provenance in the closure inventory. The fixes for
[CVE-2026-113679](https://github.com/harfbuzz/harfbuzz/commit/5e821de8256d01780566b5c8ab7886fae4c93da8)
and [CVE-2026-113680](https://github.com/harfbuzz/harfbuzz/commit/a71aa86c2bac114fafb6b47f8da02024ecb44fa6)
concern the optional Wasm shaper. The scanner matched the old version
without determining whether that feature was enabled. Remove the overlay
for HarfBuzz once the package set supplies a fixed release.

Sharp uses native JPEG, WebP, PNG and SVG support for [branding](https://github.com/documenso/documenso/blob/8707e33c124e4b1a68dde92d5e05178c9aabd0be/packages/lib/constants/branding.ts#L21),
avatars and previews. The overlay omits the optional FITS, ImageMagick and
Poppler loaders. This removes a direct path to CFITSIO 4.7.0, which predates
the [fixes for CVE-2026-111124 and CVE-2026-111125](https://heasarc.gsfc.nasa.gov/FTP/software/fitsio/c/docs/changes.txt).
Documenso uses its [PDF.js and Skia pipeline](https://github.com/documenso/documenso/blob/8707e33c124e4b1a68dde92d5e05178c9aabd0be/packages/lib/server-only/ai/pdf-to-images.ts)
for PDF pages. Check the actual signing workflow below after changing loaders.

### Prisma engines

Keep the CLI and engines on 6.19.3 and the upstream npm client on 6.19.0. Apply the
[Cargo lock changes](../platform/documenso/source/prisma-rust-security.patch)
after the Nixpkgs metrics patch in both the vendor fetch and engine build.
The lock refreshes OpenSSL, Rustls and its webpki verifier, ring, bytes,
keccak, rand, serde_with and time. The [MongoDB driver update](../platform/documenso/source/prisma-mongodb-hickory-security.patch)
selects 3.9.1 within Prisma's existing range and moves both Hickory packages
to 0.26.4. The [Borsh update](../platform/documenso/source/prisma-borsh-fix.patch)
pins 0.10.4. The [Lexical update](../platform/documenso/source/prisma-lexical.patch)
moves both MySQL dependencies to Lexical 7.0.5 with lexical-core 1.0.6.
The two vendor manifest patches change just their Lexical requirements.
Keep both MySQL and MongoDB adapters in the engine build. Inspect the `cargoDeps` output when
regenerating the fixed-output hash.

The [pinned CUID manifest](https://github.com/prisma/cuid-rust/blob/dc68c4f47a3dbcd511f605135ac7c948775a3ab9/crates/cuid1/Cargo.toml)
declares an unused base36 dependency. The implementation already calls
[cuid-util](https://github.com/prisma/cuid-rust/blob/dc68c4f47a3dbcd511f605135ac7c948775a3ab9/crates/cuid1/src/text.rs).
Remove the unused dependency from its normalized vendor manifest and
the lockfile. This drops base-x, base36, [failure](https://rustsec.org/advisories/RUSTSEC-2020-0036.html),
failure_derive and synstructure 0.12.6. Keep the newer synstructure and Tokio's
backtrace. Check the final engine inventory and create real synthetic accounts
in the functional guest to exercise ID generation.

The engines depend on Prisma's [PgBouncer fork](https://github.com/prisma/rust-postgres/tree/278641fa1a08b7e7d35841342ab4426c5b063d9a).
Replacing the registry version would leave that source unchanged.
Apply the upstream [SCRAM limit](https://github.com/rust-postgres/rust-postgres/commit/d40097a36a85068ea50a3afbf0ce154ba439e7f0),
[hstore bounds](https://github.com/rust-postgres/rust-postgres/commit/a7cf84b5c46431cbca9d8ff50508c23f446efa7d)
and [row validation](https://github.com/rust-postgres/rust-postgres/commit/7a00ffa9ad4d951ec0a4564b52f1780fa9d353c1)
to the writable, sandbox-local vendor copy before compilation. Each patch
requires exactly one matching vendor crate and applies without fuzz. Keep
the original crate versions in the inventory and review residual version
matches separately. Remove these patches when the fork includes the fixes.

The separate [postgresCheck](../platform/documenso/source/postgres-check.nix)
uses copies of those same patched crates. It builds their default runtime
features offline without a running database. Eight tests cover SCRAM at and
above the limit, valid and truncated hstore data, and regular and simple rows
with matching, missing or excess fields. The check fails if any test is skipped.

### JavaScript dependencies

The [workspace and lock patch](../platform/documenso/source/npm-security.patch)
follows the pinned Nixpkgs patches. The
[compatibility and lock patch](../platform/documenso/source/npm-compat-security.patch)
applies next. The npm cache and the application apply the same lock changes.
Rebuild the cache hash whenever the lock changes.
On Node 26, the Prisma generator needs the [current directory removal API](https://nodejs.org/api/fs.html#fsrmdirsyncpath-options).
The build replaces its obsolete recursive call and checks that stale output
is removed, missing output is harmless and files and symlinks are refused.

The [parser and HTTP client patch](../platform/documenso/source/npm-parser-axios-security.patch)
applies last. It moves axios to 1.22.0, and htmlparser2 to 12.0.0 so that
domutils resolves to 4.1.2. domutils has no fixed 3.x release, and
html-to-text 10.0.1 still asks for htmlparser2 10.

The compatibility patch updates Hono's Node adapter, React Email, and Satori.
It sets the share preview's box sizing and heading margin explicitly for the
updated Satori renderer. Google GAX retains its existing SDK major and resolves
Rimraf 6.1.4 with Glob 14.0.9. The OpenAPI adapter uses the named `merge`
export in ts-deepmerge 8.0.0 through a patch-package postinstall patch. A
synthetic OpenAPI schema check verified required fields, defaults, and length
constraints after that change. The Glob and Rimraf smoke check matched and
removed a temporary fixture directory, and the fflate check round-tripped a
synthetic ZIP archive.

The [queue patch](../platform/documenso/source/npm-bullmq.patch) applies after it.
It moves BullMQ from 5.76.7 to 6.7.15, which takes cron-parser 5, and the queue
dashboard from 6.20.6 to 9.14.0, the first line that reads BullMQ 6 queues.
Terrace runs the local job provider, not BullMQ. The contract still drives the
packaged queue against a local Valkey server: a job scheduler, a triggered job
and the dashboard's queue and server pages. The source functional VM check moves
the guest clock past a quarter hour and requires a completed cron job from the
local provider.

The [MailChannels patch](../platform/documenso/source/mailchannels.patch)
updates the adapter for Nodemailer 10. The offline contract exercises the
packaged adapter with synthetic sender, recipient, copy and reply addresses.
It checks the accepted envelope, missing recipients, provider refusal and
invalid JSON. HTTP responses are local fixtures. No mail is delivered.

Recheck the actual archive and closure against the same scanner database
after each change. Compare both sets of receipts with the
[offline comparison tool](closure-sbom-audit.md). Keep the promotion gate
closed on any remaining Critical or High findings.

## Build and check on Linux

Run from a clean checkout on the configured Linux builder.

```sh
direnv allow .
recipe=platform/documenso/source
direnv exec . nix build -j 1 --cores 4 --impure --no-link --print-out-paths --file "$recipe" beforeRewriteRoot
direnv exec . nix build -j 1 --cores 4 --impure --no-link --print-out-paths --file "$recipe" postgresCheck contract image runtimeRoot
```

The `contract` output contains `receipt.json`. The check verifies the
generated server and browser entry paths, the migration CLI's help and
schema paths, and loads the native bcrypt, Skia, Sharp, AWS CRT and Prisma
modules. It round-trips JPEG and WebP to PNG, rasterizes SVG, and checks that
Sharp cannot read FITS, Magick or PDF. It confirms that the runtime contains
just the reviewed glibc, includes HarfBuzz 15.2.0 and excludes the extra image
loaders and their curl, libssh2 and Kerberos dependencies. It renders an SVG card
with the packaged Inter font and checks that the OpenAPI adapter preserves a
required string, its constraint and example. It resolves the
signing API and requires the real built server
entry to reach the expected port 3000 listen call. The check intercepts
that call before opening a listener. Use the normal Linux Nix sandbox.
The startup fixture supplies only public dummy values and no database,
issuer, mail transport or signing credentials.

The fixed-output `npmDeps` attribute supports build diagnosis. The `app` output contains the production dependency tree.
It starts with the installed Remix workspace and root runtime dependencies
and follows npm's resolver from the pinned Node package. This skips
development dependencies, unrelated workspaces and optional Next.js and
tsx peer integrations. The offline build already applied patch-package.
As in the [release Dockerfile](https://github.com/documenso/documenso/blob/8707e33c124e4b1a68dde92d5e05178c9aabd0be/docker/Dockerfile),
the email preview CLI and esbuild are unnecessary at runtime. Reassess
these exclusions after every upgrade and check the new image independently.
The candidate also uses the matching slim Node runtime for CLI
shebangs. References to the full application builder output or bundled
Node package manager fail the build. The Docker archive output is
`terrace/documenso-source:2.21.1`. It exposes the candidate at `/app`
with working directory `/app/apps/remix` and UID/GID 1001. The image
entry runs Node on `build/server/main.js`. The migration CLI remains
at `/app/node_modules/prisma/build/index.js` and its schema and migrations
remain under `/app/packages/prisma`. Apply migrations through a separate
offline invocation before startup, with the PostgreSQL socket and
protected runtime environment supplied by the operator. The app layout
also preserves the module paths used by the existing bootstrap and
signing helper.

## Provenance and acceptance

The Nixpkgs recipe imports a hash-pinned glibc Skia Canvas **prebuilt native
addon** from the [Documenso Skia release](https://github.com/documenso/skia-canvas/releases/tag/v3.0.8-documenso.3).
The npm tree can also contain native binary packages, including the
bcrypt binding and AWS CRT. Inventory the actual image files and
[Nix runtime closure](closure-sbom-audit.md) using both `runtimeRoot` and `beforeRewriteRoot` before
treating this as source-complete. Prisma’s engine
paths use the pinned Nix derivation. Keep the upstream licensing notices
and review the separate Enterprise directory before publishing the image.

## Functional VM check

Run the source candidate through the existing Documenso functional scenario on
the amd64 Linux builder. From the repository root, pass the same TFC checkout
and shared lock used for the existing Documenso functional check.

```sh
(cd platform && BUILD_LOCK=/absolute/shared/build.lock ./run-check \
  --impure --file documenso-source-functional-check.nix \
  --argstr tfcSource /absolute/path/to/tfc)
```

The VM checks that Podman loaded and ran the image config from the exact
candidate archive. Migration and bootstrap markers use the `nix:`-prefixed
archive store path as their test identity. The scenario reuses the existing
migration, Keycloak OIDC, account bootstrap, closed signup, and browser
signing phases. After the synthetic recipient signs, the marked guest stops
the writers and the identity readiness timer. It checks for other clients,
dumps the dedicated PostgreSQL database under a private temporary directory,
and preserves the original database under another name. It restores to the
normal name with a different database OID. The test verifies the database
owner and access policy, users, migration records, completed envelope,
readiness timer and probe. The browser downloads the document again,
verifies the signature and checks the encrypted account recovery data.
The database copies disappear with the guest.

Run the refusal tests without any VM, credentials or database.

```sh
direnv exec . python3 -B tests/platform/test_documenso_source_restore.py -v
```

The module's default runtime is `upstream`, the pinned published image, which
the official-image check uses. `terrace.documenso.runtime = "source"` selects
this build, as the [production profile](production-profile.md#applications) does. The recipe evaluates under pure
flake evaluation, including its temporary libc substitution (import from
derivation must stay enabled). The `documenso-*-check.nix` files still need
`--impure` because they load the platform flake by path.

## Upgrade and rollback check

Run from the repository root on the amd64 Linux builder.

```sh
(cd platform && BUILD_LOCK=/absolute/shared/build.lock \
  CHECK_TIMEOUT=14400 CHECK_BUILD_TIMEOUT=10800 ./run-check \
  --impure --file documenso-upgrade-check.nix \
  --argstr tfcSource /absolute/path/to/tfc)
```

The VM starts on the previous published release,
[2.21.0](../platform/documenso/image-previous.json), and runs the functional
scenario, including signing and offboarding. It takes an encrypted backup to a
separate SFTP guest, switches to the 2.21.1 source runtime, and runs the
explicit migration and bootstrap units. The migration adds the `EmbedSignature`
table. It then signs in again, verifies the signed document and repeats the
offboarded account's OIDC denial. To roll back it restores the pre-upgrade copy
from the SFTP guest with `terrace-backup-restore`, loads that dump into a fresh
database, switches back to 2.21.0, and repeats the sign-in, signature and
denial checks against the old schema. All data is synthetic. The
[migration rehearsal](nix-migration-rehearsal.md) covers the switch from the
published 2.21.1 image to the source image, with no schema change, and back.

## Security review before promotion

Scan both the archive and the closure and retain both reports, including
matches for dependencies that may be unreachable. Compare revisions
with the same offline advisory database and scanner. Check actual package
provenance against the advisory before choosing an update.

### Candidate comparison on 2026-12-21

The previous archive (SHA-256 prefix `18b6ca2bf1bc`) and this candidate
(`0946660c3f66`) used the same scanner tools and December 20 Grype database
(`62f8dda9990b`). Each row counts distinct package, version and advisory
matches within one scan. The two scopes overlap.

| Scope | Fixable before | Fixable after | Critical after, all | High after, all |
| --- | ---: | ---: | ---: | ---: |
| Image archive | 97 | 6 | 1 | 3 |
| Nix closure | 26 | 9 | 1 | 8 |

The archive comparison removed 107 matches and added none. Four of the
six remaining fixable matches cover the Zod and PostgreSQL backports.
The other two concern the identities of telemetry and ada. The closure
comparison removed 60 matches and added 27. All 27 are the same glibc
advisories indexed under a new package version. The nine fixable matches
cover glibc (seven), ada and GCC. Both scans still fail the release gate.
No scanner exclusions or advisory overrides were applied.

- The lock selects cross-spawn 7.1.1. The Windows batch processing advisory
  lists 7.1.0 as the first fixed 7.x release. Confirm the archive inventory
  reflects the updated lock. [GHSA-ghv9-86vm-4v8m](https://github.com/advisories/GHSA-ghv9-86vm-4v8m)
- Zod 3.25.76 remains in the Remix graph. The fixed 4.6.6 release changes
  the v4 implementation. Its `zod/v3` export does not include that fix.
  Documenso 2.23.1 still uses v3, and the Inngest and Plain SDK dependency
  declarations still require it. Moving the docs workspace's separate Zod
  copy to 4.6.7 leaves the runtime High open. [GHSA-mrhx-c7xc-m3w5](https://github.com/advisories/GHSA-mrhx-c7xc-m3w5)
  [Upstream fix](https://github.com/colinhacks/zod/commit/a0ebf970f2d752e5f58527cd2942ff48be4f46bd)
  [Upstream v3 backport](https://github.com/colinhacks/zod/pull/6696)
  fixes bounded arrays and sets. The [local patch](../platform/documenso/source/npm-zod-v3-bounds.patch)
  applies its early exits to the source and both JavaScript builds. Once a
  collection exceeds its upper bound, parsing stops before visiting elements
  or running outer refinements. Nested diagnostics can therefore differ.
  The runtime contract runs [eight regression checks](../platform/documenso/source/checks/test_documenso_zod_bounds.cjs)
  against the actual packaged modules. Unbounded inputs still require caller
  limits. The package keeps its original version and scanner finding.
- [CVE-2024-9410](https://www.cve.org/CVERecord?id=CVE-2024-9410) concerns
  the Ada.cx Sentry configuration. The [pinned ada recipe](https://github.com/NixOS/nixpkgs/blob/85ad338343c310af7152290c75b502628792a125/pkgs/by-name/ad/ada/package.nix)
  packages the unrelated ada-url parser 4.1.1.
- [CVE-2023-5341](https://www.cve.org/CVERecord?id=CVE-2023-5341) concerns
  the previous closure’s optional ImageMagick BMP decoder. [Release 7.1.2-38 includes the fix](https://github.com/ImageMagick/ImageMagick/compare/aa673b2e4defc7cad5bec16c4fc8324f71e531f1...7.1.2-38).
  Check the full release suffix when assessing matches against 7.1.2.
- [GHSA-hpcx-3pw8-g3j2](https://github.com/advisories/GHSA-hpcx-3pw8-g3j2)
  identifies the registry crate telemetry. The Prisma 6.19.3 engine
  workspace contains a [local package with that name](https://github.com/prisma/prisma-engines/blob/6.19.3/libs/telemetry/Cargo.toml).
  Only one telemetry entry appears in the patched [lockfile](https://github.com/prisma/prisma-engines/blob/6.19.3/Cargo.lock).
  It has no registry source or checksum. The scanner finds this name in the
  query engine, its Node library and the schema engine. Do not substitute
  a crates.io package for this local module.
- [CVE-2023-4039](https://gcc.gnu.org/pipermail/gcc-patches/2023-September/630073.html)
  affects the AArch64 code generator. This image targets x86_64 Linux.
- The [pinned libssh2 recipe](https://github.com/NixOS/nixpkgs/blob/85ad338343c310af7152290c75b502628792a125/pkgs/by-name/li/libssh2/package.nix)
  backports all ten matches on 1.11.1 in the earlier closure, including
  CVE-2026-7598.

### glibc provenance

Grype reports seven fixable CPE matches on glibc 2.44-94. GNU 2.44 includes
[the fix for CVE-2026-6791](https://sourceware.org/git/?p=glibc.git;a=blob;f=advisories/GLIBC-SA-2026-0013).
The [pinned stable patch](https://github.com/NixOS/nixpkgs/blob/85ad338343c310af7152290c75b502628792a125/pkgs/development/libraries/glibc/2.44-master.patch)
includes the remaining fixes. Verify its SHA-256
`020778c8bca9ffac71ceecb5d6ec1436ce712557489f7fe6c1320f3876237338`
before relying on this mapping.

| Findings | Stable commit |
| --- | --- |
| CVE-2026-18374 | `0b4e41fc51e6` |
| [CVE-2026-86805](https://security-tracker.debian.org/tracker/CVE-2026-86805) and [CVE-2026-95818](https://security-tracker.debian.org/tracker/CVE-2026-95818) | `6b48c0b29c35` |
| CVE-2026-89092 | `c90398e00571` |
| CVE-2026-97399 | `34106fee698c` |
| CVE-2026-84243 | `438677ef4985` |

The [shared backport](../platform/glibc-244.nix) applies the [109-commit stable series](https://github.com/NixOS/nixpkgs/blob/d80fb7ed7a1846797248a23168a35dc472b31089/pkgs/development/libraries/glibc/2.44-master.patch).
It preserves those 94 commits and adds fixes for [CVE-2026-146838](https://gitlab.com/gnutools/glibc/-/blob/master/advisories/GLIBC-SA-2026-0036),
[CVE-2026-136270](https://gitlab.com/gnutools/glibc/-/blob/master/advisories/GLIBC-SA-2026-0033)
and [CVE-2026-146837](https://gitlab.com/gnutools/glibc/-/commit/cea36da5af2b359541efc2401dc256b8458af2ef).
The temporary Nix runtime substitution keeps the original store name
for equal-length replacements. Identify it by the exact `libc` output.
Build with import from derivation enabled. Pass `--before-rewrite-root`
and `--closure` to the [dual inventory check](closure-sbom-audit.md#scanning-a-temporary-libc-rewrite).
Use the rewritten image for the VM. Remove the substitution on a full
package set update that includes these commits.

### Workspace audit

On 2026-12-21, `npm audit --omit=dev --package-lock-only` reported zero
Critical, three High, zero Moderate, and two Low package entries in the
patched workspace lock. The High entries are the Zod advisory and its Inngest
and Plain SDK dependents. The Low entries are KaTeX and its Mermaid dependent
in the docs workspace. Tracing the Remix graph from that lock with npm's
resolver selected Zod 3.25.76 and omitted Mermaid and KaTeX. The build must
still verify the installed graph and scan the resulting archive and closure.

## Release gate exceptions

[exceptions.json](../platform/documenso/source/exceptions.json) is read by the
[release gate](closure-sbom-audit.md#release-gate-and-exceptions). Entries
expire on 2027-02-05. Renew one only after repeating its check on a fresh build.

```sh
direnv exec . python3 tools/closure-release-gate.py \
  --audit "$private/documenso-audit" \
  --exceptions platform/documenso/source/exceptions.json
```

Checks made on 2026-12-22 against the Grype database built that day:

| Finding | Check |
| --- | --- |
| glibc backports | The applied patch contains the named fixes: bug 34510, bug 17142, `OUTPUT_CHARSET` for CVE-2026-136270, bug 35137 and bug 35092 |
| CVE-2026-0861 | GLIBC-SA-2026-0001 gives 2.43 as the fixed release |
| CVE-2019-1010022 and 1010023 | Both NVD entries record that upstream does not treat them as security bugs |
| telemetry | `libs/telemetry` exists in the pinned engine source, its lock entry has no source, and the vendor directory has no such crate |
| postgres-protocol and Zod | `postgresCheck` and the runtime `contract` run the backport tests |

PapaParse is updated to 5.7.1, which clears its finding. BullMQ is updated to
6.7.15, which clears the cron-parser 4.9.0 finding (see below). Three lower
findings stay without an entry because the gate covers Critical and High only:
the PostgreSQL row and hstore advisories, which are backported as above; GCC on
AArch64; and the Ada.cx entry matched against the unrelated `ada` parser.
