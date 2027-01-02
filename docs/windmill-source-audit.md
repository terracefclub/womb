# Windmill candidate source audit

This is a standalone migration candidate. The service definition continues to use
the pinned upstream image. The unmodified public v1.917.0 implementation in
`backend/windmill-api/src/oauth2_oss.rs` constructs empty provider lists. The
package adds Terrace's AGPL Keycloak sign-in handler, enabled by explicit
server configuration in the [source Keycloak integration check](windmill-host.md#source-built-keycloak-integration-check).
It also adds the account creation and password rotation handlers that
[first install](windmill-host.md#first-install-bindings-and-sign-in-audit-for-the-source-build) needs.
The separate upgrade check leaves that configuration unset and requires an empty
provider list after both migration and a fresh restore. It requests the login and
callback routes without a session and requires empty 404s without redirects
or cookies. These routes stay unregistered unless an issuer was set at startup.
Run both checks against
the same candidate image. Preserve their receipts separately from the package
inventory and vulnerability scan.

## Verification on 2026-12-21

The [configured Keycloak guest](windmill-host.md#source-built-keycloak-integration-check)
and the [unconfigured upgrade guest](windmill-host.md#optional-source-image-migration-and-rollback-proof)
passed on archive `46f625f8bf2d` in 1,170 and 704 seconds respectively.
The second guest exercised new Bash and Python jobs on each side of the
restore and checked the original data again after rollback.

All four Trivy dependency scans completed with no Critical or High findings.
The compiled binary matched 719 packages and retained one Medium and one
Low advisory. The image check verified the binary, wrapper and 53 runtime
paths. A separate Grype comparison with the previous archive `6e23bd8b3273`
using the same December 20 database found no added or removed matches.
The archive retained one High and no Critical findings. The closure
retained eight High and one Critical. The [glibc](documenso-source.md#glibc-provenance)
and SQLite package versions require source review. Preserve these findings
and the published runtime pin.

### Release gate on 2026-12-23

Archive `7b15e23fe234` was scanned with the December 22 Grype database and the
December 23 Trivy database. The Trivy source, ELF and image checks passed. Trivy
found no Critical or High in any source inventory. In Grype, the archive had one High finding
and the closure had one Critical and eight High. The
[raw scan output](evidence/windmill-audit-2026-12-23.tar.xz) has the builder's home
directory replaced with `/home/builder`, so report digests recorded inside it
do not match the four edited files.
Source review of the nine distinct advisories found six already fixed in the
shipped glibc. The SQLite advisory affects its command-line shell, which is not
shipped. The other two are old glibc reports that its maintainers do not treat
as security bugs. Each has an entry with evidence and an expiry in
[the Windmill exceptions](../platform/windmill/source/vulnerability-exceptions.json).
The [release gate](closure-sbom-audit.md#release-gate-and-exceptions) passed with
no uncovered or unused entry. Run it again for each release build:

```sh
direnv exec . python3 tools/closure-release-gate.py --audit "$private/new-closure-audit" \
  --exceptions platform/windmill/source/vulnerability-exceptions.json
```

The gate covers Critical and High only. These Medium, Low and Negligible
findings remain, checked on 2026-12-24:

| Where | Finding | Why it stays |
| --- | --- | --- |
| Image | Python 3.12.16 | Listed fixes are only in 3.13 or later, and a newer runtime cannot run scripts locked to 3.12 (below). |
| Image | `rsa` 0.9.10 in the bundled `uv` ([RUSTSEC-2023-0071](https://rustsec.org/advisories/RUSTSEC-2023-0071.html)) | `uv`, including its main branch, gets it through `reqsign` crates. Replacing it means forking those. Windmill itself uses 0.10.0. |
| Image | `magic-crypt` 3.1.13 ([RUSTSEC-2024-0430](https://rustsec.org/advisories/RUSTSEC-2024-0430.html)) | The advisory names no patched release ([issue](https://github.com/magiclen/rust-magiccrypt/issues/17)). Windmill's stored encrypted values depend on this crate. |
| Image | SQLite [CVE-2026-152923](https://nvd.nist.gov/vuln/detail/CVE-2026-152923) | No fixed release. |
| Image | `flock` 0.4.0 | Reports match by name; the first fixed version listed, 3.0.0.4112, belongs to another product. |
| Closure | glibc 2.44-79 | Five list a fix in 2.45 and one in 2.44; the rest list none, including old reports upstream does not treat as security bugs. Not reviewed one by one. |
| Closure | GCC 16.2.0 CVE-2023-4039 | AArch64 only, and the listed fix predates this release. |
| Cargo lock only | `jsonwebtoken` 9.3.1, `opentelemetry_sdk` 0.30.0, `thrift` 0.17.0, `lru` 0.12.5, `rand` 0.7.3, `rsa` 0.9.10 | These versions are not in the compiled binary's crate list. |
| Editor parser lock | `rsa`, `lru`, `magic-crypt` | Separate WebAssembly lock; not checked against the compiled modules. |
| Frontend | `quill` 2.0.3 ([GHSA-v3m3-f69x-jf25](https://github.com/advisories/GHSA-v3m3-f69x-jf25)) | 2.0.3 is the latest release and the advisory lists no fix. |
| Code generator | `@hey-api/openapi-ts` 0.43.2 | Build time only. 0.97.3 rejects `--useOptions` and, run on this API description, emits flat functions with no `Service` classes. The frontend calls those classes throughout. |

### Why the image stays on Python 3.12

A move to CPython 3.13.18 was built and tried on 2026-12-24. A scan showed that
it would clear a net 4 Medium findings, with no change to Critical or High. The
VM upgrade check then failed: a saved script whose lock says `# py: 3.12` asks
`uv` for a 3.12 interpreter, `PYTHON_PATH` does not answer that request, and the
job ends with `Python is managed through the NixOS system configuration`.
Scripts locked on the official image by an instance set to 3.12 carry that line,
so they would stop working after migration until locked again. The runtime stays on 3.12. Moving
it needs a plan to relock existing scripts and their wheels, and a change to the
nixpkgs Windmill patches, which name 3.12.

### `thrift` in the Cargo lock

The lock scan reads all of `backend/Cargo.lock`. `thrift` 0.17.0 is there only for
`parquet` 55.2.0, which `datafusion` 47 needs, and no feature Terrace builds pulls
in either. The [exceptions](../platform/lock-exceptions/windmill-backend-lock.json)
rest on this; repeat it before renewing them. On the builder, in a writable copy of
the recipe's `src` with its `cargoDeps` configured as the offline Cargo source (and
the `rsa` line removed from `sqlx-mysql`, as the recipe does):

```sh
features=$(printf 'windmill/%s,' http_trigger oauth2 openidconnect postgres_trigger \
  python quickjs run_inline sqlx static_frontend zip)
cargo tree --offline --locked -p windmill --features "${features%,}" \
  --target x86_64-unknown-linux-gnu -e normal,build -i thrift@0.17.0
```

On 2027-01-01 Cargo answered that the specification did not match any packages, as
it did for `parquet@55.2.0`.

## Build the candidate

Run in the shared build queue on x86-64 Linux. Start with a clean Womb
checkout, the normal repository shell and a private scratch directory.
Use the pinned scanner and database preparation in [release audit](release-audit.md).
Use one build at a time. Keep temporary GC roots until all audits and
guest checks finish. Set `WINDMILL_ROOTS_PARENT` to a private directory
on the builder and keep the printed root directory with your receipts
until cleanup.

```sh
set -eu
umask 077
recipe=platform/windmill/source
roots=$(mktemp -d "${WINDMILL_ROOTS_PARENT:?}/windmill-roots.XXXXXXXX")
printf '%s\n' "$roots"
candidate_output() {
  timeout --kill-after=45 5000 nix build --builders "" --option post-build-hook "" \
    --impure --out-link "$roots/$1" --print-out-paths -j 1 --cores 4 -f "$recipe" "$1"
}
WINDMILL_NIX_SOURCE=$(candidate_output src)
wasm=$(candidate_output wasm)
candidate_output unpatched >/dev/null
image=$(candidate_output image)
app=$(candidate_output app)
runtime=$(candidate_output runtimeRoot)
before=$(candidate_output beforeRewriteRoot)
candidate_output extractor >/dev/null
```

After the final check, remove only the symlinks created in `$roots`
and its empty directory. Leave the private audit reports outside it.

The recipe pins the public source archive, Cargo dependencies, seven patched
Deno crates, a patched `openidconnect`, npm dependencies and a separate build-time OpenAPI generator.
The SvelteKit 3 build keeps both path validators and runs the client-only
bundle checks against Vite's client environment. The Rust build selects
the Terrace workflow features, scopes them to the Windmill package, uses
an offline lock and embeds Cargo metadata. The pinned cargo-auditable
override passes package-qualified features to its nested metadata query
when compiling Windmill. Otherwise Cargo applies OAuth and SQLx options to
unrelated workspace members. The override leaves rustc arguments intact. Nix assembles the application,
its runtime and non-root UID 44123 into a Docker archive. The candidate
does not include the separately distributed raw-app editor, Native TypeScript
via Deno/V8, or the full upstream connector set.

Use `$runtime` as the root for closure inventory and `$image` for the
[offline Grype archive scan](closure-sbom-audit.md). The runtime root links every declared image input, including
the command-line tools and certificate bundle. The app closure alone omits
some of these paths. The extra link directory is an inventory aid and is
absent from the candidate image. Build both outputs before running the
archive checker. It requires the set of Nix store objects in the image to
equal the runtime closure minus the link directory. The receipt includes
the count and a SHA-256 over sorted store paths, each followed by LF.

The candidate takes the glibc 2.44 stable branch through backport 109.
Only the [hash-pinned patch file](https://github.com/NixOS/nixpkgs/blob/d80fb7ed7a1846797248a23168a35dc472b31089/pkgs/development/libraries/glibc/2.44-master.patch)
comes from [staging PR 605053](https://github.com/NixOS/nixpkgs/pull/605053).
The patch replaces the earlier 79-commit series and includes the
[December advisories](https://www.openwall.com/lists/oss-security/2026/12/08/8).
For CVE-2026-146838 look for the cherry-pick of `622b721b` in the
CP1255 and CP1258 locale definitions.

This is a temporary runtime substitution with Nixpkgs
[`replaceDependencies`](https://github.com/NixOS/nixpkgs/blob/23bf3288d87fd6d46b0f2ef6e7050b770839f5d6/pkgs/build-support/replace-dependencies.nix).
Nix builds the patched library from source and rewrites references in
the existing source builds. This requires import from derivation, so
build the image before offline evaluation. Run both audits in the
same builder slot. Nix may have to recreate reference graphs if local
garbage collection removed them between steps. The store name stays
`glibc-2.44-79` for length-preserving substitution. Verify the exact
store path against `libc` in the recipe and require just that copy in
the final runtime. Retain all version-based findings. Rebuild normally
and remove this substitution when the platform pin carries the fixes.

For the [closure scan](closure-sbom-audit.md), pass both
`--closure "$runtime"` and `--before-rewrite-root "$before"`. These two
outputs use the same command list, source, input package set and release.
The pre-rewrite link farm supplies package identities lost when Nix rewrites
store references. Its image is never selected for the guest. A scan with
missing versions can falsely appear to resolve advisories.

The guest checks that the server and worker are still running before
each planned stop, then allows 30 seconds for a normal exit or SIGTERM.
A forced kill, OOM or unexpected status fails the proof. The guest still
removes the container and checks for listeners after failure. After
rollback, run the installed identity readiness check and confirm its
timer is active again.

The [OpenSSL 3.5.10 security update](https://openssl-library.org/news/openssl-3.5-notes/)
is scoped to Windmill, Python, curl, ngtcp2 and Git. Revisit the override when
updating Nixpkgs. The archive verifier rejects a second or older OpenSSL,
libssh2, Kerberos and the SQLite command shell. Python retains the SQLite
library. The [SQLite advisory](https://sqlite.org/cves.html) distinguishes
the shell's recovery command from the library. Keep all scanner matches in
the evidence even when upstream documents narrower applicability.

The workflow host uses standalone flock. Its curl and Git HTTP transport
retain HTTPS and omit SCP, SFTP and GSS authentication. The upgrade proof
starts a restricted disposable container to check the Python and curl TLS
versions, validate the guest HTTPS certificate over loopback, and exercise
Git and file locking. Use the separate backup host for SFTP transfers.

Git's filesystem and file-monitor tests use the private Nix sandbox tmpfs for
their working repositories. Those two suites exercise distinct NFC and NFD
names. Normalizing ZFS can make equivalent spellings refer to the same file.
Keep the sandbox enabled and both tests in the upstream install check.

The synthetic gateway check uses the guest trust bundle and verifies the
Windmill hostname on four TLS 1.3 connections to Nginx over loopback.
X25519MLKEM768 must negotiate when offered alone or first. Offering X25519
first allows either group and reports the choice. X25519 alone checks
compatibility. This measures key exchange on the gateway. Certificate
signatures, backup encryption, client-to-CDN and private routes need their
own checks. The [heartbeat](monitor-external.md#checker-heartbeat-across-hosts)
has a stricter policy for its controlled pair of clients and servers.

Inspect `$wasm/match.json` and `$wasm/inventory.json`. Those outputs match
each emitted WebAssembly module to a lockfile package and the bytes installed
from its integrity-checked npm archive. The count is pinned to 17. Rebuilding
the parser, Oniguruma and QuickJS WASM from their own sources is separate
work. The build also consumes Nixpkgs dependencies and cached outputs.
Neither layer construction nor an npm integrity pin proves a source rebuild
of every transitive input.

## Scan the locks

Run this from a clean Womb checkout on the Linux builder. The pinned scanner
must already be realized and the Trivy version 2 database must be populated
and less than 48 hours old. Pass the exact Nix source output consumed by
the Windmill build, including the patched source and all four Cargo and npm
scopes. Use a new private output path outside the repository and Nix store.

```sh
direnv allow .
direnv exec . python3 tools/windmill-source-audit.py \
  --source "$WINDMILL_NIX_SOURCE" \
  --cache "$TRIVY_CACHE" \
  --output "$WINDMILL_AUDIT_OUTPUT"
```

The wrapper evaluates `platform/windmill/source` offline and reads
`src.outPath`, `version` and `rev` from that same expression. Its source
path must match `--source` exactly. Use `--source-recipe` to select a
different local Nix expression with the same interface. Optional
`--version` and `--revision` arguments assert the expression's values.
The candidate manifest records the source recipe, registered store path
and NAR hash, and the exact size, SHA-256 and Git blob checksum of each
input file. Compare that source path with the package derivation's actual
source before using the result as release evidence.

The wrapper passes the generated manifest to the existing release scanner
as a Windmill candidate. The existing primary Cargo and frontend npm
checks run in full. The wrapper also scans the nested frontend codegen npm
lock and the parser WASM Cargo lock in separate source scopes using the
same scanner and a private database snapshot. It reports npm inventory by
name and version, and external Cargo packages by name, version and
source. A Cargo pair shared by multiple sources remains a coverage gap
when the scanner only supplies the pair.

The worker uses the Parquet 59 row reader with Snappy and Zstandard. The
optional DataFusion graph still resolves Parquet 55 and Thrift in the full
lock. Check the compiled inventory separately.

The candidate patches `deno_fetch 0.283.0`, `deno_net 0.251.0` and
`deno_tls 0.246.0` under `backend/vendor`. Four additional manifests
(`deno_crypto 0.273.0`, `deno_fs 0.169.0`, `deno_io 0.169.0` and
`deno_subprocess_windows 0.54.0`) pin Rand 0.8.6 so the worker's
dependencies can resolve the fixed patch release. These Deno libraries
are outside the qualified feature set. `openidconnect 4.1.0` is also patched,
to check sign-in signatures with `rsa 0.10.0` in place of `rsa 0.9.10`. It
accepts moduli from 1024 to 4096 bits. Drop that patch when upstream publishes the same update. The full lock still names
`rsa 0.9.10` for the uncompiled `deno_crypto`. The wrapper requires each
exact version to appear once as a local package in the backend lock,
checks the corresponding Cargo patch path and package manifest, and
scans a separate crates.io identity projection with the upstream archive
SHA-256 pins. The original backend lock remains intact and goes through
the full primary coverage checks. The projection and its checksum are
retained for replay. Its findings describe upstream package identities,
even when bytes in the vendored source have been locally modified.

The combined `summary.json` references the candidate manifest, each raw
scan and SBOM digest, the database snapshot and the pinned scanner digest.
Use exit 0 for covered scopes without high or critical findings, exit 1
for high or critical findings with complete coverage, and exit 2 for
coverage gaps or incomplete execution. Incomplete execution can leave
partial output without a combined summary.

To replay the primary scan from the saved manifest and its SHA-256, run
the following with the same source/version/revision and a private fresh
output directory. The wrapper command above also reruns both nested
scopes and the vendored crate projection, and produces a new manifest for comparison.
Use the manifest’s version key and its `commit` value for the replay flags.

```sh
direnv exec . python3 tools/release-audit.py \
  --windmill-candidate \
  --windmill-source "$WINDMILL_NIX_SOURCE" \
  --windmill-source-version "$WINDMILL_SOURCE_VERSION" \
  --windmill-revision "$WINDMILL_SOURCE_REVISION" \
  --windmill-manifest "$WINDMILL_AUDIT_OUTPUT/windmill-candidate.json" \
  --windmill-manifest-sha256 "$WINDMILL_MANIFEST_SHA256" \
  --cache "$TRIVY_CACHE" \
  --output "$WINDMILL_PRIMARY_REPLAY_OUTPUT"
```

Set `WINDMILL_MANIFEST_SHA256` from the combined summary and compare the
recorded scanner and database digests for evidence from the same scan inputs.
The source-lock scan establishes inventory and advisories for the source
graphs. Release qualification also needs the matched compiled artifacts,
including the parser WASM and any separately supplied frontend assets.

```sh
direnv exec . python3 -B -m unittest discover -s tests/platform \
  -p 'test_windmill_source_audit.py'
```

## Check the compiled application and archive

After a successful source scan, use the same checkout and store outputs.
The ELF checker obtains the inner executable, source, release identity and
extractor from the pinned Nix recipe. It matches the embedded Cargo graph to
the lock and the primary, supplemental and vendored-crate Trivy inventories, so
keep the whole `$WINDMILL_AUDIT_OUTPUT` directory together. Missing metadata,
an unknown graph format, an ambiguous package or stale reports block the gate.
The receipt includes build and runtime crates. It does not establish which
code paths each workflow executes.

```sh
direnv exec . python3 -B tools/audit-windmill-elf.py \
  --source-audit "$WINDMILL_AUDIT_OUTPUT/primary" \
  > "$WINDMILL_AUDIT_OUTPUT/compiled.json"
direnv exec . python3 -B tools/check-windmill-image.py \
  --archive "$image" --app "$app" \
  --version "$(nix eval --offline --impure --raw -f "$recipe" version)" \
  --revision "$(nix eval --offline --impure --raw -f "$recipe" rev)" \
  --compiled-audit "$WINDMILL_AUDIT_OUTPUT/compiled.json" \
  > "$WINDMILL_AUDIT_OUTPUT/image.json"
```

The archive check streams the Docker archive without unpacking or running it.
It checks config and layer digests, tag, launch settings and identities of the
audited binary and its wrapper. Keep private reports together. Check operating
system packages and other executables separately. Follow the [upgrade
proof](windmill-host.md#optional-source-image-migration-and-rollback-proof)
before considering any migration.

To exercise these checks without a build or a registry, run the synthetic tests.

```sh
for suite in windmill_source_audit windmill_elf windmill_image wasm_provenance windmill_upgrade windmill_tls_matrix; do
  direnv exec . python3 -B "tests/platform/test_$suite.py" || exit 1
done
```
