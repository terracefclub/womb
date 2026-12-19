#!/usr/bin/env python3
"""Check shipped default backup and maintenance timer start windows."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEEK = 7 * 24 * 60 * 60
EXPECTED = {"backup", "backupCheck", "cmsSweep"}
WEEKDAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}


def load_schedules(path: Path) -> dict[str, dict[str, str]]:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate JSON key {key!r}")
            result[key] = value
        return result

    try:
        value = json.loads(path.read_text(), object_pairs_hook=unique_object)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read maintenance schedule JSON: {exc}") from exc
    if not isinstance(value, dict) or set(value) != EXPECTED:
        raise ValueError(f"schedule JSON must contain exactly {', '.join(sorted(EXPECTED))}")
    for key, entry in value.items():
        if not isinstance(entry, dict) or set(entry) != {"calendar", "jitter", "accuracy"}:
            raise ValueError(f"{key} must contain calendar, jitter, and accuracy")
        if not all(isinstance(entry[k], str) for k in ("calendar", "jitter", "accuracy")):
            raise ValueError(f"{key} calendar, jitter, and accuracy must be strings")
    return value


def duration_seconds(value: str) -> int:
    if value == "0":
        return 0
    match = re.fullmatch(r"(\d+)(s|min|m|h)?", value)
    if not match:
        raise ValueError(f"unsupported systemd duration {value!r}")
    return int(match.group(1)) * {None: 1, "s": 1, "min": 60, "m": 60, "h": 3600}[match.group(2)]


def weekly_starts(calendar: str) -> list[int]:
    match = re.fullmatch(r"(?:(Mon|Tue|Wed|Thu|Fri|Sat|Sun) )?\*-\*-\* (\d\d):(\d\d):(\d\d)", calendar)
    if not match:
        raise ValueError(f"unsupported OnCalendar expression {calendar!r}")
    day = WEEKDAYS.get(match.group(1), 0)
    hour, minute, second = map(int, match.groups()[1:])
    if hour > 23 or minute > 59 or second > 59:
        raise ValueError(f"invalid OnCalendar time {calendar!r}")
    stamp = day * 86400 + hour * 3600 + minute * 60 + second
    return [stamp] if match.group(1) else [d * 86400 + hour * 3600 + minute * 60 + second for d in range(7)]


def weekly_segments(calendar: str, duration: int) -> list[tuple[int, int]]:
    if duration < 0 or duration >= WEEK:
        raise ValueError("timer start window duration must be nonnegative and less than one week")
    segments = []
    for start in weekly_starts(calendar):
        end = start + duration
        if end < WEEK:
            segments.append((start, end))
        elif end == WEEK:
            segments.extend(((start, WEEK), (0, 0)))
        else:
            segments.extend(((start, WEEK), (0, end - WEEK)))
    return sorted(segments)


def windows_overlap(calendar_a: str, duration_a: int, calendar_b: str, duration_b: int) -> bool:
    """Compare weekly circular windows in linear time after splitting week wraps."""
    a = weekly_segments(calendar_a, duration_a)
    b = weekly_segments(calendar_b, duration_b)
    i = j = 0
    while i < len(a) and j < len(b):
        if a[i][0] <= b[j][1] and b[j][0] <= a[i][1]:
            return True
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return False


def main() -> int:
    try:
        schedules = load_schedules(ROOT / "platform/maintenance.json")
        timers = []
        for name, entry in schedules.items():
            duration = duration_seconds(entry["jitter"]) + duration_seconds(entry["accuracy"])
            # Parse now, even if no pair would otherwise require this schedule.
            weekly_segments(entry["calendar"], duration)
            timers.append((name, entry["calendar"], duration))
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1

    failed = False
    for i, (name_a, calendar_a, duration_a) in enumerate(timers):
        for name_b, calendar_b, duration_b in timers[i + 1:]:
            if windows_overlap(calendar_a, duration_a, calendar_b, duration_b):
                print(f"FAIL {name_a} / {name_b}: possible default timer start windows overlap")
                failed = True
    if not failed:
        print(f"PASS: {len(timers)} shipped default timer start windows are disjoint over a cyclic week")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
