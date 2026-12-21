# Source-built Vaultwarden web vault

The default runtime continues to use its existing release archive. This
separate x86-64 Linux functional proof uses the source-built
`pkgs.vaultwarden.webvault` from pinned Nixpkgs revision
`23bf3288d87fd6d46b0f2ef6e7050b770839f5d6` (version `2026.10.1+0`). The
candidate derivation uses the pinned source and npm dependencies. Its
Terrace-specific name distinguishes its output from the default archive
and the original Nixpkgs derivation.

Only the web package uses this newer revision. The server and guest keep
the platform lock. Both the private migration service and the regular
Vaultwarden service receive the candidate web path. The server guest
uses automatic virtiofs caching for its store mount to limit the number of
file handles held by the builder during boot.

Build the client and run the browser check on the Linux builder with the
reviewed website source available. Use the shared queue for the first build
and set `BUILD_LOCK` to the builder’s shared lock path for the VM runner.

```sh
nix build --impure --no-link --print-out-paths -j 1 --cores 3 -f platform/vaultwarden/web-source.nix
BUILD_LOCK=/absolute/private/shared-build.lock CHECK_TIMEOUT=3600 \
  platform/vaultwarden-source-check /path/to/tfc-website
```

The dedicated check runs all existing Vaultwarden functional browser phases
against the candidate package and compares the candidate `index.html` digest
with the body served by the test guest over CA-verified HTTPS. This proves the
guest served the pinned candidate, then exercises SSO, vault encryption,
renewal, account disable/re-enable, and restoration of the synthetic account through the browser. This check
does not prove a fresh database restore.

This is a source-build and synthetic functional proof only. It does not change
the default runtime pin or establish production cutover readiness.
