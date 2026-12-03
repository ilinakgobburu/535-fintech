#!/usr/bin/env python3
"""
The thesis tracker: NVDA's weekly at-the-money implied volatility against its 21-day realized volatility, one row per
NYSE session from 2024-07-01, in docs/data/nvda_vol_tracker.json, which the trend-condor page charts
(docs/assets/nvda_vol_tracker.js).

Run by .github/workflows/nvda-vol-tracker.yml every weeknight at 23:15 New York time in winter (04:15 UTC), again with
--retry at 05:45 (10:45 UTC), and from its Run workflow button; the first fill ran on a laptop.
  1. read the file (rows are append-only: a recorded session is never redone) and find the sessions after its last
     row whose close is final: every session before today, and today's once it is 18:00 New York or later;
  2. log in to LSEG (lseg_login.py, never taking over another session; in the Action only after lseg_wait.py has seen
     no other LSEG workflow queued or running) for NVDA's unadjusted closes, then, for each missing session D, the
     at-the-money call and put of the first weekly expiry at least four calendar days after D, one RIC per request,
     each request paced; each option RIC is asked once for the sessions that read it;
  3. compute each row with trading_app/trading_app/lib/vol_tracker.py (no I/O): realized from the last 21 daily log
     returns, implied as the mean of LSEG's IMP_VOLT for the call and the put at D's close;
  4. write the file to a temporary file beside it and rename it into place, so a failure leaves the old file whole.

A session whose options have no implied volatility on LSEG yet is not final when it is one of the two latest sessions:
it and every later session are left for the next run (the retry, or the next night); an older one is a hole in LSEG's
history and is recorded with implied null. The run stops cleanly, keeping the rows it finished, at its attempt cap
(--max-attempts), on LSEG's daily limit, on a session that is taken over, or after 10 failed requests in a row.
On a laptop it refuses outside 12:00-21:30 New York, when the class's nightly Actions use the same LSEG login.

    python3 nvda_vol_tracker.py                          # fill every missing final session
    python3 nvda_vol_tracker.py --dry-run                # print what would be written, write nothing
    python3 nvda_vol_tracker.py --max-attempts 3000      # the first fill (from 2024-07-01)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "trading_app"))
from trading_app.lib import hedged_put as HP  # noqa: E402
from trading_app.lib import vol_tracker as VT  # noqa: E402
from trading_app.lib.ric import build_option_ric  # noqa: E402

try:
    import lseg.data as ld
except ImportError:          # the tests replace it; the Action installs lseg-data
    ld = None

OUT = ROOT / "docs" / "data" / "nvda_vol_tracker.json"
HEDGED_OUT = ROOT / "docs" / "data" / "nvda_hedged_put.json"     # the payoff tracker (config/tc_hedged_put.yaml)
STOCK, ROOT_SYMBOL = "NVDA.O", "NVDA"
NY = ZoneInfo("America/New_York")
PAUSE = 0.4              # seconds after every LSEG request: the course guideline is at most 3 a second
RETRY_PAUSE = 5.0        # seconds before the one repeat of a request LSEG failed on (any error but UNLISTED)
UNLISTED = ("the universe is not found",   # LSEG's answers for a RIC it does not know or has no rows for
            "no data to return")         # (lower case); a strike NVDA does not list gets the second
FAILS_IN_A_ROW = 10
DEFAULT_ATTEMPTS = 300
FINAL_AFTER = dt.time(18, 0)              # today's close counts as final from this New York time
WINDOW_OPEN, WINDOW_CLOSE = dt.time(12, 0), dt.time(21, 30)   # a laptop's only LSEG hours (New York)
LEAD = dt.timedelta(days=4)   # LSEG's history can leave out the start date itself: every option request starts
                              # this much earlier (rows before the sessions asked for are ignored)
RECENT = 2               # the latest sessions whose missing implied volatility means "not final yet"
DEFINITION = {
    "implied": "LSEG's implied volatility (IMP_VOLT) of NVDA's at-the-money call and put at the close, averaged: the "
               "first weekly expiry at least 4 calendar days after the session, the listed strike nearest the close",
    "realized": "the sample standard deviation of NVDA's last 21 daily log returns, times sqrt(252), from LSEG's "
                "split-adjusted closes (the at-the-money and sold-put strikes use the unadjusted session close)",
    "sold_put": "iv_put20: LSEG's IMP_VOLT of the same expiry's put at put_strike, the listed strike nearest K* = S x "
                "exp(-0.8416 x iv x sqrt(T) - iv^2 x T / 2), T = calendar days to the expiry / 365: the put with "
                "N(-d2) = 0.20 at the at-the-money iv (config/tc_put_skew.yaml)",
    "basis": "implied values are LSEG's, on its calendar-day basis; the page puts them on trading days",
    "units": "decimals: 0.45 is 45% a year",
    "source": "LSEG, pulled each weeknight by .github/workflows/nvda-vol-tracker.yml",
}


HP_DEFINITION = {
    "weeks": "every tracker row dated on a Monday whose expiry falls in the same week, 2024-07-01 on, with a sold put; "
             "the others are left out and counted by reason",
    "trade": "sell one put (100 shares) at the Monday close at the row's put_strike and expiry, at its closing bid; "
             "hedged: hold delta x 100 shares at each close through the session before the expiry, delta the "
             "Black-Scholes put delta with the put's own LSEG IMP_VOLT that day (calendar basis, r = 0; a day without "
             "it keeps the previous delta), 5 bp on every share trade, the hedge closed at the expiry close",
    "pnl": "dollars a contract: unhedged = 100 x bid - max(K - S, 0) x 100 at the expiry close; hedged = unhedged + "
           "hedge gains - hedge costs",
    "scope": "the raw claim: every week, without the strategy's gate, its bought wing or its call side",
    "source": "LSEG (BID, ASK, IMP_VOLT of the put; closes from docs/data/nvda_vol_tracker.json), pulled each weeknight "
              "by .github/workflows/nvda-vol-tracker.yml",
}


class Stop(Exception):
    """A clean stop: keep the rows finished so far, ask no more."""


class NotFinal(Exception):
    """A recent session's options are not on LSEG yet."""


