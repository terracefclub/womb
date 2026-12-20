# One-shot monitoring delivery

`tools/monitor_deliver.py` sends one batch from an existing evaluator or watcher
queue to a configured independent HTTPS receiver. It does not schedule itself or
start a service. The endpoint is configured by a protected file, pinned to an IP
address, and reached directly with certificate-verified TLS. The sender uses one
fixed POST path, does not follow redirects, and ignores proxy environment
variables. A private bearer file authenticates the sender; the receiver must
persist each event by its `event_id` before replying.

The private mode-0600 config has this exact schema:

```json
{
  "schema": 1,
  "host": "alerts.example.net",
  "address": "203.0.113.20",
  "port": 443,
  "caFile": "/etc/terrace-monitor/receiver-ca.pem",
  "bearerFile": "/etc/terrace-monitor/sender-token"
}
```

`host` is the TLS certificate name; `address` is its pinned IP and avoids DNS
resolution by the sender. Both files named in the config and the config itself
must be owner-only regular files with mode `0600` and one link. The CA file
contains the PEM trust anchor, and the bearer file contains only the bearer
value. Keep the config, token and CA material in the monitor's protected state
directory or another owner-only location. Never pass credentials in command-line
arguments or print them.

The receiver contract is a JSON POST to
`/v1/terrace-monitor/events`. The request body is
`{"schema":1,"monitor":"...","source":"evaluate|watch|probe","events":[...]}`.
A successful response must be HTTP 200 with a bounded `Content-Length`, no
transfer encoding, and exactly
`{"schema":1,"durable":true,"acceptedEventIds":[<same ordered IDs>]}`.
The sender only acknowledges local queue IDs after validating that exact receipt.
On timeout or any mismatch, queued events remain available for retry. A receiver
may have committed before its response was lost; it must treat duplicate event
IDs idempotently and return the same durable receipt on retry.

`tools/monitor_receive.py` provides the bounded one-shot acceptance and SQLite
ledger used by the loopback contract test. It is not an HTTP server and starts
no listener. A separately supervised endpoint can invoke
`accept_once(body, authorization, token=..., monitor=..., source=...,
database=...)` after authenticating its TLS connection, then send the returned
receipt only after the SQLite transaction commits and the database directory is
synced. The token, monitor and source are fixed for that endpoint; requests with
another scope are refused. Repeated IDs with identical content return the same
receipt without another row. A repeated ID with changed content rejects the
whole batch without committing new rows.

Enroll a probe-only observer with an `edge-` monitor label and
`source="probe"` on the receiver. Issue a dedicated bearer token for that
monitor and source. Use a separate local state and delivery configuration
from the host-health and watcher sources. The cadence wrapper selects
`probe` automatically with `--probe-only`. For a one-shot delivery,
pass `--source probe` with the same `edge-` label and probe state.

The database is a private mode-0600 SQLite file in an owner-only directory. The
receiver operator owns its backup and retention policy; the primitive retains
accepted events and has no automatic pruning. Keep the ledger for the configured
audit window and back up or export receipts before removing it.

One supervised invocation sends up to 128 queued events, with a 10-second
overall HTTPS deadline, shorter per-socket timeout, and bounded request and
response bodies. Larger queues drain over later invocations. It exits after one
request and never retries in the background. Run the CLI as a separate POSIX
process so its deadline has exclusive use of the real-time alarm. An external, separately hosted observer may
invoke it on its own schedule after operator review:

```sh
direnv exec . python3 -B tools/monitor_deliver.py \
  --state /var/lib/terrace-monitor/check.state --monitor app-checks \
  --source evaluate --config /etc/terrace-monitor/delivery.json

direnv exec . python3 -B tools/monitor_deliver.py \
  --state /var/lib/terrace-monitor/observer.state --monitor app-checks \
  --source watch --config /etc/terrace-monitor/delivery.json
```

The loopback integration test uses a temporary TLS certificate and this actual
one-shot SQLite acceptance function. It checks committed event payloads after a
receiver restart following lost acknowledgement, idempotent retry, rejection,
wrong receipts and request timeout. It sends no traffic outside loopback. The
strict receiver API has a separate schema and dedup test:

```sh
direnv exec . python3 -B tests/platform/test_monitor_deliver.py -v
direnv exec . python3 -B tests/platform/test_monitor_receive.py -v
```

This is a transport primitive and local contract test, not a deployed receiver or
an alerting policy. Endpoint provisioning, independent host placement, receiver
retention, operator notification channels and their availability still need
separate acceptance.
