# Offline monitoring drill

Run from the Womb checkout with Python, OpenSSL and loopback sockets.

```sh
direnv exec . python3 -B tests/platform/test_monitor_drill.py -v
```

The collector invokes the [production HTTPS probe](https-probe.md) against a
loopback TLS origin. The evaluator writes the real event queue. The delivery
CLI sends to a second loopback TLS listener that calls the production receiver
and persists accepted events in a private temporary SQLite ledger. A separate
watcher process reads an explicitly published copy of checker state and has its
own state and delivery scope.

| Injected failure | Expected opening |
| --- | --- |
| Fixture app returns HTTP 503 | `https/origin/ready` reports `https_failed` |
| Approved restore hold reaches its expiry while health still returns 3 | `host-health` reports `hold_expired` |
| Host health returns 1 for a synthetic overdue backup | `host-health` reports `host_failed` |
| Checker stops publishing and its last receipt reaches the age limit | `checker-heartbeat` reports `heartbeat_stale` |

The drill repeats each failed observation and requires exactly one opening
and one recovery with the same incident ID. It checks the eight unique events
in durable storage, the drained queues, and heartbeat recovery only after a
new receipt reaches the observer.

The health subprocess supplies contract-level exits. The app is a fixture
handler, and the clocks are advanced deterministically. The watcher is
independent in process and state on the same test host. Receipt handoff is a
local copy, so remote failure domains and authenticated heartbeat transport
remain separate acceptance checks. The test uses temporary fixture credentials
and removes its listeners and private files at exit. Delivery ends in the
loopback ledger. [Incident semantics](monitor-incidents.md) · [Delivery contract](monitor-delivery.md)