def now_ny() -> dt.datetime:
    return dt.datetime.now(NY).replace(tzinfo=None)


def window_problem(now: dt.datetime, env: dict | None = None) -> str | None:
    """Why a laptop may not log in now (None when it may). The Action (GITHUB_ACTIONS=true) runs at night by design."""
    env = os.environ if env is None else env
    if env.get("GITHUB_ACTIONS") == "true":
        return None
    t = now.time()
    if WINDOW_OPEN <= t < WINDOW_CLOSE:
        return None
    return (f"{now:%H:%M} New York is outside 12:00-21:30, when the class's nightly Actions use the same LSEG login: "
            f"no LSEG attempt from a laptop")


class Pull:
    """Paced LSEG requests with the run's cap and its clean stops."""

    def __init__(self, cap: int, get_history=None, sleep=time.sleep):
        self.cap, self.attempts, self.fails = cap, 0, 0
        self.get_history = get_history or (lambda **kw: ld.get_history(**kw))
        self.sleep = sleep

    def _once(self, **kw):
        if self.attempts >= self.cap:
            raise Stop(f"the run's cap of {self.cap} requests is reached")
        self.attempts += 1
        try:
            return self.get_history(**kw)
        finally:
            self.sleep(PAUSE)

    def history(self, **kw) -> pd.DataFrame | None:
        """A frame (empty when LSEG has no rows), or None when LSEG does not know the RIC."""
        for attempt in (1, 2):
            try:
                df = self._once(**kw)
                self.fails = 0
                return frame(df)
            except Stop:
                raise
            except Exception as exc:  # noqa: BLE001 - LSEG raises plain exceptions
                msg = str(exc).lower()
                if any(u in msg for u in UNLISTED):
                    self.fails = 0
                    return None
                if "limit" in msg and ("daily" in msg or "request" in msg) or "session" in msg and "closed" in msg:
                    raise Stop(f"LSEG stopped the run: {first_line(exc)}") from None
                self.fails += 1
                if self.fails >= FAILS_IN_A_ROW:
                    raise Stop(f"{FAILS_IN_A_ROW} failed requests in a row; the last: {first_line(exc)}") from None
                if attempt == 1:
                    self.sleep(RETRY_PAUSE)
        return pd.DataFrame()


