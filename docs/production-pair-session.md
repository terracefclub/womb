# Paired offsite rehearsal session

The Linux session controller joins the independent
[storage lease](production-pair-storage-lease.md), restricted SFTP host,
[paired writer](production-pair-writer.md) and production pair workflow.
Run one session for a fresh pair of run IDs. Both plans and all exact
create-only previews still require their own external approval.

Construct `PairSession(storage, storage_review=..., sftp_factory=...,
compose=..., synthetic_only=True)` from
`infra/cloud/rehearsal_pair_session.py` and call `run()` on the main
thread. Supply the trusted `StorageLease`, its independent preview review
coordinator, and an `sftp_factory(endpoint)` that returns an SFTP host
controller for exactly the pinned stock endpoint.

After the SFTP setup witness is verified, `compose(context)` receives
the endpoint, setup witness, complete provider inventory, initial
pair baseline digest, derived storage scope digest, absolute monotonic
deadline and interruption callback. Bind the pair plan to
`context.baseline_sha256` and `context.storage_scope`. Complete the
repository setup and external plan approval within that deadline, then
return `(writer, operations)`. The controller checks that the pair
uses the approved run, location, expiry, builder /32, provider credential
and reviewed baseline. It also ties the readback configuration to the
exact builder, storage and independent reader identities selected for
the pair.

Allow 1,500 seconds for storage acquisition, 150 seconds for SFTP setup
and at least 60 seconds for composition before the latest approved start
of the pair. The approved storage expiry leaves 600 seconds for storage
cleanup beyond the pair's independent expiry cleanup allowance. Start
times and proof collection remain bounded by the plan's protected window.

After a pair completes teardown, the session re-lists provider inventory
before it requests any storage purge. A successful SFTP purge records
verified file and account removal. If the stock host setup or purge
acknowledgement is lost, the session can still destroy the known disposable
synthetic storage VM after scoped provider checks. That outcome claims
verified VM and resource absence only. If the pair still has assets or
unverified teardown, keep the storage expiry timer armed and retain the
receipts. The session obtains a separate initial-baseline audit on every
exit, including interruptions and repository initialization failures.

The protected `production-pair-session-result.json` records the paired
result and separate outcomes for verified file purge, scoped storage
deletion and initial baseline reconciliation. A successful result
requires all three. Inspect the protected receipts before repeating any
failed or interrupted rehearsal.

Run the fixture from the Womb root.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_session.py -v
```

The fixture runs the signed storage lease against synthetic inventory,
checks the composition and calls a deterministic paired-workflow stand-in.
It exercises normal teardown, early setup failure, lost SSH acknowledgement,
interruption, incorrect scope and incomplete paired cleanup without live
provider or SFTP calls.
