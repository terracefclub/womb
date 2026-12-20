# Linux peer enrollment and reconnect test

Run the peer adapter against a local Headscale relay on a Linux machine with
systemd. Use an unprivileged operator account with access to `sudo -n` for the
transient unit. Supply absolute paths to the existing binaries from the reviewed
Headscale, Tailscale and OpenSSL packages. Keep the `tailscale` symlink path
and the separate `tailscaled` path from the same Tailscale package. The package
selects its CLI or daemon from the invocation name.

From the Womb checkout containing the adapter under test, run this command
with `HEADSCALE`, `TAILSCALE`, `TAILSCALED` and `OPENSSL` set to those paths.

```sh
python3 -B infra/nixos/test_pair_peers_linux.py \
  --headscale "$HEADSCALE" --tailscale "$TAILSCALE" \
  --tailscaled "$TAILSCALED" --openssl "$OPENSSL"
```

Use `--source /absolute/path/to/womb` to run the production peer child from a
different checkout. The test uses Headscale 0.29.8 and the checkout's ordinary
`infra/cloud/rehearsal_pair_peers.py` entry point. It takes about five to six
minutes. The transient unit has a 420-second runtime limit and a private network
namespace with loopback as its sole interface. It uses local host resolution and
can reach the TLS relay through a private Unix socket. The launcher prints the
exact unit name and confirms that the unit and its cgroup are gone on exit.

The original phase enrolls three tagged clients using single-use keys, checks
their Headscale identities and verifies five allowed and denied access cases.
It expires the three keys and verifies their consumed state. The replacement
phase starts a separate Headscale instance from a copy of the stopped original's
SQLite database and control keys. It verifies the same client identities,
relay identities and access results using the retained client states. Temporary
TLS material, enrollment keys and daemon state stay in the unit's private
temporary directory. The test prints only the unit name, outcome, aggregate
counts and optional source line numbers for a child failure.
