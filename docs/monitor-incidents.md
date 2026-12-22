# Monitoring incidents and checker heartbeat

`tools/monitor_incidents.py` evaluates new observations from the
[HTTPS probe](https-probe.md) and the
[host health command](production-profile.md#host-health-check). It writes a
bounded JSON receipt with an event only when a signal opens or recovers. The
event has a stable incident identifier shared by its open and recovery events.
Repeating a failed check emits no additional event. A failure after recovery
opens a new incident. The first valid nonempty probe receipt establishes the
expected inventory. A known check missing from a later receipt opens an
incident for that check or leaves its current incident open. Added checks open
an inventory incident and are excluded until the inventory is reviewed. A
missing or malformed receipt opens a probe-input incident and preserves every
existing route incident. Host health is still evaluated.

Use one unique, log-safe monitor identifier and a protected state directory per
host and probe inventory. The collector supplies the freshly captured HTTPS
JSON and `terrace-production health` exit status from the same check cycle.
Pass only the exit status from the host command. The evaluator never reads its
diagnostic output or starts either check.

```sh
direnv exec . python3 -B tools/monitor_incidents.py evaluate \
  --monitor app-checks --state /path/to/private/check.state \
  --probe /path/to/new-probe-result.json --health-exit 0
```

Exit `0` from host health clears any held state. Exit `1` opens a host health
incident even during approved maintenance. Exit `3` means held timers with
remaining checks passing. Any other exit status is a host health incident.
HTTPS incidents are evaluated independently throughout.

An operator may supply `--approval /path/to/hold.json` with integer
`approved_at` and `expires_at` UTC epoch seconds. The window must be positive
and no longer than 24 hours. For example, `{"approved_at": 1800000000,
"expires_at": 1800001800}` permits a 30-minute hold measured from a fixed time.
The first observation of exit `3` latches the approval for that hold. A
missing, invalid or future approval cannot suppress the incident. Removing or
replacing a latched approval revokes it, and it cannot be rearmed until exit
`0`. An open host failure stays open while the host reports an unapproved or
expired hold. The hold stops suppressing incidents at the exact expiry time.

Run the observer independently with its own state. Give it the full evaluator
state file or a trusted copy of that file. The latest completed evaluation refreshes this
heartbeat even when its observations fail or a probe receipt is unavailable. A missing, invalid,
future-dated or old heartbeat can open an observer incident. Set the maximum
age to the approved sampling interval plus the allowed scheduling delay.
Trusted clock synchronization and timely receipt transfer are prerequisites.

```sh
direnv exec . python3 -B tools/monitor_incidents.py watch \
  --monitor app-checks --state /path/to/observer/observer.state \
  --heartbeat /path/to/observer/checker.state --max-age 180
direnv exec . python3 -B tests/platform/test_monitor_incidents.py -v
```

Both subcommands return `0` when they evaluate and save state, including when
a check fails, and `2` when inputs or state prevent the evaluation. Preserve
the same state file between runs. Overlapping evaluations of that state fail
with exit `2`, and changes to the probe inventory require a reviewed state
migration. Keep state files and per-check results in the appropriate trust
domain. Transition stdout goes to the calling tool. The tests use a temporary
JSON Lines sink and remove it at exit.

The atomic state file also holds a bounded `pending_events` queue. State
transitions and their events are committed by the same atomic replacement, so
a crash cannot commit one without the other. The queue is limited to 4 MiB and
4,096 events. Exceeding either limit makes evaluation exit `2` without changing
state. Existing callers still receive only new transition events on stdout.
Use the independent `drain` command to read the queue without running new
checks, then pass delivered event IDs as repeated `--ack-event ID` arguments
to remove them atomically. Acknowledgements for IDs not in the queue fail.
If delivery succeeds but acknowledgement is lost, drain may return the event
again. Consumers must deduplicate by `event_id`. Keep the state file protected
and back it up to an independent failure domain before relying on it for
recovery. Drain each watcher separately with `--source watch` and its own
state path. The queue stays local until a consumer delivers it. The
synthetic tests use a temporary JSON Lines sink and remove it at exit.

```sh
direnv exec . python3 -B tools/monitor_incidents.py drain \
  --monitor app-checks --state /var/lib/terrace-monitor/check.state
```

[Authenticated delivery](monitor-delivery.md) can send a batch to a configured
receiver. Production scheduling, independent journal replication, retention,
alert destinations and per-target backup diagnosis remain in
[Womb #106](https://github.com/terracefclub/womb/issues/106).

## Local units

`--units FILE` takes a JSON list of `{"unit": NAME, "state": ACTIVESTATE}` and
opens one `unit/NAME` incident for each unit that is not `active` or
`reloading`, with reason `unit_failed` or `unit_inactive`. A unit that was
reported before and is missing opens `unit_observation_missing`. With `--units`
the probe receipt and health status are optional. The
[host service](monitor-host.md) runs this on a timer.

## Local disk capacity

Use `--capacity` with the collector or evaluator on a production-profile host.
Enable it only after upgrading the watcher and delivery tool. Older validators
reject the extra state. Once enabled, sampling continues for that state even
if the flag is omitted. Use a fresh state only after draining the queue and
reviewing any open incidents. This is an on-demand check with no scheduler.

Every run measures bytes available to an unprivileged process on the local
filesystem containing `/var/lib`. It does not see nested mounts, external
storage or per-application quotas. Only a fixed subject and reason are sent.
The local JSON receipt includes total and available bytes, sample count,
status and an optional forecast. The state keeps at most 15 samples, at least
24 hours apart. A change of device or total capacity, or a gap over 48 hours,
starts a new series. Keep separate state per machine and filesystem.

After seven samples, a linear fit estimates daily depletion. The receipt gives
`days`, `earliest` and `latest` at current free space using a conservative
two-sided 95% slope interval. This assumes steady linear growth and independent
normal residuals with constant variance. The interval describes the fitted
rate. It cannot bound a sudden import, backup or restore. Estimates beyond
365 days are omitted. A rate interval including zero yields no forecast.

The host operator owns `host-capacity`. An approved restore hold never hides it.

- For `capacity_unavailable`, check mount health and the evaluator's access.
- For `space_low`, 10% or less is available. Pause optional imports, check
  backup and restore headroom, and expand capacity before resuming.
- For `space_forecast`, even the slow end of the fitted decline would exhaust
  space in seven days. Review recent growth and plan additional space.

Inspect the local receipt for changes of cause while an incident stays open.
Recheck after recovery. One incident remains open until a successful sample
clears both thresholds. Use the following synthetic checks from the Womb root.

```sh
direnv exec . python3 -B tests/platform/test_monitor_capacity.py -v
direnv exec . python3 -B tests/platform/test_monitor_collect.py -v
direnv exec . python3 -B tests/platform/test_monitor_deliver.py -v
```
