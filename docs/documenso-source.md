# Isolated Documenso source candidate

The Linux amd64 candidate builds Documenso 2.21.1 from the public
[release commit](https://github.com/documenso/documenso/tree/8707e33c124e4b1a68dde92d5e05178c9aabd0be).
It uses the exact-version [Nixpkgs recipe at the candidate pin](https://github.com/NixOS/nixpkgs/blob/23bf3288d87fd6d46b0f2ef6e7050b770839f5d6/pkgs/by-name/do/documenso/package.nix),
with a distinct application derivation, the pinned workspace npm cache and
pinned Prisma engines. It removes the two npm binaries for Sharp and
libvips and compiles the Sharp addon against Nixpkgs libvips using
hash-pinned node-addon-api headers. The existing [host runtime](documenso-host.md)
continues to use its published image.

### Dependency updates

The [workspace and lock patch](../platform/documenso/source/npm-security.patch)
follows the pinned Nixpkgs patches. The npm cache and the application apply
the same lock changes. Rebuild the cache hash whenever the lock changes.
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
direnv exec . nix build -j 1 --cores 4 --impure --no-link --print-out-paths --file "$recipe" contract image runtimeRoot
```

The `contract` output contains `receipt.json`. The check verifies the
generated server and browser entry paths, the migration CLI's help and
schema paths, and loads the native bcrypt, Skia, Sharp, AWS CRT and Prisma
modules, including a PNG encode and metadata readback. It resolves the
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
[Nix runtime closure](closure-sbom-audit.md) using `runtimeRoot` before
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

The official-image check and production services still use the pinned
upstream image and digest. A rehearsal that starts with data from the
published image, then tests rollback and independent off-site recovery,
remains a separate release gate.

## Security review before promotion

Scan both the archive and the closure and retain both reports, including
matches for dependencies that may be unreachable. Compare revisions
with the same offline advisory database and scanner. Check actual package
provenance against the advisory before choosing an update. Two examples
from this candidate need review.

- [GHSA-ghv9-86vm-4v8m](https://github.com/advisories/GHSA-ghv9-86vm-4v8m)
  describes Windows batch processing in cross-spawn. The guest target is
  Linux amd64. Keep the finding visible and update the npm dependency in
  the next lock refresh.
- [GHSA-hpcx-3pw8-g3j2](https://github.com/advisories/GHSA-hpcx-3pw8-g3j2)
  identifies the registry crate telemetry. The Prisma 6.19.3 engine
  workspace contains a [local package with that name](https://github.com/prisma/prisma-engines/blob/6.19.3/libs/telemetry/Cargo.toml).
  Compare the [lockfile](https://github.com/prisma/prisma-engines/blob/6.19.3/Cargo.lock)
  and the exact compiled engine inputs before classifying that match.

Both examples remain in the blocking scanner output. Passing the guest
exercise only establishes behavior with synthetic data.
