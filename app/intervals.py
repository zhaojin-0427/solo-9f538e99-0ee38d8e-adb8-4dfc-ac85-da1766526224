"""Half-open integer interval utilities.

Intervals are ``(start, end)`` tuples meaning ``start <= x < end``.
All helpers return sorted, merged, non-empty intervals.
"""

from __future__ import annotations

from typing import Iterable

Interval = tuple[int, int]


def normalize(intervals: Iterable[Interval]) -> list[Interval]:
    """Sort and merge overlapping or touching intervals."""

    ordered = sorted((int(s), int(e)) for s, e in intervals if e > s)
    merged: list[Interval] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return merged


def intersect(a: Iterable[Interval], b: Iterable[Interval]) -> list[Interval]:
    """Return the intersection of two interval sets."""

    left = normalize(a)
    right = normalize(b)
    result: list[Interval] = []
    i = j = 0
    while i < len(left) and j < len(right):
        lo = max(left[i][0], right[j][0])
        hi = min(left[i][1], right[j][1])
        if lo < hi:
            result.append((lo, hi))
        if left[i][1] < right[j][1]:
            i += 1
        else:
            j += 1
    return result


def subtract(a: Iterable[Interval], b: Iterable[Interval]) -> list[Interval]:
    """Return the parts of ``a`` not covered by ``b``."""

    left = normalize(a)
    right = normalize(b)
    result: list[Interval] = []
    j = 0
    for start, end in left:
        cursor = start
        while j < len(right) and right[j][1] <= cursor:
            j += 1
        k = j
        while cursor < end and k < len(right) and right[k][0] < end:
            if right[k][0] > cursor:
                result.append((cursor, right[k][0]))
            cursor = max(cursor, right[k][1])
            k += 1
        if cursor < end:
            result.append((cursor, end))
    return result


def clip(intervals: Iterable[Interval], lo: int, hi: int) -> list[Interval]:
    """Restrict intervals to ``[lo, hi)``."""

    result: list[Interval] = []
    for start, end in normalize(intervals):
        s = max(start, lo)
        e = min(end, hi)
        if s < e:
            result.append((s, e))
    return result
