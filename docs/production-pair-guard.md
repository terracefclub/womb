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
Both timer arm and an independent readiness read must succeed. The parent
provider transition keeps `expiry_ready()` for retirement and cleanup. A
separate preview/apply writer calls `writer_expiry_ready(authority, phase,
action)` inside its provider transition lock to repeat the checks without
reacquiring that lock. The writer passes the
authority object from the independent adapter. Its externally approved plan
digest, adapter digest, current production-input digest and credential digest
are checked against the durable lease and current source.

Readiness is reconstructed from the private lease, start receipt, timer receipt
and current systemd properties. It does not depend on this process having
armed the timer. The caller must be the `MainPID` in the exact run/phase
`preview` or `apply` service cgroup, running as the configured non-root builder
owner with the bounded runtime, control-group kill mode, restrictive umask and `NoNewPrivileges`.
The pair-specific unit constructor reuses the lease driver's 230-second bounds
and sets `LimitCORE=0`. Verify that systemd reports zero for both
`LimitCORE` and `LimitCORESoft`. Only the former is a unit assignment.
The writer command starts with an absolute, reviewed executable after `--`.
Other phases, host-boot units and PIDs fail the check. It cannot
arm or disarm expiry, or authorize provider changes by itself.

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

Those fixtures do not arm systemd or contact Hetzner. For a separate Linux
test of all six transient writer units, use the configured builder account
with permission to start the bounded units. Run from the repository root.

```sh
TERRACE_TEST_WRITER_UNITS=1 python3 -B infra/cloud/test_rehearsal_writer_linux.py -v
```

The test checks the actual process identity, cgroup, core limits and
[transport deadline](production-pair-transport.md) in each writer, then
verifies systemd collected the unit. It uses a fresh random run name,
an empty directory and no provider credentials. It never arms expiry,
calls Pulumi or starts a cloud lease. Live testing still needs the assembled
host and storage operations, a fresh approved plan and supervision.
