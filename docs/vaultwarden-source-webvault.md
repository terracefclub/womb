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

[`web-vault-security.patch`](../platform/vaultwarden/web-vault-security.patch)
moves the npm packages with published advisories to fixed releases, in
`package.json` and `package-lock.json` only: node-forge 1.4.5, PapaParse 5.7.2,
multer 2.5.0, Angular 21.2.25, vite 7.3.8, ws 7.5.14 and 8.23.0, parse5 8.1.1
and probe-image-size 7.5.0. Upstream 2026.11.5 still locks vulnerable node-forge
and PapaParse releases. Drop each change when upstream's lockfile has it.

The functional check (`platform/vaultwarden-functional-check TFC_SOURCE`) compares
the `index.html` served over CA-verified HTTPS with the built package, then runs
SSO, vault encryption, renewal, account disable/re-enable and restore in a
browser. It is synthetic proof and does not establish production cutover
readiness.

To change the client version, update the revision and hash in `web-source.nix`
together with `webvaultVersion`, redo the security patch and its `npmDeps` hash,
then rerun the check. The
[vulnerability scan](service-inventory.md#web-vault-packages) reads the new
lockfile: each finding needs its own exception again.
