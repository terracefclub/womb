# Production pair transition checks

The production pair workflow writes its verified recovery proof before calling
its retirement adapter. `infra/cloud/rehearsal_production_transition.py` consumes
that proof under the same lease lock used by provider preview, apply and expiry
cleanup. It has no command-line entry point and issues no provider requests.
The app-only and older pair lease commands retain their existing authorization.

A trusted adapter calls `locked()` with the plan and approval supplied outside
the run receipts. It supplies its reviewed identity, the approved provider
credential digest, and callbacks for the current production input digest, expiry
readiness and provider inventory. The gate checks those observations against the
approved plan and private lease. An adapter must keep the lock from validation
through dispatch and persist the resulting provider receipts. The [provider adapter](production-pair-provider.md)
uses in-process dispatch under that lock. Live transport configuration and
end-to-end acceptance are still required.

- `authorize_retirement` independently reopens the production proof and original
  review chain, checks both role snapshots and the independent read against the
  captured state, and compares the immutable server and IPv4 IDs with fresh
  inventory and the current original writer hold. It writes an exclusive
  authorization receipt before returning only the authorized original IDs.
  Each role must have a different snapshot ID, repository configuration digest
  and escrow file digest. Check those identities after backup, before observing
  the host holds and again under lock. This detects reuse of the same recovery
  files. Separate digests do not establish geographic separation or prove
  the passwords differ after decoding.
- `authorize_replacement` requires the recorded retirement authorization, the same
  proof, a subsequent three-read absence receipt for exactly those original IDs, no
  unresolved dispatch, and fresh inventory containing only the approved baseline
  and foundation. It verifies the exact replacement input, review, saved plan
  and stack configuration, then records an exclusive replacement authorization.
- `check_replacement_created` reopens that authorization and compares it with the
  replacement dispatch. Both new role bindings must be present in live inventory
  with server and IPv4 IDs disjoint from the original pair and baseline.

The production input digest must be derived from the currently reviewed host
closure and release inputs by the adapter. The digest in a run receipt cannot
establish that fact on its own. The separate storage read and writer hold
witnesses also depend on the trusted adapter. During a future live dispatch,
keep using the existing bounded provider controls, exact create-only review,
fresh read-backs, and the independently armed teardown path. A transition
authorization is single use. A failed or ambiguous dispatch goes to cleanup.

Run the test from a clean checkout containing the production pair workflow and
this module, with the development shell enabled.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_production_transition.py -v
```

The test consumes the workflow's actual recovery receipt and exercises the
existing scoped cleanup with an in-memory provider inventory. It covers stale
current inputs, replaced proof bytes, unresolved retirement, expired readiness,
role and ID mismatches, and a replacement dispatch bound to a different review.
A live provider, account and storage destination are outside this test.