def first_line(exc: Exception) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0][:160]


def frame(df) -> pd.DataFrame:
    if df is None or len(df) == 0:
        return pd.DataFrame()
    df = df.copy()
    df.index = pd.DatetimeIndex(pd.to_datetime(df.index)).normalize()
    return df[~df.index.duplicated(keep="first")].sort_index()


SPLIT_ADJUSTED = ["exchangeCorrection", "CCH"]   # CCH: LSEG's capital-change (split) adjustment


def closes(p: Pull, start: dt.date, end: dt.date, adjusted: bool = False) -> pd.Series:
    """NVDA's closes: as traded (the strikes are placed from these), or with `adjusted` split-adjusted by LSEG (CCH),
    for realized volatility, so a 21-day window across a split (NVDA's 10-for-1 of 2024-06-10) reads no jump."""
    df = p.history(universe=STOCK, fields=["TRDPRC_1"], interval="daily", start=str(start), end=str(end),
                   adjustments=SPLIT_ADJUSTED if adjusted else ["exchangeCorrection"])
    if df is None or df.empty or "TRDPRC_1" not in df:
        raise Stop(f"LSEG returned no {'split-adjusted ' if adjusted else ''}closes for {STOCK}")
    s = pd.to_numeric(df["TRDPRC_1"], errors="coerce").dropna()
    return pd.Series(s.to_numpy(float), index=[d.date() for d in s.index])


def split_problem(px: pd.Series, adj: pd.Series) -> str | None:
    """Why the split-adjusted closes cannot be used beside the unadjusted ones (None when they can): they must cover
    the same sessions, agree at the latest one (LSEG adjusts the past to the present), and differ elsewhere only by a
    factor of at least 1 that never rises going forward (a split divides the earlier closes)."""
    common = [d for d in px.index if d in adj.index]
    if not set(px.index[1:]) <= set(adj.index) or not set(adj.index[1:]) <= set(px.index):
        return "the split-adjusted closes do not cover the unadjusted closes' sessions"   # (either may lack its start)
    f = [px[d] / adj[d] for d in common]
    if abs(f[-1] - 1) > 1e-6:
        return f"the latest session's split factor is {f[-1]:.6f}, not 1"
    if any(x < 1 - 1e-6 for x in f) or any(b > a * (1 + 1e-6) for a, b in zip(f, f[1:])):
        return "the split factors are not a step down to 1"
    return None


class Options:
    """Each option RIC's IMP_VOLT, asked once for the sessions that read it."""

    def __init__(self, p: Pull, today: dt.date):
        self.p, self.today, self.cache = p, today, {}

    def iv(self, expiry: dt.date, strike: float, cp: str, start: dt.date, end: dt.date) -> pd.Series | None:
        key = (expiry, strike, cp)
        if key not in self.cache:
            self.cache[key] = self._fetch(expiry, strike, cp, start, end)
        return self.cache[key]

    def _fetch(self, expiry, strike, cp, start, end) -> pd.Series | None:
        # an expired option answers under its ^ RIC, but for some days after the expiry only under the live one
        forms = [False] if expiry >= self.today else [True, False]
        listed = False
        for expired in forms:
            ric = build_option_ric(ROOT_SYMBOL, expiry, strike, cp, expired=expired)
            df = self.p.history(universe=ric, fields=["IMP_VOLT"], interval="daily", start=str(start - LEAD),
                                end=str(min(end, expiry)))
            if df is None:
                continue
            listed = True
            if df.empty or "IMP_VOLT" not in df:
                continue
            s = pd.to_numeric(df["IMP_VOLT"], errors="coerce").dropna() / 100.0
            if not s.empty:
                return pd.Series(s.to_numpy(float), index=[d.date() for d in s.index])
        return pd.Series(dtype=float) if listed else None


