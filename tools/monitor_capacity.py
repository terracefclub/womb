"""Bounded local /var/lib capacity samples for the one-shot evaluator."""

import math
import os

DAY = 86400
LIMIT = 15
SUBJECT = "host-capacity"
REASONS = {"capacity_unavailable", "space_low", "space_forecast"}


def validate(history, now):
    if not isinstance(history, list) or len(history) > LIMIT:
        raise ValueError
    previous = None
    for row in history:
        if not isinstance(row, list) or len(row) != 4 or any(type(n) is not int for n in row):
            raise ValueError
        timestamp, device, total, free = row
        if not (0 < timestamp <= now and 0 <= device < 2**64 and 0 <= free <= total < 2**70 and total > 0):
            raise ValueError
        if previous and (row[1:3] != previous[1:3] or not DAY <= timestamp - previous[0] <= 2 * DAY):
            raise ValueError
        previous = row


def sample(now):
    fd = os.open("/var/lib", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        device = os.fstat(fd).st_dev
        info = os.fstatvfs(fd)
    finally:
        os.close(fd)
    return [now, device, info.f_blocks * info.f_frsize, max(0, info.f_bavail) * info.f_frsize]


def forecast(history, available):
    """Convert a two-sided slope interval to days. Never infer growth from flat/noisy observations."""
    n = len(history)
    if n < 7:
        return None
    xs = [(row[0] - history[0][0]) / DAY for row in history]
    ys = [history[0][3] - row[3] for row in history]
    xbar, ybar = sum(xs) / n, sum(ys) / n
    xx = sum((x - xbar) ** 2 for x in xs)
    slope = sum((x - xbar) * (y - ybar) for x, y in zip(xs, ys)) / xx
    errors = sum((y - ybar - slope * (x - xbar)) ** 2 for x, y in zip(xs, ys))
    # Student t 97.5th percentile for five degrees of freedom, rounded up.
    half = 2.571 * math.sqrt(errors / ((n - 2) * xx))
    if slope <= half or available > 365 * slope:
        return None

    def days(rate):
        return round(available / rate, 2) if available <= rate * 365 else None

    return {"days": days(slope), "earliest": days(slope + half), "latest": days(slope - half)}


def observe(state, now):
    history = state.setdefault("capacity", [])
    if SUBJECT not in state["subjects"]:
        state["subjects"] = sorted([*state["subjects"], SUBJECT])
    try:
        current = sample(now)
        validate([current], now)
    except (OSError, ValueError, OverflowError):
        return "capacity_unavailable", {"status": "unavailable"}
    if history and (current[1:3] != history[-1][1:3] or now - history[-1][0] > 2 * DAY):
        history.clear()
    if not history or now >= history[-1][0] + DAY:
        history.append(current)
        del history[:-LIMIT]
    total, free = current[2:]
    estimate = forecast(history, free)
    reason = None
    if free * 10 <= total:
        reason = "space_low"
    elif estimate and estimate["latest"] is not None and estimate["latest"] <= 7:
        reason = "space_forecast"
    return reason, {"status": reason or "ok", "available_bytes": free, "total_bytes": total,
                    "samples": len(history), "forecast": estimate}
