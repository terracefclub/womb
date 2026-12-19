# Production pair transport

`infra/cloud/rehearsal_provider_transport.py` implements the
`ProductionProvider` transport. It has no command-line entry point. Construct a
`ProviderTransport` for one bounded workflow operation. Pass its canonical
private run directory, protected credential file, reviewed credential digest,
reviewed Pulumi executable and tool path, absolute monotonic deadline, and
cancellation callback. Use a shared lease `Runner` if the caller verifies
leftover Pulumi children during local cleanup. Construct a fresh transport with
the cleanup deadline and cancellation policy for teardown. Preview and apply
also need separate transports. Binding a second writer or a different phase
on the same transport fails.

Run the trusted caller on Linux with core dumps disabled. Configure the
existing bounded writer unit with `LimitCORE=0`. For Pulumi, the caller must be
the main PID of the exact run and phase preview or apply unit while the
provider adapter holds the lease lock and the expiry guard is ready. The
transport reuses the existing systemd unit check before it launches Pulumi.
The caller still owns approval, inventory scope and expiry. Only call
provider deletes through the locked adapter.

The transport takes the earlier of the caller deadline and the actual unit
start (systemd monotonic clock) plus 222 seconds. The remaining eight seconds
of the 230-second runtime are for local journaling. It checks the available
time after inventory and again after checking scope, unit and credentials.
An update needs more than 207 seconds left at that point. This budgets
45 seconds for the update, 25 for stopping its group, 15 for the next unit
query, five for local validation, 15 for reading owned IDs, 25 for stopping
that group and 77 for the first inventory including reaping. The locked
caller writes the dispatch receipt immediately before launch. If a journal
write stalls or launch fails after recording dispatch, treat it as unresolved.

The local validation allowance is an estimate. Slow disk reads, late provider
responses and subsequent verification reads can still overrun the available
time. An exhausted budget or ambiguous outcome never authorizes a retry.
Keep expiry armed until independent cleanup and absence checks succeed.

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
property probe. For the separate opt-in Linux unit test, see the
[guard procedure](production-pair-guard.md). Neither fixture runs a real
provider update or proves that a live update fits its time budget.
