# Source-built Vaultwarden web vault

The Vaultwarden runtime serves the web vault built from source:
`pkgs.vaultwarden.webvault` from pinned Nixpkgs revision
`23bf3288d87fd6d46b0f2ef6e7050b770839f5d6` (version `2026.10.1+0`), with its
pinned npm dependencies. [`web-source.nix`](../platform/vaultwarden/web-source.nix)
is the only place that uses the newer revision; the server and the hosts keep the
platform lock. The version must match `webvaultVersion` in
`platform/vaultwarden/release.json`.

```sh
nix build --impure --no-link --print-out-paths -f platform/vaultwarden/web-source.nix
```

The functional check (`platform/vaultwarden-functional-check TFC_SOURCE`) compares
the `index.html` served over CA-verified HTTPS with the built package, then runs
SSO, vault encryption, renewal, account disable/re-enable and restore in a
browser. It is synthetic proof and does not establish production cutover
readiness.

To change the client version, update the revision and hash in `web-source.nix`
together with `webvaultVersion`, then rerun the check. The
[vulnerability scan](service-inventory.md#web-vault-packages) reads the new
lockfile: each finding needs its own exception again.
