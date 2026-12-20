# Disposable production relay peer acceptance

The disposable cloud relay imports
`infra/nixos/lease-peer-policy.nix`. It grants just the full rehearsal's
synthetic application tag access to the synthetic private sensor at TCP
18444. The denied peer has no grant. This lease policy is for fresh
synthetic identities and its embedded DERP endpoint resolves through the
reviewed operator SSH path.

On the configured Linux builder construct
`PairPeers(config, runner, relay_ca=..., relay_ca_sha256=..., tailscale=...,
tailscaled=...)` from `infra/cloud/rehearsal_pair_peers.py`. Use the same
reviewed driver configuration and supervisor as the pair writer. Provide a
mode 0600 copy of the public rehearsal CA with its approved digest, and
pass the absolute reviewed Tailscale CLI and daemon. The installed relay
needs the reviewed lease policy, TLS certificate and boot/SSH identity.
Its public provider firewall continues to allow only the approved SSH
sources. The controller supplies the actual IPv4 from a fresh, scoped
provider inventory.

During `seed-and-check`, call `observe_seed(call, original_relay, ipv4)`.
This opens an exact bounded SSH forward using the installed operator and
host keys, from a temporary Unix socket to relay loopback port 443.
Another bounded transient systemd unit encloses the three userspace
Tailscale daemons, a loopback TLS bridge and an HTTP sensor fixture in one
private Linux network namespace. Each daemon has its own state, LocalAPI
socket and SOCKS proxy. The bridge sends TLS unchanged to the relay and
each daemon validates it against the reviewed CA. Only the synthetic
relay hostname resolves through the temporary hosts file mounted inside
the unit. The unit hides the host name-service cache and checks that only
loopback is present before starting the clients. The test-only Tailscale
network-up flag allows control login in that isolated namespace. The CLI
and daemon use their distinct executable names even when Nix packages
them as links to one binary. The clients install no builder-wide routes
or DNS settings.

On the original relay, the adapter enrolls three disposable tagged peers
with individually scoped, short-lived enrollment keys. Those keys stay
in protected temporary files and are expired after their single use.
The positive probe reads the exact private sensor response through the
authorized peer. The same peer receives HTTP 403 for a different route
and for POST. The enrolled peer with no matching grant must fail at TCP
connection through its own SOCKS path. The private service's TCP port
also rejects direct underlay access inside the isolated namespace.
These probes use a synthetic sensor response and preserve the production
application state.

The adapter independently reads the online Headscale nodes and compares
their node keys and assigned tailnet addresses against the local
daemons. It hashes the matching machine, node and daemon identities and
both relay control key digests. Keep the mode 0700 `peer-client-state`
directory with the builder's protected run state during replacement.
During `verify-replacement`, call
`observe_replacement(call, replacement_relay, ipv4)`. Cleanly restart the
same isolated peer states against the new relay's pinned SSH endpoint.
The replacement makes no new enrollment request. It must observe the
same keys and node IDs, with a different relay server ID and IPv4, while
repeating the access checks. Both calls return `(state, checks)` for the
peer and control identity digests and the five peer access booleans.

The adapter stops the exact client and SSH forward units after each phase.
Call `stop_local(call)` and `verify_local(call)` as part of the workflow's
local teardown and keep expiry armed if a unit or cgroup cannot be
verified absent. The runtime bounds cover ambiguous starts and interrupted
parents. A failed enrollment can leave unused keys on the disposable
relay for up to five minutes. Apply the usual protected run-state cleanup
to the fixture's private Tailscale state after verification.

Run the offline fixtures from the Womb root.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_peers.py -v
```

The tests use real loopback HTTP requests and SOCKS messages. They simulate
Headscale, Tailscale and systemd responses for enrollment, identity
reconciliation and scoped teardown. Linux private namespace startup,
actual Tailscale node reconnection, the pinned relay TLS tunnel and
provider behavior still need the authorized end-to-end lease.
