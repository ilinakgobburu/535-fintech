"""
The NVDA implied-vs-realized tracker (lib/vol_tracker.py and nvda_vol_tracker.py), on made-up data only: realized
volatility by hand, the expiry each session reads (Monday, Tuesday, Friday, the Friday-holiday weeks), the strike
candidates, and the script's fill against a fake LSEG: unlisted strikes skipped, an expired option answering only under
its live RIC, a recent session not final yet, append-only resume, the attempt cap, the laptop's hours, the file's shape.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from trading_app.lib import vol_tracker as VT
from trading_app.lib.ric import build_option_ric, parse_option_ric

REPO = Path(__file__).resolve().parents[3]


def _load(name, path):
    saved = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = saved


O = _load("nvda_vol_tracker_script", REPO / "nvda_vol_tracker.py")
D = dt.date


# ------------------------------------------------------------------ the rules
def test_rv21_by_hand():
    r = [0.01, -0.02] * 10 + [0.03]                      # 21 returns
    closes = [100.0]
    for x in r:
        closes.append(closes[-1] * math.exp(x))
    m = sum(r) / 21
    want = math.sqrt(sum((x - m) ** 2 for x in r) / 20) * math.sqrt(252)
    assert VT.rv21([50.0] * 5 + closes) == pytest.approx(want, rel=1e-12)    # only the last 22 closes count
    assert VT.rv21(closes[:-1]) is None                                      # 20 returns: too few
    assert VT.rv21([100.0] * 22) == 0.0


@pytest.mark.parametrize("d, want", [
    (D(2026, 11, 30), D(2026, 12, 4)),     # Monday: that Friday, 4 days out
    (D(2026, 12, 1), D(2026, 12, 11)),     # Tuesday: next Friday
    (D(2026, 12, 4), D(2026, 12, 11)),     # Friday: next Friday, not its own expiry
    (D(2026, 6, 12), D(2026, 6, 18)),      # Friday before Juneteenth: the Thursday expiry, 6 days out
    (D(2026, 6, 15), D(2026, 6, 26)),      # Monday of that week: the Thursday is 3 days out, so the next week's
    (D(2026, 12, 21), D(2026, 12, 31)),    # Christmas Friday then New Year's Friday: both Thursdays
    (D(2025, 4, 11), D(2025, 4, 17)),      # Good Friday week
])
def test_expiry_for(d, want):
    assert VT.expiry_for(d) == want
    assert (VT.expiry_for(d) - d).days >= VT.MIN_DAYS


def test_strike_candidates_nearest_first():
    assert VT.strike_candidates(152.55) == [152.5, 155.0, 150.0, 157.5]     # 2026-11-30: 152.50 and 155 listed
    assert VT.strike_candidates(182.5)[0] == 182.5
    assert VT.strike_candidates(181.3) == [182.5, 180.0, 185.0, 177.5]
    assert all(k % 2.5 == 0 for k in VT.strike_candidates(201.0))


def test_implied_sides():
    assert VT.implied(0.4, 0.5) == (pytest.approx(0.45), None)
    assert VT.implied(None, 0.5) == (0.5, "put")
    assert VT.implied(0.4, float("nan")) == (0.4, "call")
    assert VT.implied(None, None) == (None, None)


def test_rolling_mean_and_missing_sessions():
    assert VT.rolling_mean([1, 2, 3, 4], 2) == [None, 1.5, 2.5, 3.5]
    rows = [{"date": "2026-11-25"}]
    days = [D(2026, 11, 24), D(2026, 11, 25), D(2026, 11, 27), D(2026, 11, 30)]
    assert VT.missing_sessions(days, rows) == [D(2026, 11, 27), D(2026, 11, 30)]
    assert VT.missing_sessions(days, [], start=D(2026, 11, 25)) == days[1:]


def test_check_rows():
    ok = {"date": "2026-11-30", "close": 180.0, "rv21": 0.4, "expiry": "2026-12-04", "strike": 180.0,
          "iv_call": 0.5, "iv_put": 0.52, "iv": 0.51}
    assert VT.check_rows([ok]) == []
    assert VT.check_rows([ok, dict(ok)])                                  # not after
    assert VT.check_rows([dict(ok, iv=45.0)])                             # a percent, not a decimal
    assert VT.check_rows([dict(ok, expiry="2026-12-02")])                 # too close


# ------------------------------------------------------------------ the script against a fake LSEG
def sessions(a: dt.date, b: dt.date) -> list[dt.date]:
    out, d = [], a
    while d <= b:
        if d.weekday() < 5 and d not in (D(2026, 11, 26), D(2026, 6, 19), D(2026, 7, 3)):
            out.append(d)
        d += dt.timedelta(days=1)
    return out


class FakeLSEG:
    """NVDA closes near 180, options on a $2.50 grid only (the $1 strikes are not listed), implied volatility 0.5 for
    calls and 0.52 for puts on every session, except the holes set in `missing`. Expired options listed in `lag` answer
    only under their live RIC."""

    def __init__(self, days, missing=(), lag=(), today=D(2026, 12, 1)):
        rng = np.random.default_rng(7)
        px = 180 * np.exp(np.cumsum(rng.normal(0, 0.02, len(days))))
        self.px = pd.Series(px, index=pd.DatetimeIndex(days))
        self.missing, self.lag, self.today, self.asked = set(missing), set(lag), today, []

    def __call__(self, universe, fields, interval, start, end, adjustments=None):
        self.asked.append(universe)
        s, e = pd.Timestamp(start), pd.Timestamp(end)
        if universe == "NVDA.O":
            x = self.px[(self.px.index >= s) & (self.px.index <= e)]
            return pd.DataFrame({"TRDPRC_1": x})
        exp, k, cp, expired = self.parse(universe)
        if exp is None or abs(k / 5 - round(k / 5)) > 1e-9:          # only $5 strikes listed here
            raise Exception("No data to return, please check errors: ERROR: No successful response.")
        if expired and (exp, k, cp) in self.lag:
            raise Exception("The universe is not found")
        if exp < self.today and not expired and (exp, k, cp) not in self.lag:
            raise Exception("The universe is not found")         # long expired: only the ^ form answers
        idx = [d for d in self.px.index if s <= d <= e and d.date() <= exp and d.date() not in self.missing]
        v = 50.0 if cp == "C" else 52.0
        return pd.DataFrame({"IMP_VOLT": [v] * len(idx)}, index=pd.DatetimeIndex(idx))

    def parse(self, ric):
        x = parse_option_ric(ric)
        if not x:
            return None, None, None, None
        exp, k, cp = x["expiry"], float(x["strike"]), x["cp"]
        assert build_option_ric("NVDA", exp, k, cp, expired="^" in ric) == ric
        return exp, k, cp, "^" in ric


def run(fake, rows=(), cap=5000, today=D(2026, 12, 1), at=dt.time(12, 30), start=D(2026, 10, 1)):
    p = O.Pull(cap, get_history=fake, sleep=lambda s: None)
    return O.fill(p, list(rows), today, dt.datetime.combine(today, at), start=start)


@pytest.fixture(scope="module")
def days():
    return sessions(D(2026, 8, 1), D(2026, 12, 1))


def test_fill_end_to_end(days):
    fake = FakeLSEG(days)
    rows, what = run(fake)
    got = [r["date"] for r in rows]
    assert got == [d.isoformat() for d in days if D(2026, 10, 1) <= d < D(2026, 12, 1)]   # 12-01's close not final
    assert VT.check_rows(rows) == []
    r = rows[-1]
    assert r["iv"] == pytest.approx(0.51) and r["iv_call"] == 0.5 and r["iv_put"] == 0.52
    assert r["strike"] % 5 == 0 and abs(r["strike"] - r["close"]) <= 2.5 + 1e-9
    assert r["expiry"] == VT.expiry_for(D.fromisoformat(r["date"])).isoformat()
    want = VT.rv21(list(fake.px[fake.px.index <= pd.Timestamp(r["date"])].to_numpy()))
    assert r["rv21"] == pytest.approx(want, abs=1e-6)
    assert "added" in what and "stopped" not in what
    # each option RIC is asked at most twice (its ^ form, then its live form), never once per session
    opt = [a for a in fake.asked if a != "NVDA.O"]
    assert max(opt.count(a) for a in set(opt)) == 1


def test_todays_close_counts_after_six(days):
    rows, _ = run(FakeLSEG(days), at=dt.time(18, 5))
    assert rows[-1]["date"] == "2026-12-01"


def test_an_expired_option_that_answers_only_under_its_live_ric(days):
    d = D(2026, 11, 20)
    e = VT.expiry_for(d)
    fake = FakeLSEG(days)
    close = float(fake.px[pd.Timestamp(d)])
    k = next(k for k in VT.strike_candidates(close) if k % 5 == 0)
    fake.lag = {(e, k, "C"), (e, k, "P")}
    rows, _ = run(fake)
    r = next(r for r in rows if r["date"] == d.isoformat())
    assert r["iv"] == pytest.approx(0.51) and r["strike"] == k


def test_a_recent_session_without_implied_is_not_final_and_an_old_hole_is_recorded(days):
    fake = FakeLSEG(days, missing={D(2026, 11, 30), D(2026, 10, 15)})
    rows, what = run(fake)
    assert rows[-1]["date"] == "2026-11-27" and "no implied volatility" in what and "next run" in what
    hole = next(r for r in rows if r["date"] == "2026-10-15")
    assert hole["iv"] is None and hole["rv21"] is not None
    # the next run, once LSEG has it, adds 11-30 and nothing else changes
    fake.missing = {D(2026, 10, 15)}
    again, _ = run(fake, rows=rows)
    assert again[:len(rows)] == rows and again[-1]["date"] == "2026-11-30"


def test_resume_is_append_only(days):
    fake = FakeLSEG(days, today=D(2026, 11, 10))
    first, _ = run(fake, today=D(2026, 11, 10))
    fake.today = D(2026, 12, 1)
    assert first[-1]["date"] == "2026-11-09"
    edited = [dict(r) for r in first]
    edited[0]["iv"] = 0.99                                       # a recorded row is never redone
    second, _ = run(fake, rows=edited)
    assert second[:len(first)] == edited and second[-1]["date"] == "2026-11-30"
    assert [r["date"] for r in second] == sorted({r["date"] for r in second})


def test_the_cap_stops_cleanly_and_keeps_finished_rows(days):
    rows, what = run(FakeLSEG(days), cap=25)
    assert "cap of 25" in what and 0 < len(rows) < 30 and VT.check_rows(rows) == []
    more, _ = run(FakeLSEG(days), rows=rows)
    assert more[:len(rows)] == rows and more[-1]["date"] == "2026-11-30"


def test_ten_failures_in_a_row_stop(days):
    calls = []

    def broken(**kw):
        calls.append(kw["universe"])
        if kw["universe"] == "NVDA.O":
            return FakeLSEG(days)(**kw)
        raise Exception("Error 500: server busy")
    rows, what = run(broken)
    assert rows == [] and "10 failed requests in a row" in what


@pytest.mark.parametrize("t, ok", [(dt.time(11, 59), False), (dt.time(12, 0), True), (dt.time(21, 29), True),
                                   (dt.time(21, 30), False), (dt.time(2, 0), False)])
def test_laptop_hours(t, ok):
    now = dt.datetime.combine(D(2026, 12, 1), t)
    assert (O.window_problem(now, env={}) is None) == ok
    assert O.window_problem(now, env={"GITHUB_ACTIONS": "true"}) is None


def test_main_refuses_outside_the_hours_before_any_login(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(O, "now_ny", lambda: dt.datetime(2026, 12, 1, 9, 0))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setitem(sys.modules, "lseg_login", None)        # an import would fail: it must not get there
    assert O.main(["--out", str(tmp_path / "t.json")]) == 2
    assert "outside 12:00-21:30" in capsys.readouterr().out
    assert not (tmp_path / "t.json").exists()


def test_the_file_shape(tmp_path, days):
    rows, _ = run(FakeLSEG(days))
    out = tmp_path / "docs" / "data" / "nvda_vol_tracker.json"
    O.write(out, rows)
    data = json.loads(out.read_text())
    assert set(data) == {"as_of", "definition", "rows"} and data["as_of"] == rows[-1]["date"]
    assert set(data["definition"]) >= {"implied", "realized", "units"}
    assert set(data["rows"][0]) >= {"date", "close", "rv21", "expiry", "strike", "iv_call", "iv_put", "iv"}
    assert O.read_rows(out) == rows
    out.write_text(json.dumps({"rows": [dict(rows[0], iv=51.0)]}))
    with pytest.raises(SystemExit):
        O.read_rows(out)
