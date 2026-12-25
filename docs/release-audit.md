# Website and service release audit

Run this on the Linux builder for every candidate pin, before promotion. Use
a private directory outside the two repositories. Supply the reviewed TFC Git
repository and the two archives bound by `platform/website-release.json`. While production
still runs an older release, audit that one too: add `--prod` and supply the
archives of `platform/website-release-prod.json`.
The TFC checkout can have a different HEAD. The audit reads the four package
and lockfile blobs directly from the pinned commit.

## Run

Use the shared heavy queue for the Nix build. The only online steps are
realizing the pinned scanner and downloading the public advisory database.
Start with a fresh cache owned by the operator. Set `private` to a new path
under an existing protected directory, and set `tfc`, `web` and `cms` to
absolute input paths.

```sh
set -eu
umask 077
mkdir -m 700 "$private"
scanner=$(flock -w 3600 "${BUILD_LOCK:?set the shared builder lock}" nix build --impure --file tools/release-scanner.nix \
  --no-link --print-out-paths)/bin/trivy
(cd "$private" && timeout 240 env -i PATH=/run/current-system/sw/bin HOME="$private" \
  "$scanner" image --cache-dir "$private/cache" --download-db-only \
  --disable-telemetry --no-progress)
direnv exec . python3 -B tools/release-audit.py --cache "$private/cache" \
  --tfc-source "$tfc" --web "$web" --cms "$cms" --output "$private/reports"
```

The offline phase resolves Trivy from the same Nix expression, takes a private
database snapshot, checks timestamps and records both hashes. This assumes a
trusted builder, Nix store and fresh database download. A checksum or recent
timestamp alone cannot establish the origin of a database. Do not reuse
someone else's cache. Allow at least 6 GiB temporary space. Remove the cache
after the run. Keep the private reports with the corresponding release
evidence. Never check them into Git.

## Read the result

- Exit 0 means no high or critical matches in the three scanned scopes.
- Exit 1 blocks promotion for review, including findings without a listed fix.
  Repeated ID, package and installed version combinations count once within
  each scope. The most severe rating wins. Review exploitability against the
  upstream advisory and the actual application configuration. Record any
  deferral, compensating checks, owner and expiry separately. The scanner
  never silently suppresses these matches.
- Exit 2 means incomplete evidence. Discard partial results and rerun into a
  new output directory. A missing summary, interrupted command or any other
  failure also blocks acceptance.

Each scope reports `byPackageClass` with counts for all findings, those with
a listed fix, High or Critical findings, and High or Critical findings with
a listed fix. Start with the latter group. For `os`, review the pinned base
image or distribution package. For `language`, inspect the corresponding
application lock and the shipped artifact. A finding seen under multiple
classes counts once as `mixed`. Missing or unrecognized classes are `unknown`.
Both require checking the private inventory. Empty groups are omitted.

The most severe observation and any listed fix are retained across duplicates
within a scope. A fix listed for one observation may be unsuitable for another.
Do not add source and runtime totals together. Check the private report for
the package, version, advisory and actual target before changing a pin.
The original promotion gate still applies to all classes.

Each scope produces a Trivy JSON inventory and a CycloneDX SBOM. The summary
records both output hashes and separates the web and CMS archives from the
combined source graph. The source report lists each lockfile separately.
The archive checks cover every manifest file, named and versioned Node packages
under node_modules, and executable Go build-info markers. The two lockfile
results must cover direct dependencies, including development dependencies.
The audit rejects stale databases over 48 hours old and missing coverage.
Bundled code can lose package metadata. Source dependency matches alone do
not establish exposure. Neither scan establishes complete OS, Node engine,
native library, OCI image or running-service coverage.

GitHub runs the offline contract tests. The operator still runs the real scan
on the exact private release archives and records its verdict with the VM proof.

```sh
direnv exec . python3 -B tests/platform/test_release_audit.py -v
```

## Service images

For the two pinned application images, use the immutable Linux x86-64 Docker
archives already realized by the builder. No Docker daemon is needed. Run
the setup and database download above, then use a different output directory.

```sh
direnv exec . python3 -B tools/release-audit.py --cache "$private/cache" \
  --documenso "$documenso_archive" --windmill "$windmill_archive" \
  --output "$private/image-reports"
```

