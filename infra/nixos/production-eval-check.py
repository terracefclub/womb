#!/usr/bin/env python3
"""Runs production-eval-check.nix one part and one process at a time, so it never holds more than a few GB.

    infra/nixos/production-eval-check.py [PART ...]

Without arguments every part runs. On a shared builder set BUILD_LOCK to its lock file. A part that needs more than
4 GiB fails instead of starving the machine. Evaluation only: no build, network service or credential is used.
"""
import fcntl
import os
from pathlib import Path
import resource
import subprocess
import sys
import time

CHECK = Path(__file__).resolve().with_suffix(".nix")
HEAP = 4 * 1024 ** 3


def evaluate(expression, *flags):
    environment = {**os.environ, "GC_MAXIMUM_HEAP_SIZE": str(HEAP)}
    return subprocess.run(["nix", "eval", "--impure", "--option", "builders", "", "--option", "max-jobs", "0", *flags, "--expr", expression], env=environment, stdout=subprocess.PIPE, text=True)


def main(chosen):
    if lock := os.environ.get("BUILD_LOCK"):
        handle = open(lock, "a")
        fcntl.flock(handle, fcntl.LOCK_EX)
    counted = evaluate(f"let r = import {CHECK} {{part = null;}}; in \"${{toString r.parts}} ${{toString r.rejected}}\"", "--raw")
    if counted.returncode:
        return "production-eval-check: the check itself does not evaluate"
    parts, rejected = map(int, counted.stdout.split())
    failed = []
    for part in chosen or range(parts):
        started = time.monotonic()
        result = evaluate(f"import {CHECK} {{part = {part};}}")
        passed = result.returncode == 0 and result.stdout.strip() == "true"
        failed += [] if passed else [part]
        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // (1024 if sys.platform == "linux" else 1024 ** 2)
        print(f"part {part + 1}/{parts}: {'passed' if passed else 'FAILED'} in {time.monotonic() - started:.0f}s, largest process so far {peak} MiB", flush=True)
    if failed:
        return f"production-eval-check: FAILED part(s) {', '.join(map(str, failed))} (rerun one with its number as argument)"
    if not chosen:
        print(f"PASS: production app, static-network app, Hetzner-hardware app, relay and rehearsal instance (with and without the applications; app, relay and rehearsal also with ACME) hold every "
              f"invariant; the lease host and its variants V1 to V3, V5 and the release change too, V4 fails only for its broken unit; {rejected} rejected variants")
    return 0


if __name__ == "__main__":
    sys.exit(main([int(argument) for argument in sys.argv[1:]]))
