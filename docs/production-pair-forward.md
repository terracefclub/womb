# Production pair storage forward

The bounded host commands use `PairForward` in
`infra/cloud/rehearsal_pair_forward.py` for the approved off-site storage
route. Supply the reviewed storage IPv4 address, the storage scope from the
approved pair plan, and the builder's reviewed public IPv4 `/32`. The storage
firewall must admit SSH on port 22 from that builder address. The controller
uses its normal route to reach the storage endpoint. The installed app and
relay use the same fixed guest loopback port 22433.

Pass `PairForward(storage_address, plan.storage_scope, builder_source_cidr=source)`
as `forward` when constructing `PairHosts`. The installed profiles must allow
the operator's remote forward to listen only on `127.0.0.1:22433`, and their
role-specific primary Restic targets must pin the reviewed storage server
key for that name and port. Guest SFTP authenticates the endpoint
end to end. The tunnel does not replace the SFTP host pin.

The existing foreground SSH process adds the remote forwarding request and
`ExitOnForwardFailure=yes` immediately before an original adoption, exact
snapshot listing, final backup, or replacement restore. The guest command
also verifies that the allocated listener is exactly the loopback endpoint.
The SSH process owns the listener through that single command and the
existing supervisor verifies its exit. Setup, management probes and
acceptance checks do not inherit a storage forward. On a failed or ambiguous
command, keep expiry armed and let the pair workflow verify scoped teardown.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_forward.py -v
```

The offline fixture covers both roles through the real host adapter command
construction and verifies the fixed forwarding options, rejected listener
shapes, and failed SSH setup. It does not contact a provider or start an SSH
listener.
