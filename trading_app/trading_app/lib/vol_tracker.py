"""
The NVDA implied-vs-realized volatility tracker's rules, with no I/O (nvda_vol_tracker.py does the LSEG pulls and the
file; tests in trading_app/tests/vol_tracker/).

Per session D:
  realized  rv21: the sample standard deviation (ddof=1) of the last 21 daily log returns of NVDA's closes through D,
            times sqrt(252);
  expiry    the first weekly NVDA expiry at least MIN_DAYS calendar days after D: a Friday, or the Thursday before it
            when that Friday is an NYSE holiday (FRIDAY_HOLIDAYS);
  strike    the listed strike nearest D's close (candidates on the $2.50 grid, nearest first);
  implied   the mean of that expiry and strike's call and put implied volatilities at D's close (one side alone when
            only one is served).
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Iterable, Sequence

MIN_DAYS = 4            # calendar days from D to the expiry it reads: Monday -> that Friday, Tuesday-Friday -> next
WINDOW = 21             # daily log returns in realized volatility
YEAR = 252              # sessions a year, to annualize
START = dt.date(2024, 7, 1)   # the first session tracked: after NVDA's 10-for-1 split (June 10, 2024)
GRID = 2.5             # NVDA's weekly strikes near the money are $2.50 apart ($5 multiples among them)

# NYSE holidays that fall on a Friday, 2024-2027: the weekly expiry moves to the Thursday before.
FRIDAY_HOLIDAYS = frozenset(dt.date.fromisoformat(d) for d in (
    "2024-03-29",                                   # Good Friday
    "2025-04-18", "2025-07-04",                     # Good Friday, Independence Day
    "2026-04-03", "2026-06-19", "2026-07-03",       # Good Friday, Juneteenth, Independence Day (observed)
    "2026-12-25", "2027-01-01",                     # Christmas, New Year's Day
    "2027-03-26", "2027-06-18", "2027-12-24",       # Good Friday, Juneteenth (observed), Christmas (observed)
))


def rv21(closes: Sequence[float]) -> float | None:
    """Annualized realized volatility from the last WINDOW + 1 closes (WINDOW log returns); None when too few."""
    if len(closes) < WINDOW + 1:
        return None
    c = [float(x) for x in closes[-(WINDOW + 1):]]
    if any(not (x > 0) for x in c):
        raise ValueError("closes must be positive")
    r = [math.log(c[i] / c[i - 1]) for i in range(1, len(c))]
    m = sum(r) / len(r)
    var = sum((x - m) ** 2 for x in r) / (len(r) - 1)
    return math.sqrt(var) * math.sqrt(YEAR)


def weekly_expiry(friday: dt.date) -> dt.date:
    """The expiry of the week ending on `friday`: that Friday, or Thursday when the Friday is a holiday."""
    if friday.weekday() != 4:
        raise ValueError(f"{friday} is not a Friday")
    return friday - dt.timedelta(days=1) if friday in FRIDAY_HOLIDAYS else friday


def expiry_for(d: dt.date) -> dt.date:
    """The first weekly expiry at least MIN_DAYS calendar days after session D."""
    earliest = d + dt.timedelta(days=MIN_DAYS)
    friday = earliest + dt.timedelta(days=(4 - earliest.weekday()) % 7)
    e = weekly_expiry(friday)
    if e < earliest:                       # a holiday Thursday came too soon: the next week's
        e = weekly_expiry(friday + dt.timedelta(days=7))
    return e


def strike_candidates(close: float, n: int = 4) -> list[float]:
    """Strikes to try for the at-the-money one, nearest the close first (ties: the lower strike), on the $2.50 grid
    (a $5-only stretch of the chain is covered too: every other candidate is a $5 multiple); the first `n`."""
    lo = math.floor(close / GRID) * GRID
    out = {round(k, 2) for k in (lo - GRID, lo, lo + GRID, lo + 2 * GRID) if k > 0}
    return sorted(out, key=lambda k: (abs(k - close), k))[:n]


def implied(iv_call: float | None, iv_put: float | None) -> tuple[float | None, str | None]:
    """The tracker's implied volatility from the two sides, and which side it came from alone (None when both)."""
    ok = lambda x: x is not None and math.isfinite(x) and x > 0
    c, p = ok(iv_call), ok(iv_put)
    if c and p:
        return (iv_call + iv_put) / 2, None
    if c:
        return iv_call, "call"
    if p:
        return iv_put, "put"
    return None, None


def missing_sessions(sessions: Iterable[dt.date], rows: Sequence[dict], start: dt.date = START) -> list[dt.date]:
    """Sessions from `start` after the last row already recorded (rows are append-only: a recorded session is never
    redone, and nothing before the last recorded one is filled in)."""
    last = dt.date.fromisoformat(rows[-1]["date"]) if rows else None
    return sorted(d for d in set(sessions) if d >= start and (last is None or d > last))


def rolling_mean(xs: Sequence[float], n: int) -> list[float | None]:
    """The mean of the last n values at each point (None until n are there)."""
    out, s = [], 0.0
    for i, x in enumerate(xs):
        s += x
        if i >= n:
            s -= xs[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out


def check_rows(rows: Sequence[dict]) -> list[str]:
    """What is wrong with the file's rows: dates strictly increasing and ISO, vols as decimals in a sane range."""
    bad, prev = [], None
    for r in rows:
        try:
            d = dt.date.fromisoformat(r["date"])
        except (KeyError, TypeError, ValueError):
            bad.append(f"a row without an ISO date: {r!r}")
            continue
        if prev is not None and d <= prev:
            bad.append(f"{d} is not after {prev}")
        prev = d
        for k in ("rv21", "iv", "iv_call", "iv_put"):
            v = r.get(k)
            if v is not None and not (0.0 < v < 5.0):
                bad.append(f"{d}: {k} {v} is not a decimal volatility")
        if r.get("iv") is not None and dt.date.fromisoformat(r["expiry"]) < d + dt.timedelta(days=MIN_DAYS):
            bad.append(f"{d}: expiry {r['expiry']} is too close")
    return bad
