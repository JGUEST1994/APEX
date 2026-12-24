"""The second calculator agrees with APEX to the penny, and catches planted mistakes."""

import numpy as np
import pandas as pd
import pytest

from apex import referee
from apex.domain.instruments import by_symbol
from apex.league.run import Entrant, _backtest, second_opinion, wanted

BASKET = ["SPY", "QQQ", "XLF"]


def bars(seed, n=900):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.012, n)))
    open_ = np.concatenate([[close[0]], close[:-1]]) * np.exp(rng.normal(0, 0.003, n))
    high = np.maximum(open_, close) * np.exp(np.abs(rng.normal(0, 0.006, n)))
    low = np.minimum(open_, close) * np.exp(-np.abs(rng.normal(0, 0.006, n)))
    return pd.DataFrame({"ts": pd.bdate_range("2019-01-01", periods=n, tz="UTC"),
                         "open": open_, "high": high, "low": low, "close": close, "volume": 1.0})


def entrant(key, version, params, markets):
    return Entrant("x", "x", "x", "2026-01-01", key, version, params, markets)


CASES = [
    entrant("MR-IBS-BASKET-001", "1.0.0", {"threshold": 0.2, "max_bars": 5, "gross": 1.0}, BASKET),
    entrant("MR-IBS-BASKET-001", "1.0.0", {"threshold": 0.1, "max_bars": 3, "gross": 0.38}, BASKET),
    entrant("TF-IVY-001", "1.0.0", {"sma": 210, "gross": 1.0}, BASKET),
    entrant("MR-IBS-001", "0.1.0", {"threshold": 0.2, "max_bars": 5}, ["SPY"]),
]


@pytest.mark.parametrize("e", CASES, ids=lambda e: f"{e.strategy}-{len(e.markets)}")
def test_agrees_with_apex(e):
    frames = {m: bars(i) for i, m in enumerate(e.markets)}
    v = second_opinion(e, frames, wanted(e, frames))
    assert v.agrees, v.problems
    assert v.checked > 10


def test_catches_a_wrong_signal_and_a_wrong_price():
    e = CASES[0]
    frames = {m: bars(i) for i, m in enumerate(e.markets)}
    want = wanted(e, frames)
    late = want.shift(1).fillna(0.0)  # APEX acting a day late
    assert not second_opinion(e, frames, late).agrees
    res = _backtest(e, frames, want)
    markets = {s: [{"date": str(r.ts.date()), "open": r.open, "high": r.high, "low": r.low,
                    "close": r.close} for r in f.itertuples()] for s, f in frames.items()}
    fills = [(str(f.ts.date()), f.symbol, f.units, f.price) for f in res.fills.itertuples()]
    second = referee.replay(e.strategy, markets, e.params)
    assert referee.compare(second, res.equity.tolist(), fills).agrees
    d, m, u, p = fills[5]
    fills[5] = (d, m, u, p * 0.997)  # e.g. a price already lowered for a dividend
    bad = referee.compare(second, res.equity.tolist(), fills)
    assert not bad.agrees and d in bad.problems[0]


def test_its_own_fee_matches_the_instrument_settings():
    from apex.backtest.engine import fill_cost

    for units, price in ((100, 400.0), (-37, 12.5), (1000, 0.4)):
        assert referee.fee(units, price) == pytest.approx(
            fill_cost(by_symbol()["SPY"], units, price))


def ledger():
    fills = [{"date": "2026-12-01", "market": "XLU", "units": 10, "price": 80.0, "fee": 0.2},
             {"date": "2026-12-18", "market": "XLU", "units": -10, "price": 79.0, "fee": 0.2}]
    real = {("2026-12-01", "XLU"): 80.0, ("2026-12-18", "XLU"): 79.0}
    dividends = {("2026-12-18", "XLU"): 0.6}
    paid = {("2026-12-18", "XLU"): 6.0}
    return fills, real, dividends, paid, 1000 - 800.2 + 789.8 + 6.0


def test_ledger_passes_a_correct_account():
    fills, real, div, paid, cash = ledger()
    v = referee.check_ledger(1000, fills, real, div, cash, {}, paid)
    assert v.agrees, v.problems


def test_ledger_would_have_caught_the_december_dividend_bug():
    fills, real, div, _, cash = ledger()
    fills[1]["price"] = 78.4  # sold at a price already lowered for the dividend
    v = referee.check_ledger(1000, fills, real, div, cash - 6.0 - 6.0, {}, {})
    assert len(v.problems) == 2, v.problems
    assert "really opened at 79.0" in v.problems[0] and "dividend due 6.00" in v.problems[1]


def test_ledger_catches_wrong_cash_and_units():
    fills, real, div, paid, cash = ledger()
    v = referee.check_ledger(1000, fills, real, div, cash + 5, {"XLU": 3}, paid)
    assert len(v.problems) == 2
