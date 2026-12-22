# Supervised app and relay replacement

`PairOperations` joins the [writer](production-pair-writer.md), installer,
host lifecycle, independent reader, [writer hold](production-pair-hold.md)
and locked provider in a single `Workflow`. Construct it once per approved
run. Only the trusted controller supplies the host factory, reader, storage
inspection and approval channel. The module has no implicit credentials,
default approval, endpoint or unauthenticated launch command.

Prepare the exact reviewed creator under `project/rehearsal-create` and the
expiry cleanup script in the private run directory. Generate one stock
bootstrap key pair there as `operator-ed25519` and `operator-ed25519.pub`.
Keep that key distinct from the installed operator and the four host keys.
Provide one IPv4 /32, an allowed EU location and two x86 server types to
`Placement`. For the [live rehearsal](production-pair-live.md), verify
capacity for both server types in Nuremberg and Falkenstein. The latter
hosts the replacement pair. Keep the independent store in Helsinki.

Call `Workflow(directory, writer.plan, operations).run(writer.approved_sha256)`
with the independently reviewed configuration. The host factory receives
a zero-argument inventory callback valid only within the current operation.
Storage inspection returns a `StorageWitness` after checking the isolated
synthetic destination and independently authenticated reader. Check both
against the agreed scopes. Supply an approval callback that waits only
within the operation's remaining deadline, stops on interruption and returns
true only after receiving the detached signature for the exact phase and
review. All callbacks share the call's original clock and deadline.

The parent generates four one-use bootstrap proofs. It verifies the stopped
writers after the backup, again after independent recovery and again while
holding the retirement lock. A second read covers the same snapshots before
restore. Final inventory uses a fresh transport. Failure to prove cleanup
keeps the expiry guard in place. Reconcile the main pair before the
separately authorized synthetic storage purge. The pair receipt alone
records no off-site deletion.

## Repeat the offline checks

From the Womb root with Restic and OpenSSH available, run

```sh
for suite in writer install hold operations; do
  direnv exec . python3 -B "infra/cloud/test_rehearsal_pair_$suite.py" -v
done
```

The operations suite uses real encrypted repositories, two fresh reads,
the provider journal and the hold checks. The provider, host execution,
approval delivery and systemd are simulated. The writer suite separately
checks real detached signatures. Neither suite creates cloud resources.
