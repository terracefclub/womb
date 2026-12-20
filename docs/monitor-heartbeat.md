# Transient pair heartbeat

`tools/monitor_heartbeat.py` accepts a synthetic heartbeat for one approved
temporary pair and records its highest sequence and observation time in a
private durable state file. The envelope contains only schema, monitor label,
pair run, sequence and timestamp. No host names, addresses, member data or
notifications are involved.

The caller supplies the pair's approved `not_before` and `expires_at` window.
Before start, evaluation reports `not_started`; while active, it reports
`missing`, `fresh`, `stale`, `future` or `invalid`; at and after expiration it
reports `expired` and deliberately stops treating the absent transient pair as
a monitoring failure. A heartbeat can be accepted only while that window is
active, and its observation time must be within the window and no later than
receipt time. Freshness uses `now - observed_at < max_age`.

Acceptance is serialized by an owner-only lock and atomically fsyncs an
owner-only state file before returning `accepted`. Sequence numbers must rise
strictly and observed times cannot move backwards. Replays, scope changes,
corrupt state and failures before replacement leave the receipt unchanged.
A directory sync failure after replacement can leave a visible new receipt
without a durable acknowledgement.
The caller must treat a failed acceptance response as unaccepted and retry only
with the same sequence or a higher sequence after it has checked the durable
receipt; the receiver will reject a sequence already committed before a lost
response.

Run synthetic tests with:

```sh
direnv exec . python3 -B tests/platform/test_monitor_heartbeat.py -v
```

These tests cover fresh and stale heartbeats, missing state, pre-start and
post-expiry behavior, late delivery, replay, scope mismatch, corruption and a
simulated durable receiver write failure. They do not open a network listener
or generate external alerts.

For an independently hosted observer and checker, use the
[mTLS heartbeat transport runbook](monitor-external.md#checker-heartbeat-across-hosts).
