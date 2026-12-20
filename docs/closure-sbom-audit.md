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
