# Host monitoring service

`platform/monitor.nix` runs one monitoring cycle on a timer (every minute by
default). Every Terrace service module imports it, and it is **off by
default**. One line switches it on for whatever the host runs:

```nix
terrace.monitor.enable = true;
```

Enabling it on a production host, and routing its events to a person, needs the
deployment approval recorded in
[Womb #106](https://github.com/terracefclub/womb/issues/106).

| Signal | Opens when |
| --- | --- |
| `unit/<service>` | A unit behind an enabled service is not active ([the list](../platform/monitor-units.nix)); production roles also watch every writer |
| `unit/failed-units` | Any other unit on the host is failed (backup, integrity check, certificate or identity jobs). Names stay on the host: run `systemctl --failed` |
| `host-health` | [`terrace-production health`](production-profile.md#host-health-check) fails: adoption, timers, backup age, identity readiness |
| `host-capacity` | [Disk capacity](monitor-incidents.md#local-disk-capacity) is low, unknown or forecast to run out |
| `monitor-backlog` | 200 or more events are waiting for the receiver; `terrace-monitor.service` also stays failed |

Each condition produces one `opened` and one
`recovered` event. Events are printed to the journal and queued in
`/var/lib/terrace-monitor/check.state` until a receiver confirms them.

## Enabling on a host

In the private host module:

```nix
terrace.monitor = {
  enable = true;
  deliveryConfig = "/var/lib/terrace-monitor-delivery/delivery.json";
};
```

The delivery configuration, its CA and its bearer file are root-owned, mode
0600, outside the Nix store, `/root` and `/home` ([format](monitor-delivery.md)). Without
`deliveryConfig` events only reach the journal and the queue. The receiver's
monitor identity is the role name. A failed delivery leaves
`terrace-monitor.service` failed and retries on the next cycle.

Read the queue on the host with
`journalctl -u terrace-monitor.service`.

Entries of your own in `terrace.monitor.units` are added to the automatic list.

The programs come from `tools/`, so the platform flake must be referenced
through the repository (`git+...?dir=platform`, as `infra/nixos` does), not as
a bare `path:` to `platform/`.

## Backlog

The queue is held to 1000 events. The oldest ones are dropped and counted in
the state file, the journal says how many, and new transitions keep being
recorded. The newest event of each subject is never dropped, so an open incident
or its recovery still arrives. A new state numbers its events from the clock, so
a reinstalled host does not collide with what its receiver already holds.
Without a `deliveryConfig` the backlog alert appears after 200 events: set up a
receiver, or clear the queue with `monitor_incidents.py drain --ack-event`.

## Observer and dead-man check

A stopped host cannot report itself. `platform/monitor-observer.nix` runs on a
**different machine**: it receives events and heartbeats, raises
`checker-heartbeat` when a watched host is silent for `maxAge` seconds (300 by
default), and hands every event to a destination. After its own
restart it waits `maxAge` before calling any host silent.

```nix
# Observer (import platform/monitor-observer.nix)
terrace.monitorObserver = {
  enable = true;
  openFirewall = true;
  certificateFile = "/var/lib/observer-inputs/cert.pem";
  keyFile = "/var/lib/observer-inputs/key.pem";      # root-only
  tokenDirectory = "/var/lib/observer-inputs/tokens"; # one file per host, named after its monitor
  notifyCommand = "/path/to/destination";           # optional
};

# Watched host
terrace.monitor = {
  enable = true;
  deliveryConfig = "/var/lib/terrace-monitor-delivery/delivery.json"; # points at the observer
  heartbeat = true;
};
```

The monitor name is the host name (production roles: `app`, `relay`).

**Destination interface:** `notifyCommand` is a program that gets one JSON
object on stdin (`monitor`, `source`, `subject`, `phase`, `reason`,
`event_id`, `incident_id`, `observed_at`) and exits 0 once it has accepted it.
A non-zero exit is retried, so it must tolerate a repeated `event_id`. While one
host's event is refused, that host's later events wait; other hosts continue. Without
it events go to the observer's journal. No destination that reaches a person is
shipped; the choice is the owner's.

## What this does not cover

- The observer itself is not watched.
- There is no maintenance silencing: a deploy or restart longer than one cycle
  produces an open and a recovery.
- No observer or destination is deployed.

## Checks

```sh
direnv exec . python3 -B tests/platform/test_monitor_incidents.py -v
# On an x86_64 Linux builder with KVM, from a clean clone, with BUILD_LOCK set:
platform/monitor-check            # every signal, stand-in units
platform/monitor-observer-check   # stopped service and powered-off host reach a synthetic destination
platform/monitor-services-check identity   # also vaultwarden, relay, demos, single-node, documenso
platform/monitor-services-check website --argstr webArchive WEB.tar.gz --argstr cmsArchive CMS.tar.gz
platform/monitor-services-check windmill --argstr tfcSource /path/to/tfc-website
nix eval --raw --impure --file platform/service-coverage-check.nix
```

`platform/monitor-services-check` runs a service's own VM test with monitoring
on, then stops each real unit and requires its incident to open and clear.
`service-coverage-check.nix` requires one switch to cover every inventoried
service, and a bare `path:` reference to be refused with a clear message.

The programs come from `tools/`, so the platform flake must be referenced
through the repository (`git+...?dir=platform`, as `infra/nixos` does), not as
a bare `path:` to `platform/`; enabling monitoring there fails with that
message.