def atm_for(d: dt.date, e: dt.date, close: float, opts: Options, group: list[dt.date]) -> dict | None:
    """Session D's at-the-money fields (strike, iv_call, iv_put, iv, and one_side when one side alone is served) for
    expiry E, from the listed strike nearest the unadjusted close; None when no candidate has a D value."""
    for k in VT.strike_candidates(close):
        c = opts.iv(e, k, "C", group[0], group[-1])
        if c is None:                      # not listed: the next candidate
            continue
        p = opts.iv(e, k, "P", group[0], group[-1])
        ivc = float(c[d]) if d in c.index else None
        ivp = float(p[d]) if p is not None and d in p.index else None
        iv, side = VT.implied(ivc, ivp)
        if iv is None:
            continue
        out = {"strike": k, "iv_call": None if ivc is None else round(ivc, 6),
               "iv_put": None if ivp is None else round(ivp, 6), "iv": round(iv, 6)}
        if side:
            out["one_side"] = side
        return out
    return None


def row_for(d: dt.date, px: pd.Series, opts: Options, group: list[dt.date], adj: pd.Series | None = None) -> dict:
    """Session D's row; NotFinal is the caller's to decide (an older hole is recorded with implied null). Realized
    volatility reads the split-adjusted closes `adj` (the unadjusted ones when not given); the strikes, the close."""
    hist = px[px.index <= d]
    close = float(hist.iloc[-1])
    e = VT.expiry_for(d)
    row = {"date": d.isoformat(), "close": round(close, 4), "rv21": None, "expiry": e.isoformat(), "strike": None,
           "iv_call": None, "iv_put": None, "iv": None, "put_strike": None, "iv_put20": None}
    base = hist if adj is None else adj[adj.index <= d]
    rv = VT.rv21(list(base.to_numpy(float)))
    row["rv21"] = None if rv is None else round(rv, 6)
    atm = atm_for(d, e, close, opts, group)
    if atm is None:
        return row
    row.update(atm)
    return put20(row, opts, group)


def put20(row: dict, opts: Options, group: list[dt.date]) -> dict:
    """The row with its sold-put level (config/tc_put_skew.yaml): the listed put nearest K*, placed from the row's own
    at-the-money iv and close on LSEG's calendar basis; put_strike and iv_put20 null when no candidate is served."""
    d, e = dt.date.fromisoformat(row["date"]), dt.date.fromisoformat(row["expiry"])
    row = dict(row, put_strike=None, iv_put20=None)
    if row.get("iv") is None:
        return row
    kstar = VT.put20_target(row["close"], row["iv"], (e - d).days)
    for k in VT.strike_candidates(kstar):
        s = opts.iv(e, k, "P", group[0], group[-1])
        if s is None or d not in s.index:
            continue
        return dict(row, put_strike=k, iv_put20=round(float(s[d]), 6))
    return row


def add_put(p: Pull, rows: list[dict], today: dt.date) -> tuple[list, str]:
    """A one-off fill of the sold-put fields on rows recorded before they existed (rows without the put_strike key),
    each put RIC asked once for the sessions that read it; a stop keeps what is done (the rest keep no key)."""
    todo = [i for i, r in enumerate(rows) if "put_strike" not in r]
    groups: dict[str, list[int]] = {}
    for i in todo:
        groups.setdefault(rows[i]["expiry"], []).append(i)
    opts, out, done, note = Options(p, today), [dict(r) for r in rows], 0, ""
    try:
        for e in sorted(groups):
            idx = groups[e]
            dates = [dt.date.fromisoformat(rows[i]["date"]) for i in idx]
            for i in idx:
                out[i] = put20(rows[i], opts, dates)
                done += 1
    except Stop as exc:
        note = f"; stopped: {exc}"
    bad = VT.check_rows(out)
    if bad:
        sys.exit(f"the rows with the put fields are malformed ({'; '.join(bad[:3])}): nothing written.")
    return out, f"sold-put fields on {done} of {len(todo)} rows in {p.attempts} requests{note}"


