# Production pair writer hold

`infra/cloud/rehearsal_pair_hold.py` provides a read-only verifier for the
original app and relay after their final backups. It uses fresh provider
inventory to check the exact original server and IPv4 IDs against the lease
baseline, then connects only with the approved installed SSH pins. The provider
inventory function must run in-process with the current operation's deadline
and cancellation policy. It must be callable while the retirement gate holds
the lease lock. The existing provider binding CLI takes that lock itself.

1. Quiesce the original roles and finish the backups using the
   [restore promotion procedure](restore-promotion.md). Keep PostgreSQL
   available for the final app dump. After both final backups, stop the
   remaining app database, writer units, timers and production targets before
   asking the verifier to record the hold.
2. In `check-before-retire`, call
   `record_after_backup(call, originals, capture, snapshots)` with the
   captured synthetic state and the two exact snapshots. The verifier writes
   an exclusive private `production-pair-original-hold.json`. The workflow
   still requires the independent full snapshot read and reconciliation.
3. Use `confirm_original_hold(call, originals)` for the workflow recheck.
   Pass `retirement_check(call)` to `ProductionProvider.retire` for the final
   check under the lease lock. Both checks repeat the pinned observations.
   The retirement check also requires the saved recovery proof to match the
   recorded snapshots and capture.

The verifier checks the installed boot ID and current and booted NixOS
system, inactive production targets, writers and timers, zero service PIDs and
empty service cgroups when present, and no queued jobs for those units.
A completed, process-free PostgreSQL or Keycloak setup oneshot may be
`active (exited)`. The verifier compares systemd's reported transition
timestamps between observations and rejects a changed boot or host identity.

Each probe is a point-in-time observation. Continuous write exclusion and
reboot fencing require separate controls that preserve the verification path.
The independent reader reconciles the captured application data against the
snapshots.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_hold.py -v
```

The test uses local systemd command substitutes and a synthetic provider and
SSH runner. It also calls the real locked retirement gate with that fixture
to check that a stale or invalid hold produces no provider delete.

The [production promotion drill](restore-promotion.md#5-the-promotion-drill)
separately runs the exact shell probe against real Linux systemd on the
original app after the final backup and on the restored relay after its reboot.
It rejects an active target, waits for maintenance jobs to finish after
stopping their timers, then requires two matching observations. The original
relay is deliberately lost. The drill invokes the probe inside the guests.
A locked remote check of both original hosts over SSH during cloud retirement
remains untested.
