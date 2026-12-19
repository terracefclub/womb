# Production pair transport

`infra/cloud/rehearsal_provider_transport.py` implements the
`ProductionProvider` transport. It has no command-line entry point. Construct a
`ProviderTransport` for one bounded workflow operation. Pass its canonical
private run directory, protected credential file, reviewed credential digest,
reviewed Pulumi executable and tool path, absolute monotonic deadline, and
cancellation callback. Use a shared lease `Runner` if the caller verifies
leftover Pulumi children during local cleanup. Construct a fresh transport with
the cleanup deadline and cancellation policy for teardown.

Run the trusted caller on Linux with core dumps disabled. Configure the
existing bounded writer unit with `LimitCORE=0`. For Pulumi, the caller must be
the main PID of the exact run and phase preview or apply unit while the
provider adapter holds the lease lock and the expiry guard is ready. The
transport reuses the existing systemd unit check before it launches Pulumi.
The caller still owns approval, inventory scope and expiry. Only call
provider deletes through the locked adapter.

The transport checks the credential file's digest every time it reads the
credential. HTTP operations reuse the lease API and its endpoint and redirect
policy. A short-lived child bounds complete requests, including paginated
inventory, and exits before the controller returns. Call the HTTP operations from
the main thread of a single-threaded controller. On a timeout or cancellation,
the controller terminates and reaps that exact child. A timeout can follow an
accepted provider operation. Existing cleanup journals and independent inventory
remain necessary.

Pulumi uses the reviewed executable, an isolated local backend, and the exact
command shape for the run and phase. The approved provider credential is
supplied in the child environment for preview and update. Stack initialization
and output reads do not receive it. Child stdout stays in bounded memory.
Stderr is discarded. Errors can write the existing scoped failure receipt
after the credential check. The transport also checks the private generated
plan, stack configuration, and existing Pulumi artifact locations. The lease
runner stops and verifies the Pulumi process group when a command expires or
is interrupted.

Run the isolated transport fixture from the Womb root.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_provider_transport.py -v
```

The fixture uses synthetic credentials and provider responses, real supervised
local children, and a synthetic Pulumi program. It substitutes the systemd
property probe. Actual Linux writer-unit behavior, Pulumi provider behavior and
the live lease remain to be verified.
