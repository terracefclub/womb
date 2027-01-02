#!/usr/bin/env python3
"""Merge the results of the daily scan's jobs into the one report the issue tracks.

Each job leaves result-NAME/status (the scan's exit status) and services.json.
Prints status=N for GitHub: the worst of them, and 2 if a job left nothing.
--drill plants a result instead of reading any.
"""
import argparse
import json
from pathlib import Path

JOBS = ("services", "locks", "documenso", "windmill")


def combine(results):
    verdicts, status = {}, 0
    for job in JOBS:
        directory = results / f"result-{job}"
        try:
            code = int((directory / "status").read_text())
            found = json.loads((directory / "services.json").read_text())
        except (OSError, ValueError):
            # Named, so the issue says which part did not run.
            code, found = 2, {job: {"passed": False, "stale": [], "scopes": {"closure": {
                "unexcepted": [{"advisory": "the scan did not complete", "packageType": "", "package": "",
                                "version": ""}], "expired": [], "unexceptedCount": 1}}}}
        status = max(status, code)
        verdicts.update(found)
    return status, verdicts


def planted(drill):
    advisory = "CVE-0000-0001" if drill == "fail-changed" else "CVE-0000-0000"
    return int(drill != "pass"), {"planted": {"passed": drill == "pass", "stale": [], "scopes": {"closure": {
        "unexcepted": [{"advisory": advisory, "packageType": "nix", "package": "drill", "version": "1.0.0"}],
        "expired": [], "unexceptedCount": 1}}}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--drill", choices=("off", "fail", "fail-changed", "pass"), default="off")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    status, verdicts = combine(args.results) if args.drill == "off" else planted(args.drill)
    args.output.write_text(json.dumps(verdicts, indent=2) + "\n")
    print(f"status={status}")


if __name__ == "__main__":
    main()
