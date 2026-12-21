# External monitoring deployment

This runbook connects the repository's one-shot HTTPS probe to its incident
evaluator and protected delivery path. It describes the deployable monitoring
layer; it does not install a scheduler or leave a service running. The external
observer must be separately hosted and supervised by its operator.

## Acceptance before activation

The [two-host VM proof](#two-host-vm-proof) passed on 2026-12-20 with
synthetic endpoints. Keep the live schedule off until the operator records
these checks for the intended deployment.

- [ ] Name the service owner, primary responder and backup. Place the checker
  outside the service's failure domain. Assign a separate heartbeat watcher,
  an owner for the receiver, a supervision window and a shutdown time.
- [ ] Record the reviewed inventory revision, destinations, expected status
  codes and certificate trust. Keep private checks on a trusted network.
- [ ] Provision a dedicated credential for each monitor and event source.
  Verify the receiver's TLS identity, retry with the same event IDs and check
  the durable ledger. Agree on rotation, incident retention and escalation.
  The [receipt tool](monitor-delivery.md) needs a separately operated HTTPS
  server and a route to a named responder.
- [ ] Use the [foreground command](#external-observer-duties) with `--once`
  on an approved synthetic route. Keep the same private state, inventory
  and absolute expiry for all four cycles. Start healthy, serve two
  consecutive unexpected statuses, then restore the expected response.
  Verify a single opening and a single recovery reached the responder's
  test destination. Verify the pending queue drained.
- [ ] Exercise [checker loss](#checker-heartbeat-across-hosts) inside the
  same active window. Require one stale opening and one recovery after
  restart. Confirm the responder can follow the [response procedure](monitor-operator-response.md).
- [ ] Stop the exercise, verify its ports and processes have closed and
  retire test credentials and synthetic state according to the agreed
  retention policy. Record failures before repeating acceptance.

## Prepare a probe inventory

Create a private, reviewed JSON inventory on the observer. Use the
[HTTPS probe contract](https-probe.md): independent checks may cover the public
route and an explicit origin address; private checks belong on a trusted
network. Include harmless expected-success paths and exact denial statuses for
selected protected routes. Never put credentials in a check. Keep private
inventory and receipts on the trusted vantage. Review DNS, destination address,
TLS trust and expected status before the first run.

On a standalone external observer, run a probe-only cycle as the service account with private state and config:

```sh
install -d -m 0700 /var/lib/terrace-monitor
python3 -B tools/monitor_collect.py \
  --monitor edge-public --scope independent --probe-only \
  --config /etc/terrace-monitor/https-checks.json \
  --state /var/lib/terrace-monitor/edge.json
```

The standalone collector passes a fresh probe receipt to the incident evaluator
and emits one JSON result. Host-health checks belong on a Terrace host with
the health command installed. For a trusted private vantage, omit
`--probe-only`, use `--scope private` and supply its separate configuration.
Exit 0 means the cycle was evaluated; exit 2 means it could not be evaluated.
Probe failures are represented as incident events in the JSON output. The
caller must preserve ordering, apply a timeout, and treat a missing or malformed
result as a monitoring failure.

## External observer duties

Run from a failure domain independent of the checked host. Choose a cadence
that exceeds the full cycle budget. The scheduler gives collection up to
130 seconds, delivery 40 and optional publication 15. Allow time for local
state operations and process cleanup beyond those 185 seconds. A cycle that
runs into its next tick delays the next start by a full interval after it
finishes. The scheduler never runs overlapping or catch-up cycles.
Serialize cycles for a state path. Send the resulting event envelope through
the [delivery sender](monitor-delivery.md) to an independently protected
receiver, and require its durable receipt before considering delivery complete.
Retry the same event IDs after ambiguous transport outcomes. Monitor the
observer's own heartbeat separately; a host cannot report that its external
observer is down.

Provision no credentials in the probe inventory. Delivery credentials and
receiver state must be private, scoped to the monitor and source, and rotated
through the operator's secret-management process. Keep an auditable, bounded
retention policy for incident state and receiver records. Route actionable
events to a named responder using the [operator response table](monitor-operator-response.md).

For a supervised bounded exercise, run the foreground cadence wrapper on an
independent Terrace host with `terrace-production health` installed. For a
generic external vantage use the explicit probe-only mode below.
It runs one cycle immediately, then every five minutes,
and exits at the required absolute Unix expiry (at most seven days away). Keep it attached to
the operator's terminal or an explicitly supervised session; it does not
daemonize or install a service. A failed collection or delivery prints a
generic warning, returns failure at expiry, and leaves queued events pending
for retry on the next tick. The default cadence is 300 seconds; the shortest
allowed cadence is 60 seconds. Choose a duration and cadence appropriate to
the exercise, and interrupt the process if the exercise ends early. For one
immediate complete cycle, add `--once` and still pass `--expires-at`.

```sh
python3 -B tools/monitor_schedule.py \
  --monitor edge-public --scope independent --probe-only \
  --state /var/lib/terrace-monitor/edge.json \
  --probes /etc/terrace-monitor/https-checks.json \
  --delivery /etc/terrace-monitor/delivery.json \
  --expires-at "$(($(date +%s) + 3600))"
```

The delivery config and referenced CA and bearer files must satisfy the
existing private-file ownership and mode requirements. This wrapper does not
create credentials, receiver state, or an alert destination; a successful
delivery still requires the separately operated durable receiver described in
[delivery](monitor-delivery.md).

Probe-only mode requires an `edge-` monitor label and uses `probe` as its
durable state and delivery source. Probe-only mode refuses
host health, capacity, approval and private-scope options. Use a
different state file and monitor label from every host-health monitor. Existing
host-mode state cannot be opened as probe-only state, and probe-only state
cannot be opened by host mode or watcher mode. No host signal is initialized,
cleared, or represented as healthy in an edge state. Give the receiver a
separate credential bound to this monitor and the `probe` source. For a
separately protected copy of this state, run the independent watcher with
`watch --heartbeat-source probe` and a fresh watcher state path. By default
the watcher accepts only host-mode snapshots. Keep the checker and watcher
on different hosts and treat an absent or stale snapshot as an outage.

## Checker heartbeat across hosts

A supervised probe-only schedule can publish the heartbeat automatically.
Add `--heartbeat-config /etc/terrace-monitor/heartbeat.json` to
the schedule command above, with an expiry no later than the heartbeat
pair's expiry. Keep this file, the checker certificate, its private key and
the observer CA as mode-`0600` regular files in private mode-`0700`
directories owned by the scheduler account. Use canonical absolute paths
and the same active Unix window and pair-run ID on the receiving observer.

```json
{
  "schema": 1,
  "url": "https://observer.example:9443/v1/heartbeat",
  "caFile": "/etc/terrace-monitor/observer-ca.pem",
  "certFile": "/etc/terrace-monitor/checker.pem",
  "keyFile": "/etc/terrace-monitor/checker.key",
  "sequenceFile": "/var/lib/terrace-monitor/edge-heartbeat-sequence.json",
  "pairRun": "0123456789abcdef0123456789abcdef",
  "notBefore": 1760000000,
  "expiresAt": 1760003600
}
```

Use values for the actual pair in place of the example window and ID.
The checker reserves each sequence durably before sending. Keep the
sequence file and its sibling lock on the persistent checker filesystem
across restarts, and use a new state file for a new pair. An interrupted
or ambiguous send can leave a sequence gap. The scheduler advances the
heartbeat only after fresh probe evaluation and durable delivery have
completed with no pending events. An observed endpoint incident can
still be delivered alongside proof that the checker is running.
The heartbeat sender's subprocess uses the repository's hybrid-only
OpenSSL profile and requires OpenSSL 3.5 or later. The receiver must
be operated separately under the corresponding profile.


Use the heartbeat transport to verify that a synthetic checker can reach a
separate observer. Provision an observer server certificate with a DNS SAN
matching its private endpoint and a checker certificate with the clientAuth
extended key usage. Give the observer a client CA dedicated to the checker
for this monitor and run. Every client certificate issued by that CA with the
appropriate usage can submit to the configured scope. Give the checker the
observer's server CA. Keep private keys on their respective hosts with
service-account-only access. Allow the listener port from the checker on the
private network and synchronize both clocks before the run.

Use the pinned Python and OpenSSL 3.5 environment on both hosts. Pass
`OPENSSL_CONF` to these two processes only. The profile restricts TLS 1.3
to the hybrid X25519MLKEM768 key exchange. It leaves certificate signatures
unchanged. Direct invocations without the profile require TLS 1.3 but use
the library's group defaults. Before enabling any schedule, verify that the
listener accepts an authenticated checker and rejects both an X25519-only
offer and TLS 1.2 with the same client credentials.

Choose a monitor label, a run ID of 32 lowercase hexadecimal characters, and
a short active window in Unix seconds. Use a fresh state filename for each
run. On the observer, create a canonical absolute directory owned by the
listener account with mode 0700. Start the listener under the operator's
supervisor with the selected variables set:

```sh
OPENSSL_CONF="$PWD/tools/monitor-heartbeat-openssl.cnf" \
  python3 -B tools/monitor_heartbeat_transport.py receive \
  --bind "$OBSERVER_IPV4" --port "$HEARTBEAT_PORT" \
  --ca "$CHECKER_CA" --cert "$OBSERVER_CERT" --key "$OBSERVER_KEY" \
  --state "$HEARTBEAT_STATE" --monitor "$MONITOR" --pair-run "$PAIR_RUN" \
  --not-before "$NOT_BEFORE" --expires-at "$EXPIRES_AT"
```

For a standalone transport check without the scheduler, write a private JSON payload containing exactly `schema`
(integer 1), `monitor`, `pair_run`, `sequence` (strictly increasing positive
integer), and `observed_at` (current Unix seconds). Persist the sequence across
checker restarts for the active run. The sender rejects malformed payloads before opening a connection. Submit the
payload after the checker activity it represents completes:

```sh
OPENSSL_CONF="$PWD/tools/monitor-heartbeat-openssl.cnf" \
  python3 -B tools/monitor_heartbeat_transport.py send \
  --url "https://${OBSERVER_DNS}:${HEARTBEAT_PORT}/v1/heartbeat" \
  --ca "$OBSERVER_CA" --cert "$CHECKER_CERT" --key "$CHECKER_KEY" \
  --payload "$HEARTBEAT_PAYLOAD"
```

Exit 0 and the matching accepted sequence acknowledge durable observer state.
After an ambiguous send outcome, continue with a new sequence. Repeating a
sequence is rejected even if a previous receipt was lost. Use the observer's
local `monitor_heartbeat.evaluate_heartbeat` against that state with the same
scope and window. For a 300-second cadence allow a 600-second `max_age`
to cover variation in cycle duration and clock skew. Run the [observer
CLI](monitor-heartbeat.md) once a minute and deliver its pending watch
events even on ticks with no transitions. With timely polling, detection
takes up to the age limit plus one poll interval from the last timestamp.
Allow additional time for delivery and monitor the receiver independently. Treat missing, invalid, future, and stale state
during the active window as failures. The listener exits when the active window expires.
Stop the supervised listener if the exercise ends earlier and retire the synthetic
certificates through the operator's credential process.

## Verification boundary

The loopback heartbeat test exercises mutual TLS, observer hostname verification,
replay and scope rejection, and freshness transitions over durable state.
The loopback HTTPS probe integration test uses an ephemeral certificate and server;
it verifies TLS, SNI/Host, status handling and that redirects are not followed.
It does not verify public DNS, CDN behavior, private routing, a production
certificate, a live schedule, alert delivery, or a staffed response. Those
remain explicit deployment acceptance items for [Womb #106](https://github.com/terracefclub/womb/issues/106).

From a clean checkout, run both focused integration tests:

```sh
direnv exec . python3 -B tests/platform/test_https_probe.py -v
direnv exec . python3 -B tests/platform/test_monitor_heartbeat_transport.py -v
```

### Two-host VM proof

From the repository root on the configured Linux build host, run the standalone
check through the shared build queue:

```sh
nix build --impure --no-link --file platform/monitor-heartbeat-check.nix
```

The proof generates synthetic TLS credentials at runtime. It requires a verified
mTLS connection to the observer with TLS 1.3 and the process-local profile on
both peers. It verifies the negotiated group and both rejection cases, then
runs the actual scheduler against a TLS fixture. Two successive HTTP 503
responses and a return to 204 must yield one probe incident and one recovery.
The checker delivers these over HTTPS with a separate synthetic credential.
The heartbeat stays fresh throughout the probe failure.

The test restarts the receiver after it accepts the fourth heartbeat. It
requires HTTP 400 for a replay over authenticated TLS and verifies the
persisted heartbeat remains unchanged and fresh. Powering off the checker
causes one stale alert. The receiver restarts again while the alert is
queued. The watcher delivers it once to a loopback HTTPS sink and repeats
the stale observation to check deduplication. The checker reboots with its
sequence file intact. With no NTP in the test network, the driver checks
HTTPS readiness and aligns the rebooted guest clock to the observer before
the next cycle. The checker publishes only after draining its own queue.
The observer delivers one recovery and checks all four events in the private
SQLite ledger and an empty watch queue.

A classical-only server with the same certificate
then confirms that the Python checker refuses the connection during key
exchange. The test stops the listener, checks that its port
has closed, removes the guest fixture directories, and lets the test driver
tear down the disposable guests.
