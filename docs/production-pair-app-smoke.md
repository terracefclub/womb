# Production app and backup smoke test

Run this on the configured Linux builder with its shared build lock. Use the
verified release archives and checkout matching `platform/website-release.json`
(archives and, under `identity`, the realm producer files). The test reads the pinned files directly.
It does not use a provider token, an existing secret store, or a running server.

```sh
export WEB_ARCHIVE CMS_ARCHIVE TFC_SOURCE
nix build --impure --no-link --option builders "" --max-jobs 2 --cores 3 \
  --timeout 1200 --expr '
    import ./infra/nixos/pair-app-probe-vm.nix {
      webArchive = /. + builtins.getEnv "WEB_ARCHIVE";
      cmsArchive = /. + builtins.getEnv "CMS_ARCHIVE";
      tfcSource = builtins.getEnv "TFC_SOURCE";
    }'
```

All three inputs must be absolute paths. Neither app VM has a VLAN interface.
Its disposable CA, escrow identity and SSH fixtures are test material in the
Nix store. Never use them for another purpose. Service credentials and
synthetic users are generated inside the guest. Keep build logs private.

The test runs the same adoption and writer checks as the paired controller,
including real unadopted status output. It signs the synthetic users in through
Keycloak, checks the private member routes, publishes and rereads a CMS edit,
and verifies access to a private upload. It holds maintenance timers, quiesces
the app, captures one encrypted snapshot over loopback SFTP while PostgreSQL
can still dump, then stops PostgreSQL. A separate copy of the repository must
restore every file named by the producer with matching hashes, including the
original upload. No held writer may change state during verification.

The test then starts a blank second app with a distinct boot and SSH identity.
The held original re-encrypts the synthetic secret envelope for that identity.
A private test share transports the encrypted repository, ciphertext, public
key and digest receipts. The original shuts down before the replacement imports
the repository. The fixture substitutes local endpoints and approvals for the
provider inventory and independent review.

The replacement runs the production restore adapter over pinned loopback SSH.
The reported duration covers the adapter call. After it returns, the test checks
the writer holds and identity service, then rereads the CMS edit, upload,
signing identity and member identity. All four digests must match the original.
The replacement shuts down after the checks.

Test relay identity continuity separately with the [Linux peer smoke
test](production-pair-peer-smoke.md). Only the [supervised live
pair](production-pair-live.md) exercises two-region transfer, the independent
reader and provider retirement and replacement.
