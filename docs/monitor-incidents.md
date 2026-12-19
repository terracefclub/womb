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

Run the observer independently with its own state. Give it the checker state
file or a trusted copy of the receipt envelope containing `version`, `mode`,
`monitor` and `observed_at`. The latest completed evaluation refreshes this
heartbeat even when its observations fail or a probe receipt is unavailable. A missing, invalid,
future-dated or old heartbeat can open an observer incident. Set the maximum
age to the approved sampling interval plus the allowed scheduling delay.
Trusted clock synchronization and timely receipt transfer are prerequisites.

```sh
direnv exec . python3 -B tools/monitor_incidents.py watch \
  --monitor app-checks --state /path/to/observer/observer.state \
  --heartbeat /path/to/observer/checker-receipt.json --max-age 180
direnv exec . python3 -B tests/platform/test_monitor_incidents.py -v
```

Both subcommands return `0` when they evaluate and save state, including when
a check fails, and `2` when inputs or state prevent the evaluation. Preserve
the same state file between runs. Overlapping evaluations of that state fail
with exit `2`, and changes to the probe inventory require a reviewed state
migration. Keep state files and per-check results in the appropriate trust
domain. Transition stdout goes to the calling tool. The tests use a temporary
JSON Lines sink and remove it at exit.

The evaluator commits state before writing stdout. A crash or sink failure
between these steps can lose delivery. Reliable external delivery needs its
own durable queue and deduplication by event identifier. Production
scheduling, authenticated receipt transport, retention, alert destinations and
individual capacity or backup diagnosis remain in
[Womb #106](https://github.com/terracefclub/womb/issues/106).
