# Spreading checks across Linux builders

`tools/build-farm` runs one check on a chosen builder from a clean commit, so
several workers can use several machines at once. No machine list is committed:
pass the SSH destination, and put SSH options in `BUILD_FARM_SSH`.

A builder needs x86_64 Linux, Nix with flakes, git, `/dev/kvm` and `kvm` among
its Nix `system-features`, and an account you already reach by SSH key. Nothing is installed or configured
on it; a builder without `python3` gets the pinned one for the run through
`nix shell`.

```sh
export BUILD_FARM_SSH='ssh -o IdentitiesOnly=yes -i ~/.ssh/YOUR_KEY'
tools/build-farm --status user@host-a user@host-b      # cores, load, free disk, KVM
tools/build-farm user@host-a -- platform/check backup relay
tools/build-farm user@host-b -- platform/monitor-check
tools/build-farm --env CHECK_TIMEOUT=7200 --env CHECK_BUILD_TIMEOUT=3600 \
  user@host-b -- platform/production-tls-check
```

Run it from the worktree under test. It refuses uncommitted changes, sends
`HEAD` as a `git bundle` over SSH (no push, so no hook is skipped) to a new
directory under `~/terrace-work` on the builder, runs the
command there with `BUILD_LOCK` set, and removes that directory afterwards
(`--keep`, or a lost SSH connection, leaves it for diagnosis; stop its `git fsmonitor--daemon` before
removing it). The exit status is the command's.

## Free memory

Except with `--eval-only`, the command starts only once
[`platform/heavy-room`](../platform/heavy-room), run from the commit under test,
finds room (it waits, at most eight hours, then exits 75; a commit without it is
refused with 69). The default asks for `8 daemon 30`; say what the run really
needs with `--room 'GIB daemon|session|system MINUTES'`. A stated `--room` is also exported as
`CHECK_ROOM`; without it `run-check` asks, after it gets the lock, for the check's own figure. A command that
is not run through `run-check` gets only the first look.

## Hosts restricted to light work

A host's owner takes it out of VM and heavy work by leaving `kvm` out of its Nix
`system-features`. `tools/build-farm` then refuses the run (exit 69) before
sending anything, and `--status` shows `vm_jobs=no`. Do not change the host or
work around the refusal; use another builder. A VM test on such a host is a
suspected cause of a disk stall on a shared server (2026-12-24).

A light evaluation may still run there with `--eval-only`, which accepts only a
`nix eval` command: Nix is told to build nothing, locally or on remote builders,
and the run is stopped after 30 minutes. Running a check there by hand, without
this tool, is not guarded: do not.

```sh
tools/build-farm --eval-only user@restricted-host -- nix eval --raw --impure --file platform/service-coverage-check.nix
```

## Using three builders at once

Give each independent check its own builder and keep the shared-queue host for
jobs that must run there. With `A` as the builder that has a shared queue lock:

```sh
tools/build-farm --status "$A" "$B" "$C"
tools/build-farm "$B" -- platform/monitor-check &
tools/build-farm "$C" -- platform/check backup relay &
tools/build-farm "$A" -- flock -w 14400 /path/to/shared.lock platform/check identity
```

- One check runs at a time per builder: `run-check` waits for `BUILD_LOCK`, by
  default `~/.terrace-build.lock`, in the kernel's lock queue, for at most
  `BUILD_LOCK_TIMEOUT` seconds. It takes its turn alongside `flock` users of the
  same file. `--status` lists the holder and the queue (`--lock PATH` for
  another lock).
- **Never wrap a check in `flock` on its own `BUILD_LOCK`.** On builders that use
  the default lock, run the check directly, with no `flock` wrapper; `run-check` refuses a lock its parent already holds.
  Where a builder has a separate shared queue file (not `BUILD_LOCK`), wrap with
  `flock -w SECONDS LOCK` as above.
- The run is refused (exit 75) with less than 100 GB free on the builder's home
  or Nix store. Change it with `--min-free-gb`.
- Pick an idle builder with `--status`. Do not use machines that run
  latency-sensitive control planes (for example etcd members).
- A builder's own `nix-daemon` limits still apply to every build.
- Closing the local SSH session may not stop the remote check. The `run-check`
  deadlines bound it.
- Full all-services rehearsals keep their own disk and scratch rules
  ([full rehearsal](full-rehearsal.md)); this tool does not manage their output.
