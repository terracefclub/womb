# Same-cycle local monitor collector

`tools/monitor_collect.py` runs the repository HTTPS probe and then
`terrace-production health`, passing both results to
`tools/monitor_incidents.py evaluate` in one local cycle. It accepts only the
fixed probe, health, and evaluator programs; it does not accept command strings
or arbitrary command arguments. A non-root operator needs noninteractive
permission for the one fixed read-only health command, or may run the collector
as root.

```sh
python3 -B tools/monitor_collect.py \
  --monitor app-checks --state /var/lib/terrace-monitor/check.state \
  --scope independent --config /etc/terrace-monitor/https-checks.json
```

Add `--capacity` on a local app or relay collector to enable
[capacity sampling](monitor-incidents.md#local-disk-capacity) for its state.
It measures the filesystem containing the evaluator's own `/var/lib`. Run
the independent watcher elsewhere. Its disk does not represent the app.

Keep the configuration and state in protected paths. The state directory
should be owned by the operator (or root when run as root) and mode `0700`;
state files and the collector lock are private. The collector holds a
nonblocking per-state lock across the whole probe, health and evaluation cycle;
an overlapping run exits without touching monitor state. Probe stdout is
validated in memory and never forwarded. Health stdout and stderr are
discarded. The collector creates the probe receipt only for the current
invocation, in a private `0700` temporary directory as a `0600` file, then
removes it. A missing or invalid config, timeout, non-0/1 probe exit, partial
or inconsistent output, invalid UTF-8, or temporary write failure is passed to
the evaluator as a missing receipt. The collector still runs the health check;
a missing or timed-out health command is passed as an unavailable exit status.
Neither failure can reuse an older receipt or produce a healthy result.

The probe has a 45-second overall deadline (its individual checks are bounded
by five seconds), health has a 60-second deadline, and evaluation has a
10-second deadline. The collector returns `0` only when the evaluator completes
with a valid result; evaluation incidents are carried in that JSON result. It
returns `2` when a local step cannot be completed. This is not an independent
watcher for an absent host; use `monitor_incidents.py watch` from another
failure domain for checker heartbeat monitoring.

Run the fully mocked tests with:

```sh
python3 -B tests/platform/test_monitor_collect.py -v
```

Tests use synthetic JSON and mocked subprocess results. They do not access a
real network, invoke `terrace-production health`, call a provider, or deliver
alerts.

## Offline checker dropout drill

Run the drill from a clean checkout with:

```sh
direnv exec . python3 -B tests/platform/test_monitor_collect.py -v \
  MonitorCollectorTests.test_checker_dropout_and_recovery_drill
```

It runs the collector, evaluator and watcher with mocked HTTPS and host-status
results and a synthetic clock. The watcher reads a copy in a separate directory.
The drill pauses collection, checks for a single stale-heartbeat incident at the
age limit, then resumes the checker while the route failure and expired hold are
still active. It verifies six open and recovery events in a temporary JSON Lines
sink, including matching incident IDs and no duplicate events. The fixtures,
state and sink are removed at exit. Deployment, receipt transport and live
delivery require separate verification in [Womb #106](https://github.com/terracefclub/womb/issues/106).
