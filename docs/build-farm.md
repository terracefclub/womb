# Spreading checks across Linux builders

`tools/build-farm` runs one check on a chosen builder from a clean commit, so
several workers can use several machines at once. No machine list is committed:
pass the SSH destination, and put SSH options in `BUILD_FARM_SSH`.

A builder needs x86_64 Linux, Nix with flakes, git, `/dev/kvm` for VM tests,
and an account you already reach by SSH key. Nothing is installed or configured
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

Run it from the worktree under test. It refuses uncommitted changes, pushes
`HEAD` to a new directory under `~/terrace-work` on the builder, runs the
command there with `BUILD_LOCK` set, and removes that directory afterwards
(`--keep`, or a lost SSH connection, leaves it for diagnosis; stop its `git fsmonitor--daemon` before
removing it). The exit status is the command's.

## Sharing a machine

- One check runs at a time per builder: `run-check` holds `BUILD_LOCK`, by
  default `~/.terrace-build.lock`. Where a builder already has a shared queue
  lock, join it with `--lock /absolute/path`.
- The run is refused (exit 75) with less than 100 GB free on the builder's home
  or Nix store. Change it with `--min-free-gb`.
- Pick an idle builder with `--status`. Do not use machines that run
  latency-sensitive control planes (for example etcd members).
- A builder's own `nix-daemon` limits still apply to every build.
- Closing the local SSH session may not stop the remote check. The `run-check`
  deadlines bound it.
- Full all-services rehearsals keep their own disk and scratch rules
  ([full rehearsal](full-rehearsal.md)); this tool does not manage their output.
