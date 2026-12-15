# Offline Nix runtime closure inventory

On the Linux builder, set `root` to the exact realized system store path.
This reads existing store metadata only. It does not build, fetch, scan a
registry, acquire a lock or change the store. Keep reports in a private
directory outside Git. Use Bash and fail on any pipeline error.

```bash
set -euo pipefail
umask 077
nix path-info --json -r "$root" | tools/nix-runtime-closure inventory "$root" > "$private/closure.json.tmp"
mv "$private/closure.json.tmp" "$private/closure.json"
tools/nix-runtime-closure diff "$private/before.json" "$private/closure.json" > "$private/diff.json.tmp"
mv "$private/diff.json.tmp" "$private/diff.json"
```

The inventory accepts the Nix 2.36 object keyed by full store path. It checks
that every reference exists, every record is reachable from the supplied
root, and each path contributes its NAR size once. Self references and cycles
are supported. Input and output are limited to 32 MiB, with at most 100,000
paths and 1,000,000 references. Exit 2 indicates
invalid or incomplete input; discard temporary output and investigate.
Only successful output is a report.

The version 2 JSON contains a root ID, unique path count, total NAR bytes,
per-path IDs, sizes and SHA-256 NAR hashes, inferred name/version counts and the number of paths
without an inferred package. IDs are SHA-256 of the full store path. Package
names and versions are inferred from the store basename and can be ambiguous.
Unknowns remain explicit. The report omits raw paths and Nix metadata such as
derivations and signatures. Treat reports as private because inferred names
and stable IDs may reveal software information. Review unusual package names
before sharing.

Diff validates both reports and lists added and removed IDs, package count
changes, root change and NAR byte delta. A common path with a changed NAR
hash appears in `reproducibilityChanges`, even when its size is unchanged.
Investigate these changes before promotion. Equal hashes with different sizes
are rejected as inconsistent. Version 1 reports must be regenerated.
NAR bytes describe serialized store
objects, not disk usage. The inventory covers the Nix reference graph, including
references that may be unused at runtime. It does not identify packages inside
bundles or prove vulnerability exposure. Use inferred package pairs as leads
for a separate advisory matching and review process. Preserve unknowns and
coverage gaps in that process.

Run synthetic tests from a clean checkout with
`direnv exec . python3 -B tests/platform/test_nix_runtime_closure.py -v`.
