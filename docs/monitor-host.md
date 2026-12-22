# Host monitoring service

`platform/monitor.nix` runs one monitoring cycle on a timer (every minute by
default). The production roles import it, and it is **off by default**: enabling
it, and routing its events to a person, needs the deployment approval recorded
in [Womb #106](https://github.com/terracefclub/womb/issues/106).

| Signal | Opens when |
| --- | --- |
| `unit/<service>` | A writer of the role (app: postgresql, keycloak, nginx, terrace-cms, terrace-web; relay: headscale, nginx) is not active |
| `unit/failed-units` | Any other unit on the host is failed (backup, integrity check, certificate or identity jobs). Names stay on the host: run `systemctl --failed` |
| `host-health` | [`terrace-production health`](production-profile.md#host-health-check) fails: adoption, timers, backup age, identity readiness |
| `host-capacity` | [Disk capacity](monitor-incidents.md#local-disk-capacity) is low, unknown or forecast to run out |

The unit list follows `terrace.production.writers`, so a service added to a role
is watched without a second list. Each condition produces one `opened` and one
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

The programs come from `tools/`, so the platform flake must be referenced
through the repository (`git+...?dir=platform`, as `infra/nixos` does), not as
a bare `path:` to `platform/`.

## What this does not cover

- A stopped or unreachable host cannot report itself. That needs the
  [external observer](monitor-external.md) on separate hardware.
- There is no maintenance silencing for units: a deploy or restart longer than
  one cycle produces an open and a recovery.
- No receiver that reaches a person is provisioned.

## Checks

```sh
direnv exec . python3 -B tests/platform/test_monitor_incidents.py -v
# On an x86_64 Linux builder with KVM, from a clean clone:
BUILD_LOCK=/path/to/lock platform/monitor-check
```

`platform/monitor-check` boots one VM with stand-in services carrying the
production unit names, stops and kills each one, fails a job outside the list
and fails host health. It requires exactly one opening and one recovery for each
at a real TLS receiver, and delivery after a receiver outage. It does not run
the real services or a live notification route.
`infra/nixos/production-eval-check.nix` checks that enabling the module on both
production roles watches every writer and keeps the profile invariants.
