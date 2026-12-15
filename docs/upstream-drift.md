# Upstream version review

From a clean checkout, enter the Womb development shell and run the checker.

```sh
direnv exec . python3 -B tools/upstream_drift.py
```

The command evaluates cached, locked nixpkgs metadata without building packages.
It reads other installed versions from the source inventory's release files.
It queries up to 100 entries per explicitly listed official GitHub upstream
using `gh api` with GET. GitHub CLI access and the cached locked nixpkgs source
must be available. The command prints review links and exits nonzero for an
upgrade, an unavailable source, an unrecognized version, or an incomplete
window. It never changes pins or fetches application artifacts.

Stable GitHub releases are compared numerically. PostgreSQL uses stable
`REL_<major>_<minor>` tags on its official GitHub mirror. Prereleases and
unrecognized tags are excluded. A newer major is review-only. When available,
the newest release in the installed major is also shown. For 0.x projects,
minor changes may contain breaking changes and need compatibility review.

`no-newer-in-window` means the installed version matches the highest recognized
stable version in the bounded response. The check does not establish full
release history, support status, image digest provenance, or absence of CVEs.
Review upstream advisories, release notes, migration and recovery compatibility,
and the actual locked Nix package before changing a pin. A newer nixpkgs package
may lag upstream. Never downgrade based on the reported window.

Run the offline fixtures independently.

```sh
python3 -B tests/platform/test_upstream_drift.py -v
```
