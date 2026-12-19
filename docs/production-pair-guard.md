# Production pair expiry and local teardown

`infra/cloud/rehearsal_pair_guard.py` supplies the lease and local writer
operations for the [production pair workflow](cloud-rehearsal.md#offline-production-pair-workflow).
It uses the existing lease preparation and timer commands. It has no live
entry point. A trusted adapter supplies the reviewed source tree, private
cleanup script copy, plan and credential digest. The earlier single-server
approval does not cover a pair.

Before the first create, the guard checks the workflow start receipt and
confirms that the run has no previous lease, timer or writer unit. It compares
the fresh lease baseline, credential and expiry against the approved scope.
Both timer arm and an independent readiness read must succeed. Use
`expiry_ready` inside the provider transition lock to repeat the systemd
checks without reacquiring that lock.

The ten potential writer units are the preview and apply of the foundation,
original pair and replacement pair, plus four host boots. Each name includes
the full run ID. Stop only claimed writers. After stopping, require each unit
to be unloaded and inactive with no queued job, process or remaining service
cgroup. Verify children have exited too. The expiry timer and its cleanup
service are separate. Leave them in place while any writer or provider
cleanup is uncertain. After verified provider absence and an independent
audit, disarm the timer and check all twelve units again. Report an uncertain
teardown if a check fails. Inspect protected receipts before retrying cleanup.

Run the workflow with synthetic command responses, including changed inputs,
occupied names, missing supervision and simulated surviving processes.

```sh
direnv exec . python3 -B infra/cloud/test_rehearsal_pair_guard.py -v
direnv exec . python3 -B infra/cloud/test_rehearsal_timer.py -v
```

The tests do not arm systemd or contact Hetzner. A live rehearsal still needs
the provider and host adapters, separate storage and reader verification,
a fresh approved plan and supervision of any additional transport processes.