def put_quotes(p: Pull, expiry: dt.date, strike: float, start: dt.date, end: dt.date,
               today: dt.date) -> pd.DataFrame | None:
    """One put's daily BID, ASK and IMP_VOLT from `start` to `end`: its ^ RIC once expired, the live one before that
    (and for some days after the expiry); None when LSEG serves neither."""
    for expired in ([False] if expiry >= today else [True, False]):
        ric = build_option_ric(ROOT_SYMBOL, expiry, strike, "P", expired=expired)
        df = p.history(universe=ric, fields=["BID", "ASK", "IMP_VOLT"], interval="daily", start=str(start - LEAD),
                       end=str(min(end, expiry)))
        if df is not None and not df.empty:
            return df
    return None


def _num(df: pd.DataFrame, col: str, d: dt.date) -> float | None:
    if col not in df:
        return None
    x = pd.to_numeric(df[col], errors="coerce")
    x = x[[t.date() == d for t in x.index]]
    return None if x.empty or pd.isna(x.iloc[0]) else float(x.iloc[0])


def empty_hedged() -> dict:
    return {"as_of": None, "definition": HP_DEFINITION, "weeks": [], "left_out": {"counts": {}, "weeks": []},
            "open": None}


def hedged_update(p: Pull, rows: list[dict], data: dict, today: dt.date) -> tuple[dict, str]:
    """The payoff tracker after this run: every week the tracker file defines and the file does not hold yet, once its
    expiry close is in the tracker (append-only: a recorded or left-out week is never redone); the open week is marked
    afresh. A stop keeps the weeks finished so far."""
    done = {w["entry"] for w in data["weeks"]} | {x["week"] for x in data["left_out"]["weeks"]}
    cands, left = HP.week_plan(rows)
    closes = {dt.date.fromisoformat(r["date"]): r["close"] for r in rows}
    last = max(closes)
    weeks, out, opened, note = list(data["weeks"]), list(data["left_out"]["weeks"]), None, ""
    out += [x for x in left if x["week"] not in done]
    try:
        for c in cands:
            m, e, k = dt.date.fromisoformat(c["entry"]), dt.date.fromisoformat(c["expiry"]), c["strike"]
            if c["entry"] in done:
                continue
            settled = e <= last
            df = put_quotes(p, e, k, m, min(e, last), today)
            why = (HP.NOT_SERVED if df is None else HP.NO_BID if not ((_num(df, "BID", m) or 0) > 0)
                   else HP.NO_IV if not ((_num(df, "IMP_VOLT", m) or 0) > 0) else None)
            if why:
                if settled:
                    out.append({"week": c["entry"], "reason": why})
                continue
            bid = _num(df, "BID", m)
            ivs = {t.date(): float(v) / 100.0 for t, v in pd.to_numeric(df["IMP_VOLT"], errors="coerce").dropna().items()}
            span = {d: v for d, v in closes.items() if m <= d <= min(e, last)}
            if settled:
                weeks.append(HP.simulate(m, e, k, bid, span, ivs))
            else:
                b, a = _num(df, "BID", last), _num(df, "ASK", last)
                mid = (b + a) / 2 if b is not None and a is not None and a >= b else None
                opened = HP.open_marks(m, e, k, bid, span, ivs, mid)
    except Stop as exc:
        note = f"; stopped: {exc}"
    weeks.sort(key=lambda w: w["entry"])
    out.sort(key=lambda x: x["week"])
    new = {"as_of": last.isoformat(), "definition": HP_DEFINITION, "weeks": weeks,
           "left_out": {"counts": HP.counts(out), "weeks": out}, "open": opened}
    added = len(weeks) - len(data["weeks"])
    return new, f"payoff tracker: {added} week(s) added, {len(out) - len(data['left_out']['weeks'])} left out{note}"


def read_hedged(path: Path) -> dict:
    if not path.exists():
        return empty_hedged()
    d = json.loads(path.read_text())
    if not isinstance(d.get("weeks"), list) or not isinstance((d.get("left_out") or {}).get("weeks"), list):
        sys.exit(f"{path.name} is malformed: nothing written.")
    return d


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=0, separators=(",", ":"))
        f.write("\n")
    os.replace(tmp, path)