Use a private scratch directory with at least 15 GiB free. Each archive is
limited to a regular file of at most 10 GiB, copied privately and checked against its pinned Nix output hash before it is
read by Trivy. The report verifies the repository tag, architecture, layer
metadata and presence of an operating-system package inventory. The digest
in the summary comes from the reviewed pin. The scanner reads the locally
realized bytes without querying the registry. A scan cannot prove the
upstream publisher's identity.

Review the full JSON and CycloneDX inventories privately. Language package
metadata may be incomplete for compiled executables. An image can include
third-party SBOMs or tools that are never used at runtime. Track those
coverage limits alongside any remediation or exception.
A workflow image can expose dependency metadata for utilities such as uv
while omitting it for the main Windmill executable. In that case the command
preserves the available reports, records a coverage gap, and exits 2 even if
other packages have no findings. A source lock and build provenance check are
still needed for the service binary. Treat every nonzero result as a stop
for production promotion.

## Windmill source locks

The image scan can miss dependencies compiled into Windmill. Separately audit
the four exported public source files at a reviewed revision. Use the existing
scanner and fresh private advisory cache setup above. Export regular files
under the original relative paths `backend/Cargo.lock`, `backend/Cargo.toml`,
`frontend/package-lock.json` and `frontend/package.json`. The independently
reviewed manifest is JSON keyed by version tag, with `commit` and `files`.
Each file entry has `gitBlob`, `sha256` and `bytes`. A manifest may contain
additional entries. Obtain its SHA-256 and the full commit ID through the
operator's independent verification of the upstream Git revision and blobs.
The tool checks the supplied bytes against that manifest. A digest computed
from an unreviewed manifest does not establish provenance.

Set the variables below to private operator-controlled locations and verified
values. `version` must match the pinned Windmill version with a leading `v`.
For a separately reviewed version, add `--windmill-candidate` and retain the
candidate label in the evidence.

```sh
direnv exec . python3 -B tools/release-audit.py --cache "$private/cache" \
  --windmill-source "$export" --windmill-manifest "$manifest" \
  --windmill-manifest-sha256 "$manifest_sha256" \
  --windmill-source-version "$version" --windmill-revision "$revision" \
  --output "$private/windmill-source-reports"
```

The scanner first reads all four copied files offline. Trivy 0.77.0 can drop
Cargo build dependencies when it reconstructs the graph from `Cargo.toml`,
including the Windows-only `winresource` entry in Windmill 1.861.0. If Cargo
coverage is incomplete, the scanner reads the same verified `Cargo.lock`
without an adjacent manifest, using the same fresh advisory snapshot. Both
scans retain their JSON and CycloneDX reports. The summary binds the supplemental
reports to the lock digest and advisory snapshot, then combines the package
inventories and findings, keeping the highest severity for duplicate findings.

The summary counts external Cargo packages by name, version and locked source.
It checks that each dependency reference resolves to one lock entry. An
unqualified Cargo inventory entry counts only when its name and version map
to one entry in the verified lock. npm coverage uses name and version pairs.

When multiple Cargo sources share a name and version, the audit can qualify
the checksummed crates.io entry with a separate scan. It copies the name,
version, source and checksum from the verified lock into a deterministic
`windmill-cargo-crates-io.Cargo.lock` projection for advisory lookup. The
projection contains no dependency edges. The `cratesIoCargo` evidence binds
the original lock digest, projection digest, database snapshot and both reports.
All findings from the source, full-lock and crates.io scans still contribute
to the result, with the highest severity retained for duplicates.

Trivy matches Cargo advisories by name and version. Other sources in a
collision remain listed by their full source under `coverage.cargo.omitted`.
In Windmill 1.910.0, the crates.io copy of `postgres-native-tls` 0.5.3 can be
scanned separately. The copy pinned to the Windmill Rust Postgres fork needs
evidence that applies to its exact Git revision. Any remaining omission
blocks promotion with exit 2. Exit 1 indicates high or critical findings in
a complete scan. Discard partial results after other errors. Keep reports
private. Image build provenance and runtime reachability require separate
evidence. [Trivy Cargo parser](https://github.com/aquasecurity/trivy/blob/v0.77.0/pkg/dependency/parser/rust/cargo/parse.go) · [Trivy advisory lookup](https://github.com/aquasecurity/trivy/blob/v0.77.0/pkg/detector/library/driver.go).
