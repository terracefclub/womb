# Final integration run, 2026-12-23 and 24

## What was run

Tree `f3e604e15a62f9757b8492ff3300f58c2878f138`, which is `trunk` at `9382a60`
(#217). The runs name `d66288e`, a local commit with the same tree made before
the merge. Website source and bundles: `tfc-website` `5a6ac00`.

Later merges (#219, #220, #222 and after) are **not** covered by this run, only
by their own pull request checks.

Each command went through the build farm:

```sh
tools/build-farm --env CHECK_TIMEOUT=14400 --env CHECK_BUILD_TIMEOUT=14400 \
  --env BUILD_LOCK_TIMEOUT=28800 <host> -- <command>
```

`$TFC` is a clean clone at `5a6ac00`; `$WEB` and `$CMS` are its release archives;
`$PREVWEB` and `$PREVCMS` are the `680ad56` archives.

"Under 60 s" means nothing was run again: Nix returned a result it had already
built from identical inputs, or the check only evaluates. The last column gives
for those rows only, an earlier run of the same check on an earlier commit of
this work, where one took longer.

| Command | Host | Result | Time | Earlier run |
| --- | --- | --- | --- | --- |
| `platform/production-check $WEB $CMS $TFC` | octopus | pass, under 60 s | 21 s | octopus 0af8fc2, 1469 s |
| `platform/production-identity-check $WEB $CMS $TFC` | octopus | pass, under 60 s | 16 s | octopus 0af8fc2, 1604 s |
| `platform/production-tls-check $WEB $CMS $TFC` | octopus | pass, under 60 s | 22 s | octopus 0af8fc2, 1721 s |
| `platform/check single-node` | sirver | pass | 65 s |  |
| `platform/production-promotion-check $WEB $CMS $TFC` | octopus | pass, under 60 s | 20 s | octopus 0af8fc2, 968 s |
| `platform/check relay` | sirver | pass, under 60 s | 15 s | sirver 0af8fc2, 85 s |
| `platform/check relay-peers` | sirver | pass, under 60 s | 16 s |  |
| `platform/check backup` | sirver | pass, under 60 s | 18 s | sirver 21ab556, 296 s |
| `platform/production-deploy-check $WEB $CMS $TFC $PREVWEB $PREVCMS` | octopus | pass, under 60 s | 39 s | octopus 21ab556, 992 s |
| `platform/check identity` | sirver | pass, under 60 s | 15 s | sirver 0af8fc2, 271 s |
| `platform/check identity-restore` | sirver | pass, under 60 s | 16 s | sirver 0af8fc2, 235 s |
| `platform/production-update-drill-check $WEB $CMS $TFC $PREVWEB $PREVCMS` | octopus | pass, under 60 s | 43 s | octopus 21ab556, 1387 s |
| `platform/check identity-upgrade` | sirver | pass, under 60 s | 23 s |  |
| `platform/website-check $WEB $CMS` | octopus | pass, under 60 s | 22 s | octopus 21ab556, 572 s |
| `platform/check vaultwarden-upgrade` | sirver | pass, under 60 s | 19 s |  |
| `platform/website-gateway-check $WEB $CMS $TFC` | octopus | pass, under 60 s | 17 s | octopus 21ab556, 245 s |
| `platform/vaultwarden-package-check` | octopus | pass, under 60 s | 11 s |  |
| `platform/vaultwarden-check` | octopus | pass, under 60 s | 16 s | octopus 21ab556, 103 s |
| `platform/vaultwarden-functional-check $TFC` | octopus | pass, under 60 s | 19 s | octopus 21ab556, 849 s |
| `platform/check documenso` | octopus | pass, under 60 s | 16 s |  |
| `platform/windmill-check $TFC` | octopus | pass, under 60 s | 15 s |  |
| `platform/windmill-roster-check $TFC` | octopus | pass, under 60 s | 17 s | octopus 21ab556, 901 s |
| `platform/windmill-mount-check` | octopus | pass, under 60 s | 12 s | octopus 21ab556, 238 s |
| `nix eval --raw --impure --file platform/windmill-sdk-module-check.nix` | octopus | pass, under 60 s | 8 s |  |
| `platform/check demos` | sirver | pass | 1419 s |  |
| `platform/monitor-check` | sirver | pass, under 60 s | 20 s | sirver 0af8fc2, 1326 s |
| `platform/monitor-observer-check` | sirver | pass, under 60 s | 19 s |  |
| `platform/run-check --impure --file platform/monitor-heartbeat-check.nix` | sirver | pass, under 60 s | 26 s | sirver 0af8fc2, 152 s |
| `nix eval --raw --impure --file platform/service-coverage-check.nix` | sirver | pass, under 60 s | 25 s |  |
| `nix eval --raw --impure --file infra/nixos/production-eval-check.nix` | sirver | pass | 953 s |  |
| `platform/monitor-services-check single-node` | sirver | pass, under 60 s | 21 s | sirver 0af8fc2, 247 s |
| `platform/monitor-services-check relay` | sirver | pass, under 60 s | 15 s | sirver 0af8fc2, 113 s |
| `platform/monitor-services-check identity` | sirver | pass, under 60 s | 19 s | sirver 0af8fc2, 384 s |
| `platform/monitor-services-check demos` | sirver | pass | 659 s |  |
| `platform/monitor-services-check vaultwarden` | sirver | pass, under 60 s | 17 s | sirver 21ab556, 150 s |
| `platform/windmill-functional-check $TFC` | sirver | pass | 897 s |  |
| `platform/run-check --keep-failed --impure --file platform/windmill-source-keycloak-check.nix --argstr tfcSource $TFC` | sirver | pass | 1528 s |  |
| `platform/run-check --keep-failed --impure --file platform/windmill-upgrade-check.nix --argstr tfcSource $TFC` | sirver | pass | 939 s |  |
| `platform/run-check --keep-failed --impure --file platform/windmill-source-install-check.nix --argstr tfcSource $TFC` | sirver | pass | 1081 s |  |
| `platform/run-check --keep-failed --impure --file platform/documenso-source-functional-check.nix --argstr tfcSource $TFC` | sirver | FAIL (see below) | 799 s |  |
| `platform/run-check --keep-failed --impure --file platform/documenso-upgrade-check.nix --argstr tfcSource $TFC` | sirver | FAIL (see below) | 660 s |  |
| `platform/monitor-services-check documenso` | sirver | pass | 1565 s |  |
| `platform/documenso-functional-check $TFC` | sirver | pass | 612 s |  |
| `platform/run-check --keep-failed --impure --file platform/windmill-ce-check.nix --argstr tfcSource $TFC` | sirver | pass | 914 s |  |
| `platform/monitor-services-check windmill --argstr tfcSource $TFC` | sirver | pass | 1109 s |  |

## Migration rehearsal (falcon, `d66288e`)

```sh
platform/nix-migration-prewarm <roots-dir> $TFC
platform/nix-migration-rehearsal --output <new-dir> --tfcSource $TFC
platform/nix-migration-local-offsite <debian.qcow2> <private-dir> 24022 --output <new-dir> --tfcSource $TFC
```

Plain: passed, 46 steps. Local off-site: passed, 46 steps, 2 snapshots read
back, store purged and off.

## Source image scans (falcon, `d66288e`)

`tools/source-image-scan-ci documenso <new-dir>` and the same for `windmill`,
with `NIX_CONFIG='builders ='`. Both passed with no unexcepted finding.

## Failures and what was done

| Failure | Cause | State |
| --- | --- | --- |
| `backup`: `role "community" does not exist` | The test did not wait for `postgresql.target` | Fixed, #217 |
| Documenso source image: 3 unexcepted findings | `axios` 1.20.0 and `domutils` 3.2.2 | Fixed, #217 |
| Migration rehearsal driver build timed out | The builder's hourly garbage collection removed an unrooted closure needed at evaluation | Fixed, #217 (prewarm roots) |
| CI could not fetch Debian patches (HTTP 503) | Upstream outage | Patches vendored, #217 |
| Documenso browser `create` cut off with exit 124 (octopus once, sirver twice) | The 240 s phase budget: the same phase passed in 87 s on falcon and 235 s on sirver, which stalls on disk I/O | Budget 600 s, #219 |
| Documenso upload step timed out; no upload request had left the browser (sirver; once on falcon with an intermediate version of the script) | **Inferred:** the file was chosen before the page was ready | #219 chooses again while no request is seen |
| `windmill-ce`, `documenso-functional` on octopus: service start timeouts | **Inferred:** slow disk on a loaded host; both passed on sirver | Not changed |
| Local off-site rehearsal stopped once at the Documenso sign-in page (falcon, `bef69dc`) | **Not known.** It ran beside a monitor check; the next run passed | Open |
| `windmill-functional-check` failed once on falcon before this run | **Not known.** The log is gone. The test now prints a safe summary; it passed on falcon and sirver | Open |
| sirver `/run/nix-builds` (40 GB tmpfs) filled up | Kept failed-build directories from these runs | Removed; do not use `--keep-failed` in series on sirver |

With the final form of #219 (`2bf01c0`), Documenso `functional`,
`source-functional` and `upgrade` passed on falcon and on sirver. The second
file choice did not happen in any of those six runs, so they do not show that it
repairs the upload failure.

## Found after the run

On 2026-12-24 two SQLite FTS5 advisories (CVE-2026-154739, -154740) made the
scan fail on every pull request. #220 patches SQLite
([audit](exceptions-audit-2026-12-23.md)). The copies inside Windmill's Bun and
Headscale's Go SQLite stay unpatched.

## Not verified

- No cloud host, lease, production host, real data or real email.
- Alerts are not delivered anywhere.
- The Frigate shutdown segfault fixed in #213 was never reproduced.
- Website, backup and deploy changes merged after `9382a60` were not part of this run.
