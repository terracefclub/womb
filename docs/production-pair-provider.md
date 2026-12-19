# Production pair provider adapter

`infra/cloud/rehearsal_production_provider.py` supplies foundation and original
creation, retirement, replacement, and provider cleanup for the production pair
workflow. It requires a [trusted transition authority](production-pair-transition.md) and an
explicit transport for one provider project. The transport reports the digest of
its credential, which must match the approved authority and the lease. The
module has no CLI or default transport. The existing lease and apply CLIs refuse
production-pair retirement and dispatch, and retain final cleanup for expiry and
operator recovery.

The adapter acquires the existing lease lock around each operation.

1. Stage the reviewed Pulumi project and private `foundation-input.json` in
   the armed run. The foundation input holds the run ID, phase, Ed25519 stock
   operator public key and unique IPv4 /32 SSH sources. `preview_foundation`
   returns the digest of its create-only review. Pass the independently approved
   digest to `create_foundation`. It verifies the created firewall and key
   against fresh inventory and returns their numeric IDs.
2. Prepare private `original-input.json` with those foundation IDs, the
   reviewed stock image and placement, both server types, the stock operator
   key and both bootstrap proof digests. Stage the corresponding separate
   role nonce files. `preview_original` checks the guarded foundation's receipts
   and reads the current inventory. `create_original` takes the independently
   approved review digest and returns the freshly verified two-role cohort.
3. Each create binds the approval, staged creator, input bytes, saved plan and
   stack configuration. The original reservation also binds the guarded
   foundation's receipt chain. The adapter writes the reservation and dispatch
   receipt before applying the saved plan. The firewall must be unattached
   before either cohort is created. Cohort readback rejects
   firewall attachments outside the exact app and relay IDs.

`retire` checks the saved recovery proof against fresh provider inventory and
a current host write hold. It passes only the authorized original IDs to the shared
journaled DELETE loop and returns the resulting three-read absence receipt.
`preview_replacement` then checks that the originals are absent and uses the
shared Pulumi engine to save an exact create-only preview. It returns the review
digest for approval. `create_replacement` accepts that approved digest, writes an
exclusive reservation and the dispatch journal, executes the reviewed saved
plan, and verifies the new app and relay provider IDs before returning a cohort.

Pass the workflow's cancellation check into the adapter. The transport still
owns deadlines and process termination for its in-flight requests and Pulumi
command. A failed phase is single use. Final `cleanup` reads the existing lease
ledger and removes only its owned resources. If a create response is lost after
its dispatch journal is durable, cleanup waits through the existing quiet
period and records what disappeared. The unresolved dispatch still causes
escalation, so independent expiry stays armed. Run the workflow's independent
inventory and local cleanup checks before disarm.

Run this from a clean checkout with the development shell enabled.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_production_provider.py -v
```

The test drives the real workflow, lease lock, Pulumi command builder, review
and bootstrap artifact checks, cleanup journal, and scoped deletion loop. It
exercises both cohorts, input and approval drift, and cleanup after a lost
create response. The provider and Pulumi responses and the local host fixture
are synthetic. A live rehearsal still requires configured credentials, a
bounded production transport, and a fresh lease approval.
