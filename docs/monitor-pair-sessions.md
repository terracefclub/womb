# Paired rehearsal monitoring evidence

`tools/monitor_pair_sessions.py` reduces protected `PairSession` receipts to
one aggregate JSON object. Run it as the owner of the original storage run
workspace. Pass one or more absolute canonical receipt paths explicitly.

```sh
direnv exec . python3 -B tools/monitor_pair_sessions.py \
  "$STORAGE_RUN_DIRECTORY/production-pair-session-result.json"
```

`STORAGE_RUN_DIRECTORY` is the private directory named for the storage run.
Each input must be an owner-only regular file with mode `0600` inside its
owner-only `0700` run directory. The command accepts up to 128 receipts per
invocation. A missing, invalid or duplicate receipt makes the whole batch
exit with status `2` and a fixed error message on stderr.

The JSON object contains the number of sessions, counts for all five session
outcomes and independent teardown counts for storage deletion and initial
baseline verification. File purge is counted as `verified`, `failed` or
`unverified` from the recorded purge flags. A verified storage deletion can
coexist with a failed or unverified file purge. A session may also have an
unverified teardown even when the storage-related outcomes are recorded.

`writerHold` aggregates the number, total and maximum duration of verified
synthetic writer holds from quiescence to replacement acceptance. This
interval includes backup, replacement and recovery operations. It measures
the rehearsal's controlled write hold. Service availability during that
interval requires its own observations. If there are no verified replacement
samples, the maximum is `null`.

The output contains aggregate values and fixed labels. Run IDs, covered-write
timestamps and failure diagnostics stay in the protected inputs. The command
reads local receipts and prints its output to stdout. A run that stops before
writing a session receipt can only be observed through separate run evidence.

Run the offline fixture from the Womb root.

```sh
direnv exec . python3 -B tests/platform/test_monitor_pair_sessions.py -v
```
