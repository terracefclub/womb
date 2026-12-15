# Website release audit

Run this on the Linux builder for every candidate pin, before promotion. Use
a private directory outside the two repositories. Supply the reviewed TFC Git
repository and the two archives bound by `platform/website-release.json`.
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
