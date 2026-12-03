"""Bangladesh + global festival calendar -> numeric features and event lists.

Bangladesh public holidays (incl. lunar Eid / Ashura etc.) come from the `holidays` package; Durga Puja
(Bijoya Dashami) is taken from the Hindu-lunisolar table (can differ by a day locally). Global/commercial
events are added on top. Nothing here invents sales effects: the model only learns a festival's effect if that
festival (or its group) actually appears in the user's own sales history.
"""
import calendar as _cal
from datetime import date, timedelta
from functools import lru_cache

import holidays
import numpy as np

GROUPS = ("fitr", "adha", "other")
N_FEATURES = 8  # fitr_pre, fitr_on, adha_pre, adha_on, other_pre, other_on, post_festival, public_holiday
GROUP_LABEL = {"fitr": "Eid ul-Fitr", "adha": "Eid ul-Adha", "other": "Other festivals"}

# Bengali holiday name -> (English name, group, days of "shopping window" before the festival)
_BD = [
    ("ঈদুল ফিতর", "Eid ul-Fitr", "fitr", 25),
    ("ঈদুল আজহা", "Eid ul-Adha", "adha", 12),
    ("পহেলা বৈশাখ", "Pohela Boishakh", "other", 10),
    ("বড়দিন", "Christmas", "other", 5),
]


def _cluster(dates: list[date]) -> list[tuple[date, date]]:
    out: list[tuple[date, date]] = []
    for d in sorted(dates):
        if out and (d - out[-1][1]).days <= 1:
            out[-1] = (out[-1][0], d)
        else:
            out.append((d, d))
    return out


def _black_friday(year: int) -> date:
    d = date(year, 11, 1)
    first_friday = d + timedelta(days=(4 - d.weekday()) % 7)
    return first_friday + timedelta(days=21)


@lru_cache(maxsize=256)
def _events_for_year(year: int) -> tuple[tuple[str, str, date, date, int], ...]:
    if not date.min.year <= year <= date.max.year:
        raise ValueError("year must be between 1 and 9999")

    events = []
    bd = holidays.country_holidays("BD", years=[year], language="bn")
    for key, en, group, pre in _BD:
        days = [d for d, n in bd.items() if key in n]
        for s, e in _cluster(days):
            events.append({"name": en, "group": group, "start": s, "end": e, "pre": pre})
    indian = holidays.country_holidays("IN", years=[year], language="en_US")
    days = [d for d, n in indian.items() if "Dussehra" in n]
    for s, e in _cluster(days):
        events.append({"name": "Durga Puja (Bijoya Dashami)", "group": "other", "start": s, "end": e, "pre": 10})
    fixed = [
        ("Pohela Falgun", date(year, 2, 13), 3),
        ("Valentine's Day", date(year, 2, 14), 3),
        ("11.11 Sale", date(year, 11, 11), 3),
        ("Black Friday", _black_friday(year), 3),
        ("12.12 Sale", date(year, 12, 12), 3),
        ("New Year's Eve", date(year, 12, 31), 3),
    ]
    for name, d, pre in fixed:
        events.append({"name": name, "group": "other", "start": d, "end": d, "pre": pre})
    return tuple((e["name"], e["group"], e["start"], e["end"], e["pre"]) for e in events)


def events_for_year(year: int) -> tuple[dict, ...]:
    """Return fresh event objects so callers cannot mutate the cached calendar."""
    return tuple(
        {"name": name, "group": group, "start": start, "end": end, "pre": pre}
        for name, group, start, end, pre in _events_for_year(year)
    )


def events_between(start: date, end: date) -> list[dict]:
    """Festival events that overlap [start, end], including events already underway."""
    if start > end:
        raise ValueError("start must be on or before end")

    out = []
    for y in range(start.year, end.year + 1):
        out += [e for e in events_for_year(y) if e["end"] >= start and e["start"] <= end]
    return sorted(out, key=lambda e: e["start"])


@lru_cache(maxsize=64)
def _daily_matrix(start: date, end: date) -> np.ndarray:
    n = (end - start).days + 1
    m = np.zeros((n, N_FEATURES))
    gi = {g: i for i, g in enumerate(GROUPS)}

    def put(col: int, d: date, val: float) -> None:
        i = (d - start).days
        if 0 <= i < n:
            m[i, col] = max(m[i, col], val)

    events = []
    for y in range(max(date.min.year, start.year - 1), min(date.max.year, end.year + 1) + 1):
        events += events_for_year(y)
    for e in events:
        g = gi[e["group"]]
        for k in range(1, e["pre"] + 1):
            put(2 * g, e["start"] - timedelta(days=k), 1 - (k - 1) / e["pre"])
        d = e["start"]
        while d <= e["end"]:
            put(2 * g + 1, d, 1.0)
            d += timedelta(days=1)
        if e["group"] in ("fitr", "adha"):
            for k in range(1, 8):
                put(6, e["end"] + timedelta(days=k), 1 - (k - 1) / 7)

    bd = holidays.country_holidays("BD", years=range(start.year, end.year + 1), language="bn")
    for d in bd:
        put(7, d, 1.0)
    return m


def daily_matrix(start: date, end: date) -> np.ndarray:
    """Return festival features without exposing the cached mutable array."""
    if start > end:
        raise ValueError("start must be on or before end")
    return _daily_matrix(start, end).copy()


def bucket_matrix(starts: list, unit: str) -> np.ndarray:
    """Festival features per bucket (mean of the daily features over the bucket's days)."""
    if unit not in {"day", "week", "month", "year"}:
        raise ValueError("unit must be day, week, month, or year")
    if unit == "year" or not starts:
        return np.zeros((len(starts), 0))

    def span(s: date) -> date:
        if unit == "day":
            return s
        if unit == "week":
            return s + timedelta(days=6)
        return date(s.year, s.month, _cal.monthrange(s.year, s.month)[1])

    lo, hi = min(starts), max(span(s) for s in starts)
    daily = daily_matrix(lo, hi)
    rows = []
    for s in starts:
        a, b = (s - lo).days, (span(s) - lo).days
        rows.append(daily[a : b + 1].mean(axis=0))
    return np.array(rows)
