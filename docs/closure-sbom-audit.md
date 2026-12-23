# Offline Nix closure and Docker archive audit

Run on the Linux builder with an already realized runtime closure and the
already-built tools from `tools/closure-scanner.nix`. Choose the root that
actually references the runtime packages under review. Scanning an app
derivation alone covers its runtime references, while the image may contain
additional tools. A compressed dockerTools tarball is the archive input.

Build the scanner from the separate, fixed Nixpkgs revision on the shared
Linux build queue. The platform lock's older SBOM toolchain fails its
SQLiteschema dependency check. This pin keeps dependency validation enabled.

```sh
scanner=$(nix build --impure --no-link --print-out-paths --builders "" \
  --option post-build-hook "" -j 1 --cores 3 -f tools/closure-scanner.nix)
```

For Windmill, use the `runtimeRoot` output and saved `image` from the
[source recipe](windmill-source-audit.md#build-the-candidate). Verify the
image against its signed-off release receipt first. Use the original
`archiveSha256` rather than recomputing the expected hash from a staged file.

Supply a Grype database archive compatible with the pinned scanner and its
verified SHA-256 from the [database listing](https://grype.anchore.io/databases/v6/latest.json). The audit imports it into a
private cache and disables database and app update checks. The scanner's
database age validation still applies. [Grype database import and CLI](https://oss.anchore.com/docs/reference/grype/cli/)

```sh
direnv exec . python3 tools/closure-sbom-audit.py \
  --tools "$scanner" --closure "$realized_runtime_root" \
  --db-archive "$offline_database_archive" --db-sha256 "$database_sha256" \
  --output "$private/new-closure-audit" \
  --archive "$saved_docker_image" --archive-sha256 "$image_sha256"
```

### Scanning a temporary libc rewrite

Nixpkgs `replaceDependencies` can preserve the store basename while
removing the package name and version fields used by SBOMnix. Every
runtime path may still be present. A package without a version can
silently lose matches in Grype. Scans and comparisons reject missing
versions except on Windmill's verified inventory link farm.

For the [Windmill candidate](windmill-source-audit.md), add
`--before-rewrite-root "$before"` to the scan command. Supply the two
runtime roots from the **same reviewed recipe** with and without the
library rewrite. Never use a different release as a source of package
identities. The tool checks both path inventories, requires the same number
of paths for each store basename and rejects conflicting identities;
outputs that share a basename must have identical identities. Only
unambiguous versionless entries receive the original name, version and
package URL plus the Common Platform Enumeration (CPE) used by Grype.
The scan keeps the rewritten component references and paths.
A rewrite that replaces a library with a newer one changes its basename:
name each with `--renamed OLD NEW`, and its identity then comes from the
rewritten scan. `tools/service-scan.py` does both for
`platform/security-fixes`.
The matching rule assumes that every other rewrite preserves versions.
It does not authenticate the supplied roots or establish patch status.

Keep both `closure.*.raw.cdx.json` documents and both
`closure.*.paths.json` inventories with the scanned `closure.cdx.json`.
The receipt binds their hashes and the comparison reconstructs the exact
input to Grype. Discard a run with missing evidence and repeat it with all
outputs protected from garbage collection for the duration of the audit.

### Evidence and exit status

Omit both archive arguments for a closure-only audit. Use a new private
output directory outside Git. The archive scan stages an uncompressed copy
under that directory while Grype reads it, so allow space for the expanded
tar and the scanner's temporary files. The CLI uses Grype's
`docker-archive:` source, with no registry or Docker-daemon input.
[Grype scan targets](https://oss.anchore.com/docs/guides/vulnerability/scan-targets/)

Successful runs retain `closure.cdx.json`, `closure.grype.json`, optional
`archive.grype.json`, and `summary.json`. The summary includes the closure
inventory hash, scanner executable hashes, database archive and metadata
hashes, report hashes, and optional original archive and decompressed tar
hashes. Pre/post offline Nix path-info checks use the existing
[Nix runtime closure inventory](nix-runtime-closure.md). Reports may expose
package inventories and store names. Keep them private.

Exit 0 means the recorded scans completed with zero Critical or High
findings. Exit 1 means at least one such finding. Exit 2 indicates missing,
inconsistent or invalid evidence. Use only runs with a complete summary.
This complements the source and compiled ELF checks. It measures
catalogued package advisories, while the lockfile and ELF checks establish
their own identity and coverage constraints. SBOM components and store paths
can differ because one package can produce multiple outputs. The audit
hashes declared `nix:output_path` properties from both the CycloneDX component
list and the metadata component and requires every inventoried runtime path
to occur in that set. The receipt records `runtimePaths`,
`coveredRuntimePaths` and `additionalOutputPaths`. Additional sibling
outputs may be unrealized and do not count toward runtime coverage. The
audit stops before advisory matching if a runtime path is missing.

Run the synthetic checks with
`direnv exec . python3 -B tests/platform/test_closure_sbom_audit.py -v`.

## Compare completed audits offline

Pass the two private output directories in chronological order:

```sh
direnv exec . python3 tools/closure-sbom-audit.py --compare "$old_audit" "$new_audit"
```

The comparison reads existing receipts only. Both runs need the same
database archive hash, scanner executable hashes, and scopes. It checks
the saved report and SBOM digests and recomputes finding totals. Within
each run, the original database metadata must match its recorded hash
and agree across reports. Across runs, metadata must match except for
Grype's private temporary `status.path` ending in
`/.scan-<id>/db/6/vulnerability.db`. The field must be present in both runs
or absent from both. A reported database validity flag must be true.
Suppressed findings or incomplete evidence fail the comparison.

Each scope reports added, removed and still-present findings by severity
and fix availability. A package version change yields separate old and
new identities. Still-present findings include both old and new counts.
Recognized advisory IDs and package identifiers use a restricted format.
Other findings contribute counts without exposing raw identifiers, paths or
scanner descriptions. Exit 1 means the new audit is blocked. Exit 2 means
the comparison could not be verified.

## Release gate and exceptions

The audit keeps every finding. To judge a completed run against reviewed
exceptions:

```sh
direnv exec . python3 tools/closure-release-gate.py \
  --audit "$private/new-closure-audit" --exceptions "$exceptions"
```

Each service keeps its own reviewed file and sets `exceptions` to its path. A closure that ships without an
image adds `--closure-only`; without it the gate requires the archive scan. Each entry names one advisory, package type, package, version, reviewed severity
and the scopes it covers, with a reason, evidence and an expiry at most 60 days ahead. It
applies only to Critical and High findings. There are no wildcards. The gate
fails on an uncovered finding, an expired entry or an entry that matches
nothing, so a rebuilt or upgraded package needs a fresh review. Exit 0 passes,
1 blocks and 2 means the input is invalid. The verdict repeats the raw totals.
Check the reported `subject` hashes against
the artifact you intend to release. A passing gate is not approval to promote a runtime.

The synthetic checks above also cover the gate.
