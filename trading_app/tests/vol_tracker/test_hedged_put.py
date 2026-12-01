"""
The payoff tracker (config/tc_hedged_put.yaml; lib/hedged_put.py and nvda_vol_tracker.py's hedged_update), on made-up
data only: the put delta by hand, a three-session hedge by hand with its costs, the weeks the tracker file defines and
the ones left out by reason, and the nightly update against a fake LSEG (append-only, the open week marked, never
counted).
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import math
import sys
from pathlib import Path

import pandas as pd
import pytest

from trading_app.lib import hedged_put as HP
from trading_app.lib.ric import build_option_ric, parse_option_ric

REPO = Path(__file__).resolve().parents[3]
D = dt.date


def _load(name, path):
    saved = list(sys.path)
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path[:] = saved


O = _load("nvda_vol_tracker_script_hp", REPO / "nvda_vol_tracker.py")


def N(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def test_put_delta_by_hand():
    s, k, iv, days = 150.0, 142.5, 0.6, 4
    t = days / 365
    d1 = (math.log(s / k) + iv * iv * t / 2) / (iv * math.sqrt(t))
    assert HP.put_delta(s, k, iv, days) == pytest.approx(N(d1) - 1, abs=1e-12)
    assert -1 < HP.put_delta(s, k, iv, days) < 0
    assert HP.put_delta(100, 200, 0.5, 3) == pytest.approx(-1, abs=1e-6)       # deep in the money
    with pytest.raises(ValueError):
        HP.put_delta(150, 140, 0.0, 4)


def test_a_three_session_week_by_hand():
    # Wednesday entry, Thursday, Friday expiry; a day without IMP_VOLT keeps the previous delta
    e0, e1, ex = D(2026, 6, 3), D(2026, 6, 4), D(2026, 6, 5)
    closes = {e0: 100.0, e1: 96.0, ex: 93.0}
    ivs = {e0: 0.50}                                                            # none on Thursday
    k, bid = 95.0, 1.20
    w = HP.simulate(e0, ex, k, bid, closes, ivs)
    d0 = HP.put_delta(100.0, k, 0.50, 2)
    sh0 = d0 * 100                                                             # negative: short shares
    gains = sh0 * (96 - 100) + sh0 * (93 - 96)                                 # the same delta held on Thursday
    costs = abs(sh0) * 100 * 0.0005 + 0 + abs(sh0) * 93 * 0.0005               # open, no change, close at the expiry
    payoff = (95 - 93) * 100
    assert w["payoff"] == pytest.approx(payoff)
    assert w["unhedged"] == pytest.approx(120 - payoff)
    assert w["hedge_gains"] == pytest.approx(gains, abs=0.01)
    assert w["hedge_costs"] == pytest.approx(costs, abs=0.01)
    assert w["hedged"] == pytest.approx(120 - payoff + gains - costs, abs=0.02)
    assert [x["shares"] for x in w["days"]] == [pytest.approx(sh0, abs=1e-4), pytest.approx(sh0, abs=1e-4), 0.0]
    assert w["days"][1]["iv"] is None and w["days"][2]["delta"] is None


def test_the_delta_changes_with_each_close_and_each_change_is_charged():
    e0, e1, ex = D(2026, 6, 3), D(2026, 6, 4), D(2026, 6, 5)
    closes = {e0: 100.0, e1: 104.0, ex: 105.0}
    ivs = {e0: 0.5, e1: 0.4}
    w = HP.simulate(e0, ex, 95.0, 0.8, closes, ivs)
    s0, s1 = HP.put_delta(100, 95, 0.5, 2) * 100, HP.put_delta(104, 95, 0.4, 1) * 100
    assert w["hedge_costs"] == pytest.approx((abs(s0) * 100 + abs(s1 - s0) * 104 + abs(s1) * 105) * 0.0005, abs=0.01)
    assert w["hedge_gains"] == pytest.approx(s0 * 4 + s1 * 1, abs=0.01)
    assert w["payoff"] == 0 and w["unhedged"] == pytest.approx(80)


def test_simulate_refuses_a_week_without_entry_iv_or_closes():
    with pytest.raises(ValueError):
        HP.simulate(D(2026, 6, 1), D(2026, 6, 5), 95.0, 1.0, {D(2026, 6, 1): 100.0, D(2026, 6, 5): 99.0}, {})
    with pytest.raises(ValueError):
        HP.simulate(D(2026, 6, 1), D(2026, 6, 5), 95.0, 1.0, {D(2026, 6, 1): 100.0}, {D(2026, 6, 1): 0.5})


def row(d, expiry, put=140.0, iv=0.5):
    return {"date": d.isoformat(), "close": 150.0, "rv21": 0.4, "expiry": expiry.isoformat(), "strike": 150.0,
            "iv": iv, "put_strike": put, "iv_put20": None if put is None else 0.55}


def test_week_plan_and_left_out_reasons():
    rows = [row(D(2026, 6, 1), D(2026, 6, 5)), row(D(2026, 6, 2), D(2026, 6, 12)),
            row(D(2026, 6, 15), D(2026, 6, 26)),                  # Juneteenth Friday: the Monday reads next week's
            row(D(2026, 6, 22), D(2026, 6, 26), put=None),        # no sold put
            # 2026-06-08's week: no Monday row (as a Monday holiday would leave it)
            row(D(2026, 6, 9), D(2026, 6, 19))]
    rows.sort(key=lambda r: r["date"])
    cands, out = HP.week_plan(rows, start=D(2026, 6, 1))
    assert cands == [{"entry": "2026-06-01", "expiry": "2026-06-05", "strike": 140.0}]
    assert out == [{"week": "2026-06-08", "reason": HP.NO_MONDAY}, {"week": "2026-06-15", "reason": HP.NEXT_WEEK},
                   {"week": "2026-06-22", "reason": HP.NO_PUT}]
    assert HP.counts(out) == {HP.NO_MONDAY: 1, HP.NEXT_WEEK: 1, HP.NO_PUT: 1}


def test_summary():
    s = HP.summary([{"hedged": 10.0, "unhedged": 20.0}, {"hedged": -4.0, "unhedged": 30.0}, {"hedged": 6.0,
                                                                                            "unhedged": -50.0}])
    assert s["weeks"] == 3 and s["hedged"]["total"] == 12 and s["hedged"]["above_0"] == 2
    m = 4.0
    sd = math.sqrt(((10 - m) ** 2 + (-4 - m) ** 2 + (6 - m) ** 2) / 2)
    assert s["hedged"]["t"] == pytest.approx(m / (sd / math.sqrt(3)), abs=1e-3)


# ------------------------------------------------------------------ the nightly update against a fake LSEG
class FakePuts:
    """Puts with a bid of 1.50 / ask 1.60 and IMP_VOLT 55 on every session; `no_bid` weeks have a bid of 0, `missing`
    expiries are not served at all; expired ones answer only under their ^ RIC."""

    def __init__(self, sessions, today, no_bid=(), missing=()):
        self.sessions, self.today, self.no_bid, self.missing, self.asked = sessions, today, set(no_bid), set(missing), []

    def __call__(self, universe, fields, interval, start, end, adjustments=None):
        self.asked.append(universe)
        x = parse_option_ric(universe)
        exp, expired = x["expiry"], "^" in universe
        if exp in self.missing or (exp < self.today) != expired:
            raise Exception("No data to return, please check errors: ERROR: No successful response.")
        # LSEG's history can leave out the start date itself (seen 2026-12-01): so does this fake
        idx = [d for d in self.sessions if D.fromisoformat(start) < d <= D.fromisoformat(end)]
        bid = [0.0 if exp in self.no_bid else 1.5 for _ in idx]
        return pd.DataFrame({"BID": bid, "ASK": [1.6] * len(idx), "IMP_VOLT": [55.0] * len(idx)},
                            index=pd.DatetimeIndex(idx))


def tracker(sessions):
    out = []
    for d in sessions:
        e = d + dt.timedelta(days=(4 - d.weekday()) % 7 or 7) if d.weekday() else d + dt.timedelta(days=4)
        out.append({"date": d.isoformat(), "close": 150.0 - (d.toordinal() % 5), "rv21": 0.4, "expiry": e.isoformat(),
                    "strike": 150.0, "iv": 0.5, "put_strike": 145.0, "iv_put20": 0.55})
    return out


def weekdays(a, b):
    return [a + dt.timedelta(days=i) for i in range((b - a).days + 1) if (a + dt.timedelta(days=i)).weekday() < 5]


def update(sessions, data, today, **kw):
    fake = FakePuts(sessions, today, **kw)
    p = O.Pull(400, get_history=fake, sleep=lambda s: None)
    return O.hedged_update(p, tracker(sessions), data, today), fake


def test_nightly_update_is_append_only_and_marks_the_open_week(monkeypatch):
    monkeypatch.setattr(HP, "START", D(2026, 11, 2))
    s1 = weekdays(D(2026, 11, 2), D(2026, 11, 18))                 # through a Wednesday: the 11-16 week is open
    (d1, what), fake = update(s1, O.empty_hedged(), D(2026, 11, 19), no_bid={D(2026, 11, 6)})
    assert [w["entry"] for w in d1["weeks"]] == ["2026-11-09"]
    assert d1["left_out"]["weeks"] == [{"week": "2026-11-02", "reason": HP.NO_BID}]
    assert d1["open"]["entry"] == "2026-11-16" and d1["open"]["as_of"] == "2026-11-18"
    assert d1["open"]["mark_unhedged"] == pytest.approx(100 * (1.5 - 1.55))
    w = d1["weeks"][0]
    assert w["bid"] == 1.5 and w["days"][0]["date"] == "2026-11-09" and w["days"][-1]["date"] == "2026-11-13"
    # the next night after the 11-20 expiry: the open week is added; the recorded and left-out weeks are not redone
    s2 = weekdays(D(2026, 11, 2), D(2026, 11, 20))
    d1["weeks"][0]["hedged"] = 12345.0                             # a recorded week is never recomputed
    (d2, _), fake2 = update(s2, d1, D(2026, 11, 21))
    assert [w["entry"] for w in d2["weeks"]] == ["2026-11-09", "2026-11-16"]
    assert d2["weeks"][0]["hedged"] == 12345.0 and d2["left_out"] == d1["left_out"] and d2["open"] is None
    assert [a for a in fake2.asked] == [build_option_ric("NVDA", D(2026, 11, 20), 145.0, "P", expired=True)]


def test_an_unserved_put_is_left_out_once_its_week_has_settled(monkeypatch):
    monkeypatch.setattr(HP, "START", D(2026, 11, 2))
    s = weekdays(D(2026, 11, 2), D(2026, 11, 13))
    (d, _), _ = update(s, O.empty_hedged(), D(2026, 11, 14), missing={D(2026, 11, 13)})
    assert [w["entry"] for w in d["weeks"]] == ["2026-11-02"]
    assert d["left_out"]["counts"] == {HP.NOT_SERVED: 1}


def test_the_hedged_file_round_trips(tmp_path, monkeypatch):
    monkeypatch.setattr(HP, "START", D(2026, 11, 2))
    s = weekdays(D(2026, 11, 2), D(2026, 11, 13))
    (d, _), _ = update(s, O.empty_hedged(), D(2026, 11, 14))
    path = tmp_path / "docs" / "data" / "nvda_hedged_put.json"
    O.write_json(path, d)
    back = O.read_hedged(path)
    assert back == d and set(back) == {"as_of", "definition", "weeks", "left_out", "open"}
    assert set(back["weeks"][0]) >= {"entry", "expiry", "strike", "bid", "close_entry", "close_expiry", "payoff",
                                     "hedged", "unhedged", "hedge_costs", "days"}
    path.write_text('{"weeks": 3}')
    with pytest.raises(SystemExit):
        O.read_hedged(path)


def test_requests_start_early_enough_to_hold_the_entry_close(monkeypatch):
    monkeypatch.setattr(HP, "START", D(2026, 11, 2))
    s = weekdays(D(2026, 11, 2), D(2026, 11, 13))
    (d, _), _ = update(s, O.empty_hedged(), D(2026, 11, 14))
    assert [w["entry"] for w in d["weeks"]] == ["2026-11-02", "2026-11-09"] and d["left_out"]["weeks"] == []
    monkeypatch.setattr(O, "LEAD", dt.timedelta(0))                # without the lead the Monday's bid is lost
    (d0, _), _ = update(s, O.empty_hedged(), D(2026, 11, 14))
    assert d0["weeks"] == [] and d0["left_out"]["counts"] == {HP.NO_BID: 2}
