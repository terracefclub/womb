# Offline maintenance signals

`tools/monitor_maintenance.py` reads a captured native backup metrics file and,
for the app, captured systemd unit properties. It prints one bounded JSON
receipt with fixed signal names and outcomes. Its scope is offline evaluation.
The [operator runbook](monitor-operator-response.md) assigns response duties.
Scheduling, incident state and delivery remain separate from this command.

## Input contract

For a relay fixture, supply the native `terrace_backup.prom` textfile from the
sample and its capture time as Unix epoch seconds.

```sh
python3 -B tools/monitor_maintenance.py \
  --role relay --as-of 1800000000 --metrics /path/to/fixture/terrace_backup.prom
```

An app can add `--secondary` when the secondary repository is in its reviewed
target set. Supply `--monotonic-usec` as well as the epoch clock, and pass
`--identity-show` and `--sweep-show` for the two app observations. The
monotonic clock and both observations must come from the same host, boot and
capture cycle. Capture the clock after sampling the properties. Keep those
provenance checks with the caller because the property export itself has no
boot identity.

Use the exact `key=value` properties from `systemctl show --all` for
`terrace-identity-health.service` and `terrace-cms-sweep.service`. File order
does not matter.

```text
Id=terrace-identity-health.service
LoadState=loaded
ActiveState=inactive
Result=success
ExecMainExitTimestampMonotonic=920000000
```

The collector accepts bounded regular files with a final newline and rejects
symlinks, duplicates and group- or world-writable evidence. It understands
the six native backup metrics and only the fixed `primary` and `secondary`
target labels. A malformed or out-of-scope metrics receipt makes the target
signals unavailable. A missing gauge makes its corresponding observation
unavailable. Invalid unit evidence affects only that unit's signal.

## Receipt interpretation

| Signal | Outcomes |
| --- | --- |
| `backup-freshness/<target>` | `stale` for a success older than 26 hours, `never_succeeded` when the native timestamp is zero, or `ok`. |
| `integrity-freshness/<target>` | The same states using an eight-day limit. |
| `backup-result/<target>` and `integrity-result/<target>` | `ok` for a recorded success flag. `last_failed` for a zero flag with a recorded prior success. `unknown` when both gauges are zero, since the native writer uses that pair before any attempt and after a failed first attempt. |
| `identity-readiness` | `stale` when the last completion is more than five minutes old in the same boot, `last_failed` for a failed unit or unsuccessful result, `pending` before a completed run or during a current invocation, or `ok`. |
| `cms-sweep` | `last_failed` for a failed unit or unsuccessful result. A systemd `exec-condition` result without a failed state reports `skipped`. A pending invocation or missing initial completion reports `pending`. A successful idle unit reports `ok`. |

Each signal can report `unavailable`. Future job timestamps and inconsistent
gauges receive that treatment. Exit zero means the command emitted a receipt,
including receipts with failing or unavailable observations. Invalid role
or clock arguments exit two.

Freshness and last result are independent. A recent earlier backup can leave
freshness green while the latest attempt failed. Native metrics are updated
only after a target is processed, so the operator still checks backup and
integrity service results for failures before a target is reached. Sweep
metadata gives the unit result, while the calendar and operator's migration or
restore hold establish whether a run was missed.

Run the offline regression from the checkout.

```sh
python3 -B tests/platform/test_monitor_maintenance_signals.py -v
```

The fixtures generate Prometheus text through the actual backup metrics
writer and feed synthetic systemd property exports to the collector.
