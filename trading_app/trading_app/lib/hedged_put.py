"""
The payoff tracker's rules (config/tc_hedged_put.yaml, registered 2026-12-01), with no I/O: one sold put a week,
delta-hedged at each close and unhedged. nvda_vol_tracker.py pulls the puts' quotes and writes
docs/data/nvda_hedged_put.json; tests in trading_app/tests/vol_tracker/test_hedged_put.py.

  weeks   every tracker row dated on a Monday whose expiry falls in the same week (Thursday or Friday), 2024-07-01 on,
          with put_strike and iv present; a week without such a Monday row is left out and counted;
  entry   at the Monday close, sell one put (100 shares) at the row's put_strike and expiry at its closing BID (no bid
          or a bid of 0: left out and counted);
  hedge   at each session close from the entry through the session before the expiry, hold delta x 100 shares, delta
          the Black-Scholes put delta at that close with the put's own IMP_VOLT that day (calendar basis, T = days to
          the expiry / 365, r = 0, no dividend); a day without IMP_VOLT keeps the previous delta; share trades at the
          close cost COST (5 bp) of their value; the hedge is closed at the expiry close;
  settle  max(K - S, 0) x 100 at the expiry close, cash;
  P&L     hedged = 100 x bid - payoff + hedge gains - hedge costs; unhedged = 100 x bid - payoff (dollars a contract).
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Sequence

SHARES = 100
COST = 0.0005            # the weekly test's stress cost on shares: 5 bp of the value traded
START = dt.date(2024, 7, 1)

NO_MONDAY = "no Monday session"
NEXT_WEEK = "Monday's expiry not in the same week"
NO_PUT = "no sold put on the tracker row"
NOT_SERVED = "put not served by LSEG"
NO_BID = "no bid at the entry close"
NO_IV = "no implied volatility at the entry close"
REASONS = (NO_MONDAY, NEXT_WEEK, NO_PUT, NOT_SERVED, NO_BID, NO_IV)


def ncdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def put_delta(s: float, k: float, iv: float, days: int) -> float:
    """The Black-Scholes put delta, N(d1) - 1, with r = 0 and no dividend, T = days / 365 (LSEG's calendar basis)."""
    if not (s > 0 and k > 0 and iv > 0 and days > 0):
        raise ValueError("s, k, iv and days must be positive")
    t = days / 365.0
    d1 = (math.log(s / k) + iv * iv * t / 2) / (iv * math.sqrt(t))
    return ncdf(d1) - 1.0


def mondays(first: dt.date, last: dt.date) -> list[dt.date]:
    """Every Monday from the week of `first` through `last`."""
    m, out = first - dt.timedelta(days=first.weekday()), []
    while m <= last:
        out.append(m)
        m += dt.timedelta(days=7)
    return out


def week_plan(rows: Sequence[dict], start: dt.date | None = None) -> tuple[list[dict], list[dict]]:
    """The weeks the tracker file defines: (candidates, left out). A candidate is a Monday row with a same-week expiry
    and a sold put; a week is left out, with its reason, when its Monday is not a session or that row does not
    qualify. Weeks whose Monday is after the file's last row are not listed at all."""
    start = START if start is None else start
    by_date = {r["date"]: r for r in rows}
    last = dt.date.fromisoformat(rows[-1]["date"]) if rows else start
    cands, out = [], []
    for m in mondays(start, last):
        if m < start:
            continue
        r = by_date.get(m.isoformat())
        if r is None:
            out.append({"week": m.isoformat(), "reason": NO_MONDAY})
            continue
        e = dt.date.fromisoformat(r["expiry"])
        if not (e - m).days <= 4:
            out.append({"week": m.isoformat(), "reason": NEXT_WEEK})
        elif r.get("put_strike") is None or r.get("iv") is None:
            out.append({"week": m.isoformat(), "reason": NO_PUT})
        else:
            cands.append({"entry": m.isoformat(), "expiry": r["expiry"], "strike": float(r["put_strike"])})
    return cands, out


def simulate(entry: dt.date, expiry: dt.date, strike: float, bid: float, closes: dict, ivs: dict) -> dict:
    """One week's hedged and unhedged P&L. `closes` holds the session closes from the entry through the expiry (date ->
    close), `ivs` the put's IMP_VOLT / 100 by date (missing days keep the previous delta). The caller has checked the
    bid and the entry's implied volatility."""
    days = sorted(d for d in closes if entry <= d <= expiry)
    if not days or days[0] != entry or days[-1] != expiry:
        raise ValueError("closes must run from the entry through the expiry")
    shares, delta, gains, costs, out = 0.0, None, 0.0, 0.0, []
    for i, d in enumerate(days):
        s = float(closes[d])
        if i:
            gains += shares * (s - float(closes[days[i - 1]]))
        if d < expiry:
            iv = ivs.get(d)
            if iv is not None and iv > 0:
                delta = put_delta(s, strike, iv, (expiry - d).days)
            if delta is None:
                raise ValueError("no implied volatility at the entry")
            target = delta * SHARES
        else:
            iv, target = ivs.get(d), 0.0                                  # the hedge closes at the expiry close
        costs += abs(target - shares) * s * COST
        shares = target
        out.append({"date": d.isoformat(), "close": round(s, 4), "iv": None if iv is None else round(iv, 6),
                    "delta": None if d == expiry else round(delta, 6), "shares": round(shares, 4)})
    s_exp = float(closes[expiry])
    payoff = max(strike - s_exp, 0.0) * SHARES
    unhedged = SHARES * bid - payoff
    return {"entry": entry.isoformat(), "expiry": expiry.isoformat(), "strike": strike, "bid": bid,
            "close_entry": round(float(closes[entry]), 4), "close_expiry": round(s_exp, 4),
            "payoff": round(payoff, 2), "hedge_gains": round(gains, 2), "hedge_costs": round(costs, 2),
            "hedged": round(unhedged + gains - costs, 2), "unhedged": round(unhedged, 2), "days": out}


def open_marks(entry: dt.date, expiry: dt.date, strike: float, bid: float, closes: dict, ivs: dict,
               mid_last: float | None) -> dict:
    """The open week (entered, not expired) marked at the latest close in `closes`: the hedge as simulate() holds it so
    far (not closed), the put at its closing mid. Never counted in totals."""
    days = sorted(d for d in closes if entry <= d < expiry)
    shares, delta, gains, costs, out = 0.0, None, 0.0, 0.0, []
    for i, d in enumerate(days):
        s = float(closes[d])
        if i:
            gains += shares * (s - float(closes[days[i - 1]]))
        iv = ivs.get(d)
        if iv is not None and iv > 0:
            delta = put_delta(s, strike, iv, (expiry - d).days)
        if delta is None:
            raise ValueError("no implied volatility at the entry")
        costs += abs(delta * SHARES - shares) * s * COST
        shares = delta * SHARES
        out.append({"date": d.isoformat(), "close": round(s, 4), "iv": None if iv is None else round(iv, 6),
                    "delta": round(delta, 6), "shares": round(shares, 4)})
    unhedged = None if mid_last is None else SHARES * (bid - mid_last)
    return {"entry": entry.isoformat(), "expiry": expiry.isoformat(), "strike": strike, "bid": bid,
            "as_of": days[-1].isoformat() if days else None,
            "mark_unhedged": None if unhedged is None else round(unhedged, 2),
            "mark_hedged": None if unhedged is None else round(unhedged + gains - costs, 2), "days": out}


def counts(left_out: Sequence[dict]) -> dict:
    c = {r: 0 for r in REASONS}
    for x in left_out:
        c[x["reason"]] = c.get(x["reason"], 0) + 1
    return {k: v for k, v in c.items() if v}


def summary(weeks: Sequence[dict]) -> dict:
    """Totals, the share of weeks above 0, the mean and its t-statistic, for the hedged and unhedged P&Ls."""
    out = {"weeks": len(weeks)}
    for k in ("hedged", "unhedged"):
        x = [w[k] for w in weeks]
        n = len(x)
        m = sum(x) / n if n else None
        sd = math.sqrt(sum((v - m) ** 2 for v in x) / (n - 1)) if n > 1 else None
        out[k] = {"total": round(sum(x), 2), "above_0": sum(v > 0 for v in x), "mean": None if m is None else round(m, 2),
                  "t": None if not sd else round(m / (sd / math.sqrt(n)), 3)}
    return out
