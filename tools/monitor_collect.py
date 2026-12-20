#!/usr/bin/env python3
"""Run one bounded HTTPS and host-health cycle into the monitor evaluator."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile

from https_probe import load_checks, unique_keys

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "tools" / "https_probe.py"
EVALUATOR = ROOT / "tools" / "monitor_incidents.py"
HEALTH = Path("/run/current-system/sw/bin/terrace-production")
SUDO = Path("/run/wrappers/bin/sudo")
PROBE_TIMEOUT = 45
HEALTH_TIMEOUT = 60
EVALUATOR_TIMEOUT = 10
UNAVAILABLE = 124


def complete_receipt(stdout, checks, exit_code):
    """Accept only a complete probe result whose status agrees with its rows."""
    try:
        rows = json.loads(stdout, object_pairs_hook=unique_keys)
    except (TypeError, ValueError, json.JSONDecodeError, RecursionError):
        return False
    if not isinstance(rows, list) or len(rows) != len(checks):
        return False

    expected = {(check["id"], check["surface"]): check["expect"] for check in checks}
    seen = set()
    healthy = True
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {
            "id", "surface", "expected_status", "status", "https", "tls"
        }:
            return False
        if not all(isinstance(row[field], str) for field in ("id", "surface", "https", "tls")):
            return False
        key = (row["id"], row["surface"])
        if key not in expected or key in seen or type(row["expected_status"]) is not int:
            return False
        if row["expected_status"] != expected[key]:
            return False
        seen.add(key)
        healthy &= (
            row["https"] == "ok" and row["tls"] == "ok"
            and type(row["status"]) is int and row["status"] == expected[key]
        )
    if seen != expected.keys():
        return False
    return exit_code == (0 if healthy else 1)


def capture_probe(args, checks):
    if checks is None:
        return None
    command = [
        sys.executable, "-B", str(PROBE), "--scope", args.scope,
        "--config", str(args.config), "--warn-days", str(args.warn_days),
    ]
    if args.ca_file:
        command.extend(("--ca-file", str(args.ca_file)))
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=PROBE_TIMEOUT, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    if not isinstance(result.stdout, bytes):
        return None
    try:
        stdout = result.stdout.decode("utf-8", errors="strict")
    except UnicodeError:
        return None
    if result.returncode not in (0, 1) or not complete_receipt(stdout, checks, result.returncode):
        return None
    return result.stdout


def health_command():
    command = [str(HEALTH), "health"]
    if os.geteuid() != 0:
        command = [str(SUDO), "-n", *command]
    return command


def capture_health():
    command = health_command()
    try:
        result = subprocess.run(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=HEALTH_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired:
        return UNAVAILABLE
    except OSError:
        return 127
    if type(result.returncode) is not int or not 0 <= result.returncode <= 255:
        return UNAVAILABLE
    return result.returncode


def write_private_receipt(path, contents):
    """Create a new per-run receipt; never reuse or overwrite an old file."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("temporary receipt is not a regular file")
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        if fd >= 0:
            os.close(fd)


@contextmanager
def collector_lock(state_path):
    """Serialize the full probe/health/evaluation cycle for this state file."""
    state_path = state_path.resolve()
    parent = state_path.parent.stat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
        raise PermissionError("monitor state directory must be private and owned by the current user")
    lock_path = state_path.with_name(state_path.name + ".collector.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError("collector lock must be a private regular file owned by the current user")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def invoke_evaluator(args, receipt, health_exit):
    command = [
        sys.executable, "-B", str(EVALUATOR), "evaluate",
        "--monitor", args.monitor,
        "--state", str(args.state),
        "--probe", str(receipt),
    ]
    if args.capacity:
        command.append("--capacity")
    if args.probe_only:
        command.append("--probe-only")
    else:
        command.extend(("--health-exit", str(health_exit)))
    if args.approval:
        command.extend(("--approval", str(args.approval)))
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=EVALUATOR_TIMEOUT, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    if result.returncode != 0 or not isinstance(result.stdout, bytes):
        return None
    try:
        response = json.loads(result.stdout.decode("utf-8", errors="strict"), object_pairs_hook=unique_keys)
    except (TypeError, ValueError, json.JSONDecodeError, RecursionError):
        return None
    if not (
        isinstance(response, dict) and response.get("version") == 1
        and response.get("mode") == "evaluate" and response.get("monitor") == args.monitor
        and type(response.get("observed_at")) is int and isinstance(response.get("events"), list)
    ):
        return None
    return json.dumps(response, separators=(",", ":"))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monitor", required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--scope", choices=("independent", "private"), required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--ca-file", type=Path)
    parser.add_argument("--warn-days", type=int, choices=range(1, 91), default=14, metavar="DAYS")
    parser.add_argument("--approval", type=Path)
    parser.add_argument("--capacity", action="store_true", help="enable sampling on the checked host")
    parser.add_argument("--probe-only", action="store_true", help="independent edge mode; uses an edge-* monitor identity")
    args = parser.parse_args(argv)
    if args.probe_only and (args.scope != "independent" or not args.monitor.startswith("edge-")
                            or args.capacity or args.approval):
        parser.error("probe-only requires independent scope, an edge-* identity, and no host options")

    try:
        checks = load_checks(args.config, args.scope)
    except (OSError, ValueError, RecursionError):
        checks = None
    try:
        with collector_lock(args.state):
            probe_bytes = capture_probe(args, checks)
            health_exit = None if args.probe_only else capture_health()
            with tempfile.TemporaryDirectory(prefix="terrace-monitor-") as temporary:
                receipt = Path(temporary) / "probe.json"
                if probe_bytes is not None:
                    try:
                        write_private_receipt(receipt, probe_bytes)
                    except OSError:
                        receipt.unlink(missing_ok=True)
                response = invoke_evaluator(args, receipt, health_exit)
            if response is None:
                print("Monitoring cycle could not be evaluated.", file=sys.stderr)
                return 2
            # Hold the cycle lock through stdout so observers cannot receive
            # later transitions before an earlier evaluation's result.
            print(response, flush=True)
            return 0
    except (OSError, BlockingIOError):
        print("Monitoring cycle could not be evaluated.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
