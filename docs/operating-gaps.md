# Operating practice gaps

Read on 2026-12-22 against a longer-running reference estate that the owner
pointed to as an example of well monitored operations (Kubernetes, Prometheus,
Alertmanager with a push channel, a shared build queue). Womb does not need its
stack; the list is about practices. Nothing here is a deployment approval.

| Practice in the reference | Womb today | Next step |
| --- | --- | --- |
| Alerts reach a person through a push channel | Events are queued and can be delivered to an HTTPS receiver; no receiver that notifies anyone exists | Owner chooses the channel and responder ([#106](https://github.com/terracefclub/womb/issues/106)) |
| An always-firing watchdog and a staleness alert on the alert pipeline itself | Host heartbeats and a [silent-host observer](monitor-host.md#observer-and-dead-man-check), proven in VMs, not deployed; nothing watches the observer | Run it on separate hardware |
| Daily digest of everything still firing | None; each incident is sent once | Add to the receiver when it exists |
| Every app is linted for a scrape, dashboard and backup entry | [Service coverage](service-lifecycle.md) holds backups and requires one monitoring switch to cover every inventoried service | Keep `platform/monitor-units.nix` current |
| Alert rules have their own tests | `platform/monitor-check` and `monitor-services-check` fail and recover units | Add a case with each new signal |
| Stale scheduled jobs are detected | Backup age and writer timers in `terrace-production health`; a job that fails opens `unit/failed-units`, one that never runs is caught only for writer timers | Freshness records for certificate and sweep jobs |
| Metrics, logs and dashboards with retention | Backup textfile metrics and the journal; no collector, retention policy or dashboard | Decide after sizing (G-9) |
| One table of gates, each with the command that checks it | Commands are spread over runbooks | Add a gate table to the owner runbook |
| Failure patterns recorded with the alert that sees each | Past failures are prose in backlog and runbooks | Start the table with the first live incident |
| CI renders and validates infrastructure | GitHub Actions runs script tests only; Nix evaluation and VM checks are run by hand on a builder | Self-hosted or scheduled builder job; `tools/build-farm` covers manual runs |
| CI picks up new test files | The list in `.github/workflows/checks.yml` is maintained by hand | Discover tests, or fail on an unlisted file |
| Heavy jobs share a queue that shows its holder | Per-builder `BUILD_LOCK`; `tools/build-farm --status` shows load, disk and who holds or waits for the lock | None |
| Heavy jobs start only with room | `platform/heavy-room` before `tools/build-farm` commands, the tool builds, every `run-check`, the rehearsal drivers' guests and the stock-image fixtures (`nix` typed by hand is not covered) | The check scripts' figures are estimates from guest memory; replace them with measured peaks |
| A run that loses its memory to others says so | The host steps, the installation and lease steps before them, and the rehearsals name the largest outside process (`infra/nixos/user_memory.py`, [proof](production-demo.md)) | Check scripts that only build are not watched; `heavy-room` looks before them |

## Website sandboxes and import scan (2026-12-29)

Closed: what the host starts in a sandbox (release, check) runs in its cgroup,
under its memory limit; each sandbox runs in its own user namespace
([website environments](website-environments.md), proven by
`platform/website-sandbox-hosted-check`); two pull requests of one branch each
keep their own hosted sandbox (website workflow, tested with stand-ins for
GitHub); the hosted-export scan finds the WordPress and base64 forms described in
[hosted import](hosted-import.md).

Still open:

| Gap | Next step |
| --- | --- |
| A sandbox shares the host's kernel and Nix store, so it is not a virtual machine boundary | Keep sandboxes on a machine that carries nothing else |
| The WordPress import's credential scan is a detector with known misses (website `docs/wordpress-import.md`), has not run on a real export, and production's release pin does not have it | Run the real export through `plan` and review it; promote the pin |
| No hosted sandbox machine exists, so the website workflow has never created a sandbox from GitHub | When a machine exists ([runbook](owner-runbook.md) 6.37), also try two pull requests of one branch |
| The scan is a set of patterns; its known misses are in [hosted import](hosted-import.md) | Read the code of every planned script and flow |

## Membership flow (2026-12-30)

The repository's [membership flow](membership-roster.md) reads a signed document
and adds one roster row, even when Documenso repeats the delivery. It is tested
with stand-ins only and is not deployed.

| Gap | Next step |
| --- | --- |
| The payment email is unfinished: its script has no payment link to put in the message, and the flow skips the step | Choose the links, connect the member to the step, and add a record of sent emails so a repeated delivery cannot send twice |
| Terrace's Windmill worker cannot reach Documenso or Google | Allow only those addresses when the flow is deployed |
| Never run against real Documenso, Google Sheets or the real signing template | Rehearse with a disposable document and spreadsheet ([prerequisites](membership-roster.md#cutover-prerequisites)) |
| Job history keeps each delivery's names, addresses and signing tokens for 30 days ([details](membership-roster.md#what-job-history-keeps)) | Set a shorter `retention_period_secs` before deploying the flow, after fixing the next row |
| A promotion compares every completed Windmill job before and after the move, so jobs that reach the retention limit in between would look like lost data and roll it back. This already applies at 30 days, to any host with history that old. Found by reading `platform/nix-promotion/promote.py`, not reproduced | Compare only jobs that stay inside the limit, or pause the cleanup during a move |
| The hosted workspace has its own version of the flow, not examined | Compare it with this one before switching |
