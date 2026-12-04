"""Minute-granular interval helpers.

Every moment is an absolute minute offset; every interval is half-open
[start, end).  Authourisation and overlap logic reduces to interval arithmetic.
"""

from __future__ import annotations

import datetime

Interval = tuple[int, int]


def minute_of(ts: str) -> int:
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError("timestamp must be a non-empty string")
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        raise ValueError(f"not an ISO-8601 timestamp: {ts!r}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return int(dt.timestamp() // 60)


def iso(minute: int) -> str:
    return datetime.datetime.fromtimestamp(
        minute * 60, datetime.timezone.utc
    ).strftime("%Y-%m-%dT%H:%M")


def interval(start: str, end: str) -> Interval:
    """Validate and convert an ISO pair; raises ValueError for bad/empty ranges."""
    try:
        a, b = minute_of(start), minute_of(end)
    except ValueError as e:
        raise ValueError(str(e)) from None
    if a > b:
        raise ValueError("end is before start")
    return (a, b)


def overlaps(a: Interval, b: Interval) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def intersect(a: Interval, b: Interval) -> Interval | None:
    s, e = max(a[0], b[0]), min(a[1], b[1])
    return (s, e) if s < e else None


def subtract(a: Interval, b: Interval) -> list[Interval]:
    if not overlaps(a, b):
        return [a]
    out = []
    if a[0] < b[0]:
        out.append((a[0], b[0]))
    if a[1] > b[1]:
        out.append((b[1], a[1]))
    return out


def subtract_all(base: list[Interval], remove: list[Interval]) -> list[Interval]:
    out = list(base)
    for r in merge(remove):
        out = [p for a in out for p in subtract(a, r)]
    return merge(out)


def merge(intervals: list[Interval]) -> list[Interval]:
    ordered = sorted(iv for iv in intervals if iv[1] > iv[0])
    out: list[Interval] = []
    for s, e in ordered:
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def total(intervals: list[Interval]) -> int:
    return sum(e - s for s, e in merge(intervals))


def render(intervals: list[Interval]) -> list[str]:
    return [f"{iso(s)}/{iso(e)}" for s, e in merge(intervals)]


def intersect_all(intervals: list[Interval], base: Interval) -> list[Interval]:
    """Portions of `intervals` inside `base` (both clipped and merged)."""
    out = []
    for iv in merge(intervals):
        hit = intersect(iv, base)
        if hit:
            out.append(hit)
    return out