HOLE_FIELDS = ("strike", "iv_call", "iv_put", "iv", "one_side", "put_strike", "iv_put20")


def holes(rows: list[dict]) -> list[int]:
    """Rows recorded without the at-the-money iv, or with it but without the sold put's iv_put20."""
    return [i for i, r in enumerate(rows) if r.get("iv") is None or ("put_strike" in r and r.get("iv_put20") is None)]


def refill_holes(p: Pull, rows: list[dict], today: dt.date) -> tuple[list[dict], dict]:
    """A one-off: re-ask (from LEAD before each session, as every option request now does) the options of the rows
    holes() finds, and fill only their HOLE_FIELDS in place; every other row and field stays as it is. A row whose
    at-the-money iv is filled also gets its sold put, placed from that iv as the nightly run does. A stop keeps what is
    done."""
    idx = holes(rows)
    groups: dict[str, list[int]] = {}
    for i in idx:
        groups.setdefault(rows[i]["expiry"], []).append(i)
    opts, out = Options(p, today), [dict(r) for r in rows]
    report = {"holes": len(idx), "atm_filled": [], "put_filled": [], "still_null": [], "stopped": None}
    try:
        for e in sorted(groups):
            g = groups[e]
            dates = sorted(dt.date.fromisoformat(rows[i]["date"]) for i in g)
            for i in g:
                r, new = rows[i], dict(rows[i])
                d = dt.date.fromisoformat(r["date"])
                if r.get("iv") is None:
                    atm = atm_for(d, dt.date.fromisoformat(e), r["close"], opts, dates)
                    if atm:
                        new.update(atm)
                        report["atm_filled"].append(r["date"])
                if new.get("iv") is not None and new.get("iv_put20") is None:
                    pt = put20(new, opts, dates)
                    new["put_strike"], new["iv_put20"] = pt["put_strike"], pt["iv_put20"]
                    if pt["iv_put20"] is not None:
                        report["put_filled"].append(r["date"])
                if new.get("iv") is None or new.get("iv_put20") is None:
                    report["still_null"].append({"date": r["date"], "missing": "iv" if new.get("iv") is None
                                                 else "iv_put20"})
                out[i] = new
    except Stop as exc:
        report["stopped"] = str(exc)
    bad = VT.check_rows(out)
    if bad:
        sys.exit(f"the refilled rows are malformed ({'; '.join(bad[:3])}): nothing written.")
    for i, (a, b) in enumerate(zip(rows, out)):
        changed = {k for k in set(a) | set(b) if a.get(k) != b.get(k)}
        if changed and (i not in idx or not changed <= set(HOLE_FIELDS)):
            sys.exit(f"refill would change {sorted(changed)} on {a['date']}: nothing written.")
    report["requests"] = p.attempts
    return out, report


def read_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    rows = data.get("rows") or []
    bad = VT.check_rows(rows)
    if bad:
        sys.exit(f"{path.name} is malformed ({'; '.join(bad[:3])}): nothing written.")
    return rows


def write(path: Path, rows: list[dict]) -> None:
    data = {"as_of": rows[-1]["date"] if rows else None, "definition": DEFINITION, "rows": rows}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=0, separators=(",", ":"))
        f.write("\n")
    os.replace(tmp, path)


