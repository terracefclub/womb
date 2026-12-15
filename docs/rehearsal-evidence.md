# All-services rehearsal evidence overview

The existing full rehearsal writes an owner-only `receipt.json` with schema 1.
The overview reads that file and summarizes the recorded evidence for the
`--all-services` scenario. It does not start services, inspect a cluster, open
logs, or access the retained repository or escrow.

From the repository root, supply the owner-only receipt paths on the machine
where they are retained.

```sh
python3 -B tools/rehearsal_evidence.py /absolute/private/run-ID/receipt.json
python3 -B tests/platform/test_rehearsal_evidence.py -v
```

Multiple receipt paths produce a JSON array in input order. Reports omit run
identifiers, process IDs, artifact contents and arbitrary receipt strings.
The command exits 0 when every receipt has the required all-services evidence
and 1 for incomplete, invalid or unreadable inputs. Earlier or smaller
rehearsals can legitimately report missing evidence.

The report includes scenario and driver duration, recorded phase durations,
protocol assertion counts, sampled PostgreSQL connections and configured
headroom, and recorded systemd and container memory peaks. It groups evidence
for backup, restore, functional checks and teardown. A successful synthetic
purge is reported separately from compute shutdown because retained state is
the default after a successful run.

The tool requires a regular, owner-only file of at most 64 KiB and rejects
symlinks. It reads only the supplied receipt. Missing fields and contradictory
checks prevent an evidence-complete result. The tool checks the receipt's
recorded assertions and artifact metadata. It cannot independently verify
artifact hashes, current host state, live services or the authenticity of a
receipt. Memory peaks and connection samples describe this synthetic run and
do not establish production capacity.
