#!/usr/bin/env python3
"""Run a bounded foreground external monitor cadence; never daemonizes."""

import argparse
import fcntl
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
COLLECT = ROOT / "tools/monitor_collect.py"
DELIVER = ROOT / "tools/monitor_deliver.py"
HEALTH = Path("/run/current-system/sw/bin/terrace-production")
MAX_CADENCE = 86400
MAX_WINDOW = 7 * 86400


class ScheduleStopped(Exception):
    pass


def check_stop(stopped):
    if stopped():
        raise ScheduleStopped


def signal_group(pid, signum):
    try:
        os.killpg(pid, signum)
    except ProcessLookupError:
        pass


def bounded_run(command, *, deadline, wall_deadline, monotonic=time.monotonic,
                wall=time.time, timeout=MAX_WINDOW, stopped=lambda: False, env=None):
    limit = min(deadline, monotonic() + timeout)

    def budget():
        check_stop(stopped)
        remaining = min(limit - monotonic(), wall_deadline - wall())
        if remaining <= 0:
            raise TimeoutError("monitor stage expired")
        return min(0.25, remaining)

    budget()
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, start_new_session=True, env=env)
    try:
        while True:
            try:
                code = process.wait(timeout=budget())
                budget()
                return subprocess.CompletedProcess(command, code)
            except subprocess.TimeoutExpired:
                continue
    finally:
        # Nested probes may outlive their group leader.
        signal_group(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            pass
        signal_group(process.pid, signal.SIGKILL)
        process.wait()


def cycle(args, *, deadline, wall_deadline, monotonic=time.monotonic, wall=time.time, stopped=lambda: False):
    def invoke(command, timeout):
        return bounded_run(command, deadline=deadline, wall_deadline=wall_deadline,
                           monotonic=monotonic, wall=wall, timeout=timeout, stopped=stopped)
    started_at = int(wall())
    collect = [sys.executable, "-B", str(COLLECT), "--monitor", args.monitor,
               "--state", str(args.state), "--scope", args.scope, "--config", str(args.probes)]
    if getattr(args, "probe_only", False):
        collect.append("--probe-only")
    if args.ca_file:
        collect.extend(("--ca-file", str(args.ca_file)))
    try:
        result = invoke(collect, 130)
        collected = result.returncode == 0
    except (OSError, subprocess.SubprocessError, TimeoutError):
        collected = False
    # Delivery runs even after an empty healthy cycle, so any existing pending
    # events are retried on every scheduled tick.
    delivery = [sys.executable, "-B", str(DELIVER), "--state", str(args.state),
                "--monitor", args.monitor, "--source", "probe" if getattr(args, "probe_only", False) else "evaluate",
                "--config", str(args.delivery)]
    try:
        delivered = invoke(delivery, 40)
        if not collected or delivered.returncode != 0:
            return False
        heartbeat = getattr(args, "heartbeat", None)
        if heartbeat is None:
            return True
        check_stop(stopped)
        from monitor_publish import prepared_send

        with prepared_send(heartbeat, args.monitor, args.state, started_at, wall) as (command, env):
            result = bounded_run(command, deadline=deadline,
                                 wall_deadline=min(wall_deadline, heartbeat["expiresAt"]),
                                 monotonic=monotonic, wall=wall, timeout=15, stopped=stopped, env=env)
        return result.returncode == 0
    except (OSError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        return False


def run_window(args, *, now=None, wall=None, sleep=None):
    now = now or time.monotonic
    wall = wall or time.time
    sleep = sleep or time.sleep
    wall_deadline = args.expires_at
    remaining = wall_deadline - wall()
    if remaining <= 0 or remaining > MAX_WINDOW:
        raise ValueError("expiry must be in the future and within seven days")
    deadline = now() + remaining
    next_tick = now()
    failures = 0
    previous = {}
    interrupted = False

    def stop(_signum, _frame):
        nonlocal interrupted
        interrupted = True

    def stopped():
        return interrupted


    for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        previous[signum] = signal.signal(signum, stop)
    try:
        while True:
            check_stop(stopped)
            current = now()
            wall_remaining = wall_deadline - wall()
            if current >= deadline or wall_remaining <= 0:
                return 0 if failures == 0 else 1
            if current < next_tick:
                sleep(min(1.0, next_tick - current, deadline - current, wall_remaining))
                continue
            if not cycle(args, deadline=deadline, wall_deadline=wall_deadline,
                         monotonic=now, wall=wall, stopped=stopped):
                failures += 1
                print("Monitoring collection, delivery or heartbeat failed.", file=sys.stderr, flush=True)
            if getattr(args, "once", False):
                return int(failures != 0)
            next_tick += args.cadence
            if next_tick <= now():
                next_tick = now() + args.cadence
    except ScheduleStopped:
        return 1
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monitor", required=True)
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--scope", choices=("independent", "private"), required=True)
    parser.add_argument("--probe-only", action="store_true", help="edge-only state; independent scope, edge-* monitor")
    parser.add_argument("--probes", required=True, type=Path)
    parser.add_argument("--delivery", required=True, type=Path)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--heartbeat-config", type=Path, help="private mTLS publisher config for probe-only mode")
    parser.add_argument("--cadence", type=int, default=300)
    parser.add_argument("--once", action="store_true", help="run one complete foreground cycle")
    parser.add_argument("--expires-at", type=int, required=True, help="absolute Unix expiry, at most seven days away")
    args = parser.parse_args(argv)
    if not 60 <= args.cadence <= MAX_CADENCE or not 1 <= args.expires_at <= 2**53 - 1:
        parser.error("cadence or expiry is outside its permitted bound")
    if args.probe_only and (args.scope != "independent" or not args.monitor.startswith("edge-")):
        parser.error("probe-only requires independent scope and an edge-* identity")
    if args.heartbeat_config is not None:
        if not args.probe_only:
            parser.error("heartbeat publishing requires probe-only mode")
        from monitor_publish import load_config

        try:
            args.heartbeat = load_config(args.heartbeat_config, args.monitor, args.state,
                                         args.expires_at, int(time.time()))
        except (OSError, ValueError, TypeError, RecursionError):
            parser.error("heartbeat publisher configuration rejected")
    try:
        info = args.state.parent.stat()
        canonical = args.state.resolve()
    except (OSError, RuntimeError):
        parser.error("inaccessible state directory or invalid state link")
    if args.state != canonical or args.state.is_symlink() or not args.state.name:
        parser.error("state path must be canonical and must not be a symlink")
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        parser.error("state directory must be private and owned by this user")
    lock = args.state.with_name(args.state.name + ".schedule.lock")
    fd = None
    try:
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        entry = os.fstat(fd)
        if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1 or entry.st_uid != os.geteuid() or entry.st_mode & 0o077:
            raise PermissionError
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        if fd is not None:
            os.close(fd)
        parser.error("another supervisor owns this monitor state")
    if not args.probe_only and (not HEALTH.is_file() or not os.access(HEALTH, os.X_OK)):
        os.close(fd)
        parser.error("the observer must have terrace-production health installed; use a configured Terrace host")
    try:
        try:
            return run_window(args)
        except (ValueError, InterruptedError):
            return 1
    finally:
        os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main())
