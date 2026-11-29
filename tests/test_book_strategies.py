"""Batch 7: rules from popular trading books (H55-H62). Look-ahead and "trades on some data"
checks for the single-market ones run with every registered strategy in
test_strategies_research_api.py; these are hand-built rule checks."""

import numpy as np
import pandas as pd

from apex.strategies import indicators as ind
from apex.strategies.multi import DualMomentum, IvyTiming, all_multi_strategies
from apex.strategies.registry import all_strategies

S = all_strategies()


def _bars(close, start="2020-01-01", spread=0.005):
    close = np.asarray(close, float)
    ts = pd.bdate_range(start, periods=len(close), tz="UTC")
    return pd.DataFrame({"ts": ts, "open": close, "high": close * (1 + spread),
                         "low": close * (1 - spread), "close": close, "volume": 1.0})


def _run(key, bars, **over):
    s = S[key]()
    return s.target_position(bars, s.params(over))


def test_double_sevens_buys_a_7_day_low_in_an_uptrend_and_sells_the_7_day_high():
    up = list(np.linspace(100, 150, 220))
    dip = [149, 148, 147, 146, 145, 144, 143]  # 148 is the first 7-day closing low
    rise = [144.5, 146.5, 148.5, 151]  # 148.5 is the first 7-day high close
    pos = _run("MR-D7-001", _bars(up + dip + rise))
    i_in, i_low = len(up) + 1, len(up) + len(dip) - 1
    assert pos.iloc[i_in - 1] == 0.0 and (pos.iloc[i_in:i_low + 3] == 1.0).all()
    assert pos.iloc[i_low + 3] == 0.0  # out at 148.5
    # the same dip in a falling market (below its 200-day average) is not bought
    assert (_run("MR-D7-001", _bars(list(np.linspace(150, 100, 220)) + [d - 50 for d in dip])) == 0).all()


def test_trend_template_needs_a_mature_uptrend_and_exits_below_the_50_day_average():
    flat = [100.0] * 260
    climb = list(np.linspace(100, 180, 120))
    pos = _run("TF-TMPL-001", _bars(flat + climb))
    assert (pos.iloc[:260] == 0).all() and pos.iloc[-1] == 1.0
    crash = _bars(flat + climb + [150.0] * 5)  # below SMA50 (and an 8% loss)
    assert _run("TF-TMPL-001", crash).iloc[-1] == 0.0
    # a stock that only recovered to its old level is not 30% off its yearly low
    pos2 = _run("TF-TMPL-001", _bars(list(np.linspace(100, 80, 260)) + list(np.linspace(80, 98, 60))))
    assert (pos2 == 0).all()


def test_holy_grail_buys_the_pullback_to_the_20_ema_in_a_strong_trend():
    trend = list(100 * 1.01 ** np.arange(80))  # steady 1% a day: ADX well above 30
    b = _bars(trend)
    e = ind.ema(b["close"], 20)
    last = b["close"].iloc[-1]
    pull = [last * 0.99, last * 0.975]
    b = _bars(trend + pull + [last * 0.98])
    b.loc[len(trend) + 1, "low"] = e.iloc[-1] * 0.99  # the pullback bar touches the EMA
    b.loc[len(trend) + 2, "close"] = b.loc[len(trend) + 1, "high"] * 1.01  # then turns up
    b.loc[len(trend) + 2, "high"] = b.loc[len(trend) + 2, "close"] * 1.002
    a, pdi, mdi = ind.adx(b, 14)
    assert a.iloc[-1] > 30 and pdi.iloc[-1] > mdi.iloc[-1]
    pos = _run("TF-HOLY-001", b)
    assert pos.iloc[-1] == 1.0 and (pos.iloc[:len(trend)] == 0).all()


def test_best_six_months_holds_november_to_april_only():
    b = _bars([100.0] * 600, start="2020-01-01")
    pos = _run("SEAS-6M-001", b)
    m = b["ts"].dt.month
    assert (pos[m.isin([11, 12, 1, 2, 3, 4])] == 1).all()
    assert (pos[m.isin([5, 6, 7, 8, 9, 10])] == 0).all()


def test_turn_of_month_is_on_around_each_month_end_only():
    b = _bars([100.0] * 70, start="2024-01-02")  # weekdays, no holidays
    pos = _run("SEAS-TOM-001", b)
    by_day = dict(zip(b["ts"].dt.strftime("%Y-%m-%d"), pos, strict=True))
    # January 2024 ends on Wednesday 31st. The signal is on from Tuesday 30th (so the
    # position is held from the 31st's open) to Friday 2 Feb, so it is held through Monday
    # 5 Feb, the third trading day of February, and sold at the next open.
    assert by_day["2024-01-29"] == 0 and by_day["2024-01-30"] == 1
    assert by_day["2024-01-31"] == 1 and by_day["2024-02-01"] == 1 and by_day["2024-02-02"] == 1
    assert by_day["2024-02-05"] == 0 and by_day["2024-02-15"] == 0
    assert 0.1 < pos.mean() < 0.35


def test_parabolic_sar_follows_the_trend_and_reverses():
    up, down = list(np.linspace(100, 150, 60)), list(np.linspace(150, 100, 60))
    pos = _run("TF-PSAR-001", _bars(up + down))
    assert pos.iloc[50] == 1.0 and pos.iloc[-1] == -1.0
    assert (_run("TF-PSAR-001", _bars(up + down), allow_short=False).iloc[-10:] == 0).all()


def _legs(rets, n=700):
    return {s: _bars(100 * np.cumprod(np.full(n, 1 + r))) for s, r in rets.items()}


def test_dual_momentum_holds_the_stronger_share_market_or_bonds():
    assert all_multi_strategies()["MOM-DUAL-001"] is DualMomentum
    s = DualMomentum()
    w = s.target_weights(_legs({"SPY": 0.0005, "EFA": 0.0010, "AGG": 0.0001}), s.params())
    assert (w.iloc[-1] == [0, 1, 0]).all()  # overseas shares did better
    w = s.target_weights(_legs({"SPY": -0.0005, "EFA": 0.0010, "AGG": 0.0001}), s.params())
    assert (w.iloc[-1] == [0, 0, 1]).all()  # US shares below cash: bonds
    assert (w.iloc[:252] == 0).all().all()  # needs a year of history first
    # weights change only on the first bar of a month
    changes = w.diff().abs().sum(axis=1) > 0
    ts = _bars([1.0] * 700)["ts"]
    first = ts.dt.month != ts.dt.month.shift(1)
    assert (~changes | first).all()


def test_ivy_timing_holds_each_class_above_its_average_at_a_fixed_share():
    s = IvyTiming()
    legs = _legs({"SPY": 0.0005, "EFA": -0.0005, "IEF": 0.0002, "VNQ": 0.0003, "DBC": -0.0002})
    w = s.target_weights(legs, s.params())
    assert np.allclose(w.iloc[-1].to_numpy(), [0.2, 0.0, 0.2, 0.2, 0.0])
    part = s.target_weights({k: v.iloc[:400].copy() for k, v in legs.items()}, s.params())
    pd.testing.assert_frame_equal(w.iloc[:400], part)


def test_multi_book_ideas_are_causal():
    rng = np.random.default_rng(3)
    legs = {s: _bars(100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, 800))))
            for s in ("SPY", "EFA", "AGG")}
    s = DualMomentum()
    full = s.target_weights(legs, s.params())
    part = s.target_weights({k: v.iloc[:500].copy() for k, v in legs.items()}, s.params())
    pd.testing.assert_frame_equal(full.iloc[:500], part)
