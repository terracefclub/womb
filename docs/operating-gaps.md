# Operating practice gaps

Read on 2026-12-22 against a longer-running reference estate that the owner
pointed to as an example of well monitored operations (Kubernetes, Prometheus,
Alertmanager with a push channel, a shared build queue). Womb does not need its
stack; the list is about practices. Nothing here is a deployment approval.

| Practice in the reference | Womb today | Next step |
| --- | --- | --- |
| Alerts reach a person through a push channel | Events are queued and can be delivered to an HTTPS receiver; no receiver that notifies anyone exists | Owner chooses the channel and responder ([#106](https://github.com/terracefclub/womb/issues/106)) |
| An always-firing watchdog and a staleness alert on the alert pipeline itself | [External observer](monitor-external.md) and heartbeat are built, not deployed | Run it on separate hardware |
| Daily digest of everything still firing | None; each incident is sent once | Add to the receiver when it exists |
| Every app is linted for a scrape, dashboard and backup entry | [Service coverage](service-lifecycle.md) holds backups; [host monitoring](monitor-host.md) follows the production writer list. The all-services profile (Documenso, Windmill, Vaultwarden) has no alerts | Enable `terrace.monitor` for those hosts when they get a production role |
| Alert rules have their own tests | `platform/monitor-check` fails and recovers every production service | Add a case with each new signal |
| Stale scheduled jobs are detected | Backup age and writer timers in `terrace-production health`; a job that fails opens `unit/failed-units`, one that never runs is caught only for writer timers | Freshness records for certificate and sweep jobs |
| Metrics, logs and dashboards with retention | Backup textfile metrics and the journal; no collector, retention policy or dashboard | Decide after sizing (G-9) |
| One table of gates, each with the command that checks it | Commands are spread over runbooks | Add a gate table to the owner runbook |
| Failure patterns recorded with the alert that sees each | Past failures are prose in backlog and runbooks | Start the table with the first live incident |
| CI renders and validates infrastructure | GitHub Actions runs script tests only; Nix evaluation and VM checks are run by hand on a builder | Self-hosted or scheduled builder job; `tools/build-farm` covers manual runs |
| CI picks up new test files | The list in `.github/workflows/checks.yml` is maintained by hand | Discover tests, or fail on an unlisted file |
| Heavy jobs share a queue that shows its holder | Per-builder `BUILD_LOCK`; `tools/build-farm --status` shows load and disk, not the holder | Show the lock holder |
