#!/usr/bin/env python3
"""One local monitoring cycle: unit states and host health, then optional delivery."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

TOOLS = Path(__file__).resolve().parent
EVALUATOR = TOOLS / "monitor_incidents.py"
DELIVERER = TOOLS / "monitor_deliver.py"
UNIT = r"[a-z][a-z0-9-]{0,63}"
FAILED_UNITS = "failed-units"
OWN_UNIT = "terrace-monitor.service"
TIMEOUT = 30
UNAVAILABLE = 124


def run(command, timeout=TIMEOUT):
    return subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=False)


def unit_state(systemctl, unit):
    try:
        result = run([systemctl, "show", "--property=ActiveState", "--value", f"{unit}.service"])
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    state = result.stdout.decode("ascii", "replace").strip()
    return state if result.returncode == 0 and re.fullmatch(r"[a-z-]{1,32}", state) else "unknown"


def failed_units_state(systemctl):
    """Catch-all for jobs and units outside the declared list. Unit names are not reported."""
    try:
        result = run([systemctl, "list-units", "--state=failed", "--plain", "--no-legend", "--no-pager"])
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if result.returncode != 0:
        return "unknown"
    names = [line.split()[0] for line in result.stdout.decode("utf-8", "replace").splitlines() if line.split()]
    return "failed" if any(name != OWN_UNIT for name in names) else "active"


def health_exit(command):
    try:
        result = run(command, timeout=60)
    except subprocess.TimeoutExpired:
        return UNAVAILABLE
    except OSError:
        return 127
    return result.returncode if 0 <= result.returncode <= 255 else UNAVAILABLE


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monitor", required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--unit", action="append", default=[], help="service that must be active; repeatable")
    parser.add_argument("--health-command", help="host health program, run with the single argument 'health'")
    parser.add_argument("--delivery-config", type=Path)
    parser.add_argument("--systemctl", default="systemctl")
    args = parser.parse_args(argv)
    if len(set(args.unit)) != len(args.unit) or not all(re.fullmatch(UNIT, unit) for unit in args.unit):
        parser.error("units must be distinct service names without the suffix")
    if len(args.unit) >= 32:
        parser.error("too many units")
    if FAILED_UNITS in args.unit:
        parser.error(f"{FAILED_UNITS} is reserved")

    rows = [{"unit": unit, "state": unit_state(args.systemctl, unit)} for unit in args.unit]
    rows.append({"unit": FAILED_UNITS, "state": failed_units_state(args.systemctl)})
    with tempfile.TemporaryDirectory(prefix="terrace-monitor-") as temporary:
        receipt = Path(temporary) / "units.json"
        receipt.write_text(json.dumps(rows), encoding="utf-8")
        command = [sys.executable, "-B", str(EVALUATOR), "evaluate", "--monitor", args.monitor,
                   "--state", str(args.state), "--units", str(receipt), "--capacity"]
        if args.health_command:
            command.extend(("--health-exit", str(health_exit([args.health_command, "health"]))))
        try:
            evaluated = run(command)
        except (OSError, subprocess.TimeoutExpired):
            evaluated = None
    evaluated_ok = evaluated is not None and evaluated.returncode == 0
    if evaluated_ok:
        # Events carry only fixed subjects and reasons, so the journal is a safe local record.
        for event in json.loads(evaluated.stdout)["events"]:
            print(f'{event["phase"]} {event["subject"]} {event["reason"]}', flush=True)
    else:
        print("Monitoring cycle could not be evaluated.", file=sys.stderr)

    # Deliver even after a failed evaluation: a full queue only empties this way.
    if args.delivery_config:
        try:
            delivered = run([sys.executable, "-B", str(DELIVERER), "--monitor", args.monitor,
                             "--state", str(args.state), "--source", "evaluate",
                             "--config", str(args.delivery_config)])
        except (OSError, subprocess.TimeoutExpired):
            delivered = None
        if delivered is None or delivered.returncode != 0:
            print("Monitoring delivery failed; events stay queued.", file=sys.stderr)
            return 3 if evaluated_ok else 2
    return 0 if evaluated_ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
