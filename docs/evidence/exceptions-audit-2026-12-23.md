# Vulnerability exceptions audit, 2026-12-23

Every excepted advisory in `platform/vulnerability-exceptions/`,
`platform/windmill/source/vulnerability-exceptions.json` and
`platform/documenso/source/exceptions.json` was checked again: 54 distinct
advisories. Checked against the CVE records, upstream and Debian, and these
nixpkgs heads: `nixos-unstable` 23bf328 (the platform lock), `master` 8b923b8,
`staging-next` e4e23a5, `staging` ca43628, `nixos-26.11` 1fbe61b and
`staging-26.11` a4d631c.

No expiry date changed and no entry was added.

## Verdicts

| Advisory | Package (services) | Verdict | Evidence |
| --- | --- | --- | --- |
| CVE-2026-129515, -131913, -133557, -133569 | unbound 1.26.2 (ffmpeg ×2, frigate, home-assistant, nginx-frigate, podman) | **Fixed, entries removed** (1.26.3) | [security-fixes](../../platform/security-fixes/default.nix); 24 entries gone |
| CVE-2022-33065 | libsndfile 1.2.2 (ffmpeg ×2, frigate, home-assistant, nginx-frigate) | **Patched**, entry kept: version unchanged | Debian 1.2.2-2 fix; nixpkgs had one part only |
| CVE-2025-52194 | libsndfile (same) | **Patched**, entry kept | upstream 7ff854d1e0bd |
| CVE-2026-116741 | speex 1.2.1 (same) | **Patched**, entry kept | upstream 09b569d1b437; NixOS/nixpkgs#603434 open |
| CVE-2026-16554, -67215, -67216 | cjson 1.7.19 (same) | **Patched**, entries kept | Debian 1.7.19-4; NixOS/nixpkgs#603416 open |
| CVE-2026-136270, -146837, -146838 | glibc 2.44-79 (17 services) | **Fixable, not applied**, expires 2027-01-12 | glibc 2.44-109 is in `staging` only (NixOS/nixpkgs#605053); see below |
| CVE-2026-107493, -107494, -107496, -121482, -124709, -84786, -88823, -95691, -95692 | openssl 3.5.9 (13 services) | **Fixable only by rebuilding**, expires 2027-01-12 | 3.5.10 is in `staging-next`, `staging` and `staging-26.11`; not in `master` or a channel |
| CVE-2026-0861, -19499, -84243 | glibc (17 services) | Already fixed or out of range | sourceware advisories: fixed by 2.44-77 or earlier; 0861 ends at 2.42 |
| CVE-2019-1010022, -1010023 | glibc (17 services) | No fix exists | disputed upstream; open and "unimportant" in Debian |
| CVE-2025-32990, CVE-2026-33845, -3833 | gnutls 3.8.14 | Already fixed | 3.8.14 NEWS lists them under 3.8.10 and 3.8.13 |
| CVE-2026-7598, -55199, -55200, -58050, -58051, -66032 to -66035 | libssh2 1.11.1 | Already patched | each patch is in the pinned `libssh2/package.nix` |
| CVE-2026-37555 | libsndfile | Already patched | pinned nixpkgs patch |
| CVE-2026-59850 | libssh 0.12.2 | Already fixed | fixed in 0.12.1 |
| CVE-2026-119586 | sqlite 3.54.1 | Already patched; Windmill also lacks the shell | pinned patches |
| CVE-2026-113679 | harfbuzz 14.5.1 | Not built | no `hb_wasm` or `wasm_runtime` string in the closure libraries |
| CVE-2026-119170 | python 3.14.10 | Not reachable (FIPS mode only) | no `fips.so` in the scanned closures |
| CVE-2025-7425 | libxslt 1.1.45 | Mitigated in libxml2 2.15.4; libxslt has no fix | libxml2 `tree.c` removes IDs by `cur->id`; closure links 2.15.4 |
| CVE-2021-4048 | lapack-3 wrapper | Not affected | wraps openblas 0.3.33; fixed in 0.3.18 |
| CVE-2022-2989 | podman 6.2.1 | Already fixed | upstream 5c7f28336171 is in v6.2.1 |
| CVE-2017-12159 | keycloak 26.8.3 | Already fixed | upstream 9b75b603e3a5 is in 26.8.3 |
| CVE-2008-3844 | openssh 10.6p2 | Different product | trojaned Red Hat packages of 2008 |
| CVE-2026-3497 | openssh | Not affected | distribution GSSAPI patch, not applied |
| CVE-2023-51767 | openssh | No fix exists | disputed by the supplier |
| GHSA-5x78-73v4-xg6w | postgres-protocol 0.6.8 (Documenso) | Already backported | `prisma-postgres-scram.patch` |
| GHSA-mrhx-c7xc-m3w5 | zod 3.25.76 (Documenso) | Backported; only 4.x has a release | `npm-zod-v3-bounds.patch` |
| GHSA-hpcx-3pw8-g3j2 | telemetry 0.1.0 (Documenso) | Name collision | Prisma in-tree crate, not crates.io |

Documenso and Windmill already apply the newer glibc series through
`platform/glibc-244.nix`, so their glibc entries stay as "fixed".

## Entry counts

| File | Before | After |
| --- | --- | --- |
| ffmpeg-frigate, ffmpeg-go2rtc | 33 each | 29 each |
| frigate | 46 | 42 |
| home-assistant | 36 | 32 |
| nginx-frigate | 34 | 30 |
| podman | 35 | 31 |
| every other file, Windmill (9) and Documenso (11) | unchanged | unchanged |

Platform files total 414 before and 390 after.

## How the fixes apply

`platform/security-fixes` builds only the libraries it names and rewrites their
dependents with `replaceDependencies`, on deployed systems (demos, Documenso,
Windmill) and on the scanned roots. Versions are read from the closure before
the rewrite (`--before-rewrite-root`); `--renamed` covers unbound's new name.
The asserts stop the build when a pinned version moves.

Scan comparison with one Grype database: the six affected closures lose the
four advisories above and seven lower-severity unbound ones, and gain none.

libsndfile, cjson and speex tests are off in nixpkgs. Run once with them on:
cjson 19 of 19 and speex passed; libsndfile passed with Debian's
`disable_sdlcomp_test_short_opus.patch`, a test that also fails unpatched.

## Before 2027-01-12

The gate fails closed on that date for 12 advisories.

- **openssl (9).** Needs a `nixos-unstable` revision with openssl 3.5.10 or
  later: bump `platform/flake.lock`, drop what the new revision carries from
  `security-fixes`, rescan every closure, rerun the VM tests, remove the
  entries. The `staging-next` merge has no date. If it has not reached the
  channel by about 2027-01-05, the owner chooses between a full rebuild with an
  openssl override and a reviewed renewal. The `replaceDependencies` route
  does not work: the name `openssl-3.5.10` is longer than `openssl-3.5.9`.
- **glibc (3).** `staging-next` has 2.44-94, which lacks these fixes. Either
  graft `platform/glibc-244.nix` into every platform closure (rewrites every
  store path, so every VM test needs a rerun) or renew after review.

## Update 2026-12-26

The platform lock moved to nixpkgs `cdaea047` (OpenSSL 3.5.10), which removes
the OpenSSL entries from every service but `node`. The
[current list](../vulnerability-exceptions.md) says what is left.

## Added 2026-12-24: SQLite FTS5 (CVE-2026-154739, -154740)

Both are FTS5 heap overflows through 3.55.0, with no fixed release. None of the
nixpkgs branches above had a fix on this date (`master` 537c71e, `staging-next`
641d3c3, `staging` e83a1b5, `staging-26.11` 5b612a3; the others unchanged).

- The `ext/fts5` parts of upstream
  [2f98790dd224](https://github.com/sqlite/sqlite/commit/2f98790dd224128726c92a5771334d50fbab5f3a)
  and [2e21a28e8d6f](https://github.com/sqlite/sqlite/commit/2e21a28e8d6f579abceae3e995797a866e83356e)
  are in `platform/security-fixes/patches`. The CVE records name these commits.
- nixpkgs sqlite 3.54.1 gets them through `security-fixes`, now enabled on every
  deployed system and on the `k3s` and `node` scan roots. Windmill's image takes
  only this library; Documenso's 3.55.0 applies the same files.
- The scanner still matches the unchanged versions, so the patched closures
  (frigate, home-assistant, k3s, node, podman, Windmill, Documenso) each have two
  entries, expiring 2027-02-01.
- The library build skips the SQLite suite, which outlasts CI's job limit. Run
  once on the patched 3.54.1: `make test` had no errors, and of 148 FTS5 test
  files only `fts5corrupt3` differed, in four corrupt-database expectations that
  upstream changed. The upstream regression tests for both fixes pass; without
  the fixes they fail, two of them with heap corruption.
- The rewrite audit now reads percent-encoded names: `k3s` has a `+`.
- **Not patched**, unmatched by the scanner and with no entry: Headscale
  compiles in `modernc.org/sqlite` v1.52.0, which serves only its own database,
  and the Windmill image's Bun 1.4.5 carries SQLite 3.54.1 with FTS5, which
  Windmill scripts can use. Both need an update of that program.

### The two unpatched copies, checked 2026-12-25

No update or rebuild removes them yet. The newest SQLite release, 3.55.0, is
inside the affected range. These are the copies in what this repository builds.
Production still runs the official Windmill image, whose SQLite copies were not
inspected.

| Copy | Why it cannot be patched here | Is the flaw reachable? |
| --- | --- | --- |
| Headscale, `modernc.org/sqlite` v1.52.0 | SQLite translated from C into Go. The newest module, v1.64.0 (2026-12-01), predates any fixed SQLite release, and hand patching the translated code could not be reviewed against the upstream commits. | No path found. Headscale 0.29.8's source creates no FTS virtual table (no `fts4`, `fts5` or `virtual table` in its Go or SQL files), runs only its own queries and opens only its own database. Reaching the code means first replacing that database, which already takes control of the service account. |
| Bun inside the source-built Windmill image (a candidate, not yet deployed) | nixpkgs ships Bun's release binary with SQLite linked in. Building Bun from source (JavaScriptCore, Zig) is not part of this repository, and Bun 1.5.0 (2026-12-18) also predates a fixed SQLite release. | Bun's copy is reached only through a Windmill script that uses `bun:sqlite` or `node:sqlite` (a script that brings its own SQLite is its author's to patch). No script or check in this repository does. A script's author can already run any code in the worker, so the added risk is a script that opens a database file from an untrusted source and queries an FTS5 table in it. |

Until a fixed release exists: do not let Windmill scripts open SQLite files from
outside the organisation. Recheck both when Headscale or Bun is next updated, or
when SQLite releases a version after 3.55.0.

K3s is built against the patched sqlite instead of being rewritten: its server
is stored compressed inside `bin/k3s`, so a rewrite leaves the old library named
in it. Review found this; check with `nix-store -qR` on the `k3s` service root,
which must list one sqlite library path.

## Added 2026-12-25: curl 8.24.0

The database gained 15 curl 8.23.0 advisories, all fixed upstream in 8.24.0
([curl advisories](https://curl.se/docs/security.html)). The unstable channel
still ships 8.23.0, so `platform/security-fixes` rewrites both curl builds to
8.24.0, with the version and source hash of nixpkgs master. The Windmill source
image applies the same update to its own curl. No exception was added. Remove
the update when the pinned nixpkgs carries 8.24.0.
