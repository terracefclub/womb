#!/usr/bin/env python3
"""Keep one GitHub issue that says whether the trunk vulnerability scan fails.

Takes the exit status of tools/service-scan.py and its services.json. A failing
scan opens the issue or updates it, with a comment only when the findings
changed; a passing scan closes it. --drill does the same to a separately titled
issue, so the path can be exercised without touching the real one. Needs gh with
GH_TOKEN and issues: write.
"""
import argparse
import json
from pathlib import Path
import runpy
import subprocess

SCAN = runpy.run_path(str(Path(__file__).resolve().parent / "service-scan.py"))
TITLE = "Trunk vulnerability scan is failing"
BOT = "github-actions[bot]"


def findings(status, report):
    """The part of the body that changes only when the result changes."""
    rows = []
    try:
        summary = json.loads(report.read_text())
    except (OSError, ValueError):
        summary = {}
    for service, verdict in sorted(summary.items()):
        if verdict["passed"]:
            continue
        keys, unlisted = SCAN["blockers"](verdict)
        rows += [f"- {service}: {kind} {advisory} {package} {version}".rstrip()
                 for kind, advisory, _, package, version in sorted(keys)]
        if unlisted:
            rows.append(f"- {service}: {unlisted} finding(s) that cannot be listed")
    if status != 1 or not rows:
        rows.append(f"- The scan did not complete (exit status {status}); see the run log.")
    # An issue body is limited to 65536 characters.
    if len(rows) > 400:
        rows = rows[:400] + [f"- and {len(rows) - 400} more; see the run log."]
    return "\n".join(rows)


def gh(*arguments):
    return subprocess.run(["gh", *arguments], check=True, capture_output=True, text=True).stdout


def track(status, report, run_url, run=gh, title=TITLE):
    """Bring the issue into line with this result."""
    open_issues = json.loads(run("issue", "list", "--state", "open", "--author", BOT, "--limit", "200",
                                 "--json", "number,title,body"))
    issue = next((item for item in open_issues if item["title"] == title), None)
    if status == 0:
        if issue:
            run("issue", "close", str(issue["number"]), "--comment", f"The scan passes again: {run_url}")
        return
    listed = findings(status, report)
    body = (f"The scheduled scan of `trunk` fails. Pull requests are not blocked by these findings.\n\n"
            f"{listed}\n\nFix the package, or add a reviewed exception "
            f"(`docs/service-inventory.md`).\n\nLatest run: {run_url}\n")
    if not issue:
        run("issue", "create", "--title", title, "--body", body)
        return
    changed = f"\n\n{listed}\n\n" not in issue["body"].replace("\r\n", "\n")
    run("issue", "edit", str(issue["number"]), "--body", body)
    if changed:
        run("issue", "comment", str(issue["number"]), "--body", f"The findings changed: {run_url}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", type=int, required=True, help="exit status of the scan")
    parser.add_argument("--report", type=Path, required=True, help="services.json of that scan")
    parser.add_argument("--run-url", required=True)
    parser.add_argument("--drill", action="store_true", help="use the drill issue; the report is planted, not scanned")
    args = parser.parse_args()
    track(args.status, args.report, args.run_url, title=f"Drill: {TITLE}" if args.drill else TITLE)


if __name__ == "__main__":
    main()
