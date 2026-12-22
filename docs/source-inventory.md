# Runtime source inventory

`platform/source-inventory.json` lists the platform services, application
runtimes, container runtime and backup tool used by the production or optional
service profiles. It excludes test-only guests and general operating-system
utilities. Review this list whenever a service or runtime is added.
Use the [upstream version check](upstream-drift.md) to identify newer releases.

Each entry points to its existing version source. Nixpkgs package versions come
from the locked `platform/flake.lock`. Other versions and hashes come from the
referenced release JSON. The inventory does not repeat version values.

- `nixpkgs` records the expected nixpkgs source provenance. The checker reads
  the package's `meta.sourceProvenance` when Nix is available and follows
  nixpkgs' default of `fromSource` when the field is absent. Headscale uses
  the local source recipe documented in [Headscale updates](headscale-update.md).
  Keycloak is
  currently packaged from upstream Java bytecode.
- `source-recipe` identifies the Vaultwarden server's pinned source and Cargo
  dependency recipe.
- `nixpkgs-pinned` identifies the Vaultwarden web vault, built from source from
  the separate Nixpkgs revision in `platform/vaultwarden/web-source.nix`.
- `upstream-image` identifies pinned upstream binaries.
  `ci-release` identifies the hash-checked website and CMS bundles produced by
  the documented website build and packaging scripts on a Linux builder.
- Non-source inputs require an owner, rationale and dated review. Update the
  review only after assessing the remaining exception. Expired exceptions fail
  the check.

From the repository root, run the offline structural check and its fixtures.

```sh
python3 -B tools/source_inventory.py
python3 -B tests/platform/test_source_inventory.py -v
```

With Nix and the locked nixpkgs source already available in the local store,
also evaluate package metadata.

```sh
python3 -B tools/source_inventory.py --nix
```

This evaluation uses the locked revision and hash, runs offline and performs no
builds. It checks the Node package version against the website release pin.
An unavailable cache or a provenance mismatch fails the command. The static
check verifies pin formats, references, declared source bindings and coverage
of the release JSON files. Source bindings are textual checks and cannot prove
the final NixOS configuration or the absence of embedded binary dependencies.
A `fromSource` package classification describes nixpkgs metadata, and does not
certify every transitive input. Build and runtime tests remain separate gates.
