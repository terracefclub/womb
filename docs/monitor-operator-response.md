# Monitoring schedule and operator response

This is a proposed operating schedule for [Womb #106](https://github.com/terracefclub/womb/issues/106). The repository has one-shot probes, an evaluator, a heartbeat watcher and durable delivery primitives. This schedule needs an approved observer, per-host and per-surface inventories, protected receipt transport, a delivery route and a named responder for each duty role before use.

## Collection and ownership

Start with one local collection every three minutes for each production-profile host
and its reviewed probe inventory. Run public and origin checks from an
independent vantage. Keep private checks and their data on a separate trusted
vantage. Use the local [collector](monitor-collect.md) when HTTPS and that
host's health can be checked in the same cycle. Use only an approved status
source for any split-vantage deployment.

Allow up to 30 seconds of scheduling delay and 30 seconds to transfer a
completed receipt. The collector's subprocess bounds are 45 seconds for the
probe, 60 for host health and 10 for evaluation. Run the independent watcher
every minute with a 360-second maximum age. This leaves room for a cycle that
takes its full 115 seconds after a fast cycle. The watcher flags age at or
above the limit. A fresh heartbeat establishes that evaluation completed,
even if the checks inside it failed. Use synchronized clocks and test these
latencies on the selected hosts before relying on the thresholds.

For the separate [external probe scheduler](monitor-external.md) with mTLS
heartbeats, use five-minute cycles and a ten-minute age limit. Evaluate every
minute. A failing endpoint can still produce fresh heartbeats. A failed
delivery can also interrupt heartbeats. Check both queues and the receiver
before concluding the checker is down.

The duty roles below are proposed assignments. The **host operator** is the
first responder for their app or relay. The **backup operator** owns each
enabled repository and its recovery evidence. The **website release operator**
owns CMS deployments, migrations and lifecycle sweeps. The **edge or TLS
operator** owns the affected public or private route and its certificate. The
**monitoring operator** owns the independent checker, watcher and delivery
path. The **restore lead** coordinates a held restore with the host, backup
and release operators. Record a named primary and backup for these duties
before activation.

### Evaluator and watcher events

| Signal | First responder | First checks and recovery evidence |
| --- | --- | --- |
| `host-health` with `host_failed` or `host_unavailable` | Host operator | On the affected host run `sudo -n terrace-production health`, `terrace-production status` and `systemctl --failed`. Check adoption, the failed or inactive unit, app identity readiness and backup age from the report. If health times out or the host cannot be reached, compare the independent HTTPS result and checker heartbeat, then follow the host access runbook. Verify a fresh successful health result and the affected route. |
| `host-health` with `hold_unapproved` or `hold_expired` | Restore lead | Check the current restore step, both hold groups on the app, the single backup hold on the relay and the approved deadline. Follow the restore-promotion gates before arming timers. The hand backup and checks precede `arm-timers`. The app sweep stays held until the separate in-service gate. Confirm the expected services, timer state and next run after promotion. |
| `https/<surface>/<id>` with an HTTPS failure or missing observation | Operator for the affected route | Compare the reviewed expected response for that surface. A public failure with origin passing points to the edge, DNS or CDN. An origin failure goes to the host operator. For private checks, verify the trusted vantage and the intended route. A protected path unexpectedly returning success needs immediate access review. Verify that the same vantage sees the expected response again. |
| `https/<surface>/<id>` with a TLS reason | Edge or TLS operator for the affected certificate | Identify whether the leaf is served at the edge or origin, then check the certificate name, chain, expiry and clock. The HTTPS warning window defaults to 14 days. Check the applicable renewal or manual-certificate procedure and verify the served leaf from the same vantage. [TLS operations](tls.md) |
| `probe-input` | Monitoring operator | Check the one-shot exit, timeout and reviewed probe inventory. Compare the current input with the expected inventory and review any change before migrating state. Confirm the next complete receipt contains every expected observation. |
| `checker-heartbeat` | Monitoring operator | Check watcher and checker clocks, process completion and receipt transfer from the separate vantage. Check the affected host through the approved independent route. Confirm a newly completed receipt reaches the watcher within the age limit. |
| `host-capacity` when enabled | Host operator | Verify the sampled filesystem contains the intended `/var/lib`. Inspect mount health, recent growth and backup or restore headroom. Pause optional imports when space is low and confirm a fresh sample clears the thresholds. [Capacity details](monitor-incidents.md#local-disk-capacity) |
| Queued events or a failed delivery invocation | Monitoring operator | Inspect the protected queue and receiver receipts. Replay the same event IDs after transport recovery and acknowledge only accepted IDs. The receiver operator verifies persistence and deduplication before declaring delivery recovered. [Delivery contract](monitor-delivery.md) |

## Native schedules and signals needing separate collection

These are the shipped defaults. The calendar entries have no explicit timezone,
so use the host's configured timezone and inspect actual next and last starts
with `systemctl list-timers --all` before scheduling maintenance. Host-specific
overrides, clock changes and catch-up after downtime can move starts. The
start-window check includes randomized delay and accuracy. Job runtime is a
separate constraint.

| Native job | Default timing |
| --- | --- |
| App Keycloak readiness | Starts two minutes after boot and repeats one minute after activation, with a ten-second service timeout. Host health checks that it completed successfully. |
| App temporary administrator check | Starts ten minutes after boot and repeats every 15 minutes. |
| App and relay TLS check | Runs one hour after the timer starts and daily, with up to one hour of randomized delay and persistent catch-up. |
| App and relay backup | Daily, 03:15–03:26 including jitter and accuracy. Persistent, with a six-hour service start timeout. |
| App and relay backup freshness | Hourly and persistent. `terrace-backup age` fails on a missing, invalid or future success timestamp, or when any enabled target's last success is **older than 26 hours**. Exactly 26 hours still passes. The aggregate health command also calls this check directly when backup timers are released. |
| App and relay Restic integrity check | Sunday, 05:30–06:01 including jitter and accuracy. Persistent, with a six-hour start timeout and a default 5% data subset. |
| App CMS lifecycle sweep | Daily, 03:30–03:31 including accuracy. Persistent, with a 150-second start timeout. A sweep queued during migration is ordered after it, and its condition skips a sweep if it still sees migration active. |
| App CMS migration | Explicit operation only, with a 180-second start timeout. There is no periodic migration or missed-calendar alert. The CMS and website require the marker for the running release before serving. |

The last scheduled backup start precedes the first sweep start by four
minutes. A backup can still be running when either the sweep or the Sunday
integrity check starts. Backup and integrity check contend on a common lock
with a one-hour wait. If an integrity run stops before it opens a target, its
per-target metrics can still show the previous success. Check the unit result
as well. A long-running backup can cross the 26-hour freshness threshold
before it finishes. Treat that as an overdue backup while establishing its
progress. [Timer windows](maintenance-collisions.md) · [Backups](backups.md)

Start with these read-only checks on the affected host.

```sh
systemctl list-timers --all 'terrace-*.timer'
systemctl show -p ActiveState -p Result -p ExecMainStatus \
  terrace-backup.service terrace-backup-check.service terrace-backup-freshness.service
sudo -n terrace-backup age
```

The website release operator can inspect `terrace-cms-migrate.service` and
`terrace-cms-sweep.service` with the same properties. Keep journal excerpts in
the operator's protected workspace and use fixed subjects and reasons in
delivery receipts.

The current aggregate host-health evaluator has no separate incidents for the
jobs below. In particular, it checks timer activity alongside backup age and
app readiness. A failed integrity check, or one with no success for nine days
by default, fails the backup age signal and therefore host health, without an
incident of its own. A failed sweep can leave aggregate health green, and an old successful identity probe can still pass its readiness
check. The following rules are proposed for additional collection. Scope
each event to the host and, where applicable, the enabled target.

| Proposed signal | First responder | Trigger and response |
| --- | --- | --- |
| Backup failed or overdue | Backup operator | Use the latest backup unit result and per-target success and last-run metrics. A known failed attempt needs review promptly, even while the prior backup is fresh. An absent or stale success follows the native 26-hour rule. Check the timer or restore hold first, then inspect the failed target, lock holder, staging space and repository access. After an approved retry, verify the target's new success and snapshot. |
| Integrity failed or overdue | Backup operator | Check the unit result and the target's `terrace_backup_check_last_ok` and `terrace_backup_check_last_success_timestamp_seconds`. Review an explicit failed check or a unit failure immediately. Propose eight days since the last successful check as the age threshold, leaving a day beyond the weekly schedule for jitter and runtime. A target with no integrity baseline needs a first successful check before monitoring acceptance. Check for lock contention and storage or data errors. Preserve verified recovery points and use the approved integrity and restore procedures before considering any repair or prune. Verify a successful check for the affected target. |
| Identity readiness stale or temporary administrator check failed | App host operator, with the identity operator | Compare the readiness unit's last completed monotonic timestamp with the current boot. Propose five minutes without a completed readiness check after startup acceptance. Inspect the probe and Keycloak/database state. For the temporary administrator unit, follow the identity runbook to verify named access and close the temporary recovery window. Require a fresh passing readiness check and a passing temporary administrator check as applicable. [Identity administration](identity-admin.md) |
| Sweep failed or missed | Website release operator | Check the sweep unit result, its last actual execution and the service hold. Propose review when a scheduled sweep has no successful execution within 30 minutes of its latest expected start on an in-service app. A skipped sweep during migration is not a successful execution. Check migration state and any queued or running jobs, then use the lifecycle procedure for an approved catch-up after the gate opens. Verify a completed sweep. |
| Migration fails or app release remains gated | Website release operator | Check the migration result during the approved deployment. At the end of that window verify the running release's migration marker, CMS and website activity, and route results. Inspect the failed unit and any active CMS operator tool or migration job before following the deployment runbook. After remediation, verify the correct marker, active services and successful origin checks. [Host updates](host-updates.md) |

During an approved restore hold, track the held jobs against the named restore
lead and the fixed expiry instead of applying the ordinary missed-run rule.
Exit `3` can suppress only the aggregate host hold incident during a valid,
latched approval. Failed health, HTTPS and checker outages remain visible.
Expiry is a handoff to the restore lead, not permission to arm a timer or
prune a repository. [Restore promotion](restore-promotion.md) · [Incident semantics](monitor-incidents.md)

## Offline verification

`python3 -B tests/platform/test_monitor_maintenance.py -v` reads the shipped
timer defaults and Nix unit settings, then exercises native backup-age and
health logic with synthetic clocks and unit state. The test covers the
26-hour boundary, the integrity-failure host incident, and expiry of an approved
restore hold. It uses no deployed services or notification endpoints.