def fill(p: Pull, rows: list[dict], today: dt.date, now: dt.datetime, start: dt.date = VT.START,
         end: dt.date | None = None) -> tuple[list, str]:
    """The rows after this run, and what happened. Sessions are done in date order; a stop keeps the finished ones.
    `end` (a laptop fill of an older stretch into its own file) stops at that session."""
    begin = dt.date.fromisoformat(rows[-1]["date"]) if rows else start
    px = closes(p, begin - dt.timedelta(days=60), today)
    adj = closes(p, begin - dt.timedelta(days=60), today, adjusted=True)
    why = split_problem(px, adj)
    if why:
        raise Stop(f"{why}: no session added")
    final = [d for d in px.index if d < today or (d == today and now.time() >= FINAL_AFTER)]
    todo = [d for d in VT.missing_sessions(final, rows, start) if end is None or d <= end]
    if not todo:
        return rows, "nothing to add"
    recent = set(sorted(final)[-RECENT:])
    groups: dict[dt.date, list[dt.date]] = {}
    for d in todo:
        groups.setdefault(VT.expiry_for(d), []).append(d)
    opts, new, note = Options(p, today), [], ""
    try:
        for e in sorted(groups):
            g = groups[e]
            for d in g:
                r = row_for(d, px, opts, g, adj)
                if r["iv"] is None and d in recent:
                    raise NotFinal(f"{d}: no implied volatility on LSEG yet for the {e} expiry")
                new.append(r)
    except NotFinal as exc:
        note = f"stopped: {exc}; the next run fills it"
    except Stop as exc:
        note = f"stopped: {exc}"
    out = rows + new
    bad = VT.check_rows(out)
    if bad:
        sys.exit(f"the new rows are malformed ({'; '.join(bad[:3])}): nothing written.")
    return out, (f"added {len(new)} session(s) in {p.attempts} requests" + (f"; {note}" if note else ""))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--retry", action="store_true", help="the second nightly run (same work: it fills what is missing)")
    ap.add_argument("--max-attempts", type=int, default=DEFAULT_ATTEMPTS)
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--start", type=dt.date.fromisoformat, default=VT.START, help="the first session (an empty file)")
    ap.add_argument("--end", type=dt.date.fromisoformat, default=None, help="the last session to fill")
    ap.add_argument("--hedged-out", type=Path, default=HEDGED_OUT, help="the payoff tracker's file")
    ap.add_argument("--hedged-only", action="store_true",
                    help="only the payoff tracker, from the tracker file at --out as it stands (no new sessions)")
    ap.add_argument("--refill-holes", action="store_true",
                    help="a one-off: re-ask the options of rows recorded without iv or iv_put20 and fill only those "
                         "fields, in place; the file's other rows, fields, as_of and definition are kept")
    ap.add_argument("--add-put", action="store_true",
                    help="a one-off: add the sold-put fields to the file's rows that have none (no new sessions)")
    a = ap.parse_args(argv)
    now = now_ny()
    why = window_problem(now)
    if why:
        print(why)
        return 2
    rows = read_rows(a.out)
    from lseg_login import open_session
    session = open_session(take_over=False)
    try:
        pull = Pull(a.max_attempts)
        if a.refill_holes:
            out, rep = refill_holes(pull, rows, now.date())
            print(json.dumps(rep, indent=1))
            if not a.dry_run and out != rows:
                data = json.loads(a.out.read_text())
                write_json(a.out, dict(data, rows=out))
                print(f"wrote {a.out}: {len(rep['atm_filled'])} at-the-money and {len(rep['put_filled'])} sold-put "
                      f"values filled")
            return 0
        if a.hedged_only:
            out, what = rows, "tracker rows unchanged"
        elif a.add_put:
            out, what = add_put(pull, rows, now.date())
        else:
            out, what = fill(pull, rows, now.date(), now, start=a.start, end=a.end)
        hedged, hwhat = (hedged_update(pull, out, read_hedged(a.hedged_out), now.date())
                         if out and not a.add_put else (None, ""))
    finally:
        session.close()
    print(what)
    if hwhat:
        print(hwhat)
    if a.dry_run:
        for r in out[len(rows):][-5:]:
            print(json.dumps(r))
        return 0
    if len(out) > len(rows) or out != rows:
        write(a.out, out)
        print(f"wrote {a.out.relative_to(ROOT) if a.out.is_relative_to(ROOT) else a.out}: {len(out)} sessions, "
              f"through {out[-1]['date']}")
    if hedged is not None and not a.dry_run:
        write_json(a.hedged_out, hedged)
        print(f"wrote {a.hedged_out.name}: {len(hedged['weeks'])} weeks, {sum(hedged['left_out']['counts'].values())} "
              f"left out")
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh and out:
        with open(gh, "a") as f:
            f.write(f"as_of={out[-1]['date']}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
