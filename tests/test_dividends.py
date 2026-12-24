"""Real fill prices and dividends: Tiingo's actually-traded prices, the history refresh after
a dividend, and the paper trader filling at real prices, paying dividends and applying
splits (with reconciliation, restart, reports and the back-dated fill flag)."""

from datetime import UTC, datetime, timedelta

import httpx
import pandas as pd
import pytest
from sqlalchemy import select, update

from apex.db.models import PaperAccount, PaperCashEvent, PaperFill, PaperOrder, PriceBar
from apex.domain.instruments import by_symbol
from apex.domain.market import Timeframe
from apex.execution import store
from apex.execution.consistency import compare
from apex.execution.paper import Portfolio
from apex.execution.trader import money_price
from apex.marketdata.base import MarketDataProvider
from apex.marketdata.calendars import get_calendar
from apex.marketdata.ingest import update_bars
from apex.marketdata.providers.synthetic import SyntheticProvider
from apex.marketdata.providers.tiingo import TiingoProvider
from apex.marketdata.repository import (
    get_instrument,
    load_bars,
    store_bars,
    upsert_instrument,
)
from apex.marketdata.resample import resample_bars
from apex.paper_history import equity_history
from apex.paper_record import late_fills, market_open
from apex.paper_trades import trades
from tests.conftest import utc

SPY = by_symbol()["SPY"]
NOW = datetime(2026, 1, 1, tzinfo=UTC)


# --------------------------------------------------------------------------- provider/storage
def test_tiingo_keeps_traded_prices_dividends_and_splits():
    rows = [{"date": "2025-03-10T00:00:00.000Z", "open": 50, "high": 60, "low": 40,
             "close": 55, "volume": 1, "adjOpen": 49, "adjHigh": 59, "adjLow": 39,
             "adjClose": 54, "adjVolume": 10, "divCash": 0.0, "splitFactor": 1.0},
            {"date": "2025-03-11T00:00:00.000Z", "open": 54, "high": 60, "low": 50,
             "close": 58, "volume": 1, "adjOpen": 54, "adjHigh": 60, "adjLow": 50,
             "adjClose": 58, "adjVolume": 12, "divCash": 0.75, "splitFactor": 2.0}]
    client = httpx.Client(base_url="https://x",
                          transport=httpx.MockTransport(lambda r: httpx.Response(200, json=rows)))
    df = TiingoProvider("k", client=client).fetch_bars(SPY, Timeframe.D1, utc(2025, 3, 10),
                                                       utc(2025, 3, 12))
    assert df["open"].tolist() == [49, 54]  # strategies still see adjusted prices
    assert df["raw_open"].tolist() == [50, 54] and df["raw_close"].tolist() == [55, 58]
    assert df["dividend"].tolist() == [0, 0.75] and df["split"].tolist() == [1, 2]


def _frame(n=5, start=utc(2025, 3, 3)):
    ts = pd.date_range(start, periods=n, freq="D", tz="UTC")
    return pd.DataFrame({"ts": ts, "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5,
                         "volume": 1.0, "raw_open": 10.2, "raw_close": 10.7,
                         "dividend": 0.0, "split": 1.0})


def test_store_round_trip_and_replace(session):
    inst = upsert_instrument(session, SPY)
    df = _frame()
    assert store_bars(session, inst.id, Timeframe.D1, "t", df) == 5
    changed = df.assign(open=9.0, raw_open=10.3)
    assert store_bars(session, inst.id, Timeframe.D1, "t", changed) == 0  # kept by default
    assert load_bars(session, inst.id, Timeframe.D1, "t")["open"].iloc[0] == 10.0
    assert store_bars(session, inst.id, Timeframe.D1, "t", changed, replace=True) == 5
    got = load_bars(session, inst.id, Timeframe.D1, "t")
    assert got["open"].iloc[0] == 9.0 and got["raw_open"].iloc[0] == 10.3
    assert got["dividend"].iloc[0] == 0.0


def test_resample_keeps_first_open_last_close_total_dividend():
    df = _frame(48, utc(2025, 3, 3))
    df["ts"] = pd.date_range(utc(2025, 3, 3), periods=48, freq="h", tz="UTC")
    df = df.assign(raw_open=range(48), raw_close=range(100, 148))
    df.loc[2, "dividend"], df.loc[3, "split"] = 0.5, 2.0
    out = resample_bars(df, Timeframe.H1, Timeframe.D1, get_calendar("crypto_24x7"))
    first = out.iloc[0]
    assert len(out) == 2 and first["raw_open"] == 0 and first["raw_close"] == 123
    assert first["dividend"] == 0.5 and first["split"] == 2.0


class _AdjustingProvider(MarketDataProvider):
    """Prices go ex-dividend on one day; before that day's bar is out, history is unadjusted;
    afterwards every older price is scaled down, as Tiingo does."""

    name = "adj"

    def __init__(self, ex: datetime, factor: float):
        self.ex, self.factor, self.calls = ex, factor, []

    def supports(self, spec, timeframe):
        return True

    def _fetch(self, spec, timeframe, start, end):
        self.calls.append((start, end))
        ts = pd.date_range(utc(2025, 1, 1), end - timedelta(days=1), freq="D", tz="UTC")
        ts = ts[ts >= start]
        seen_ex = end > self.ex
        adj = [self.factor if seen_ex and t < self.ex else 1.0 for t in ts]
        return pd.DataFrame({"ts": ts, "open": [100 * a for a in adj],
                             "high": [101 * a for a in adj], "low": [99 * a for a in adj],
                             "close": [100 * a for a in adj], "volume": 1.0,
                             "raw_open": 100.0, "raw_close": 100.0,
                             "dividend": [1.0 if t == self.ex else 0.0 for t in ts],
                             "split": 1.0})


def test_update_downloads_history_again_after_a_dividend(session):
    ex = utc(2025, 1, 20)
    prov = _AdjustingProvider(ex, 0.99)
    update_bars(session, prov, SPY, Timeframe.D1, backfill_start=utc(2025, 1, 1),
                now=utc(2025, 1, 10))
    update_bars(session, prov, SPY, Timeframe.D1, backfill_start=utc(2025, 1, 1),
                now=utc(2025, 1, 15))
    assert len(prov.calls) == 2  # no dividend yet: incremental only
    res = update_bars(session, prov, SPY, Timeframe.D1, backfill_start=utc(2025, 1, 1),
                      now=utc(2025, 1, 25))
    assert len(prov.calls) == 4 and prov.calls[-1][0] == utc(2025, 1, 1)
    assert res.status != "failed"
    bars = load_bars(session, get_instrument(session, "SPY").id, Timeframe.D1, "adj")
    before = bars[bars["ts"] < ex]
    assert (before["close"] == 99.0).all()  # one price basis, no false drop on the ex-day
    assert (bars["raw_close"] == 100.0).all()
    assert bars.loc[bars["ts"] == ex, "dividend"].item() == 1.0


# --------------------------------------------------------------------------- trader/ledger
def test_portfolio_dividend_and_split():
    pf = Portfolio(cash=0.0, units={"SPY": 10.0}, avg_cost={"SPY": 100.0},
                   trade_pnl={"SPY": -2.0})
    assert pf.dividend("SPY", 1.5, SPY) == 15.0
    assert pf.cash == 15.0 and pf.trade_pnl["SPY"] == 13.0
    assert pf.split("SPY", 2.0) == 10.0
    assert pf.units["SPY"] == 20.0 and pf.avg_cost["SPY"] == 50.0
    assert pf.dividend("QQQ", 1.0, SPY) == 0.0


def test_money_price_falls_back_to_stored_price():
    assert money_price({"open": 9.0, "raw_open": 10.0}, "open") == 10.0
    assert money_price({"open": 9.0, "raw_open": float("nan")}, "open") == 9.0
    assert money_price({"close": 9.0}, "close") == 9.0


@pytest.fixture
def with_dividends(session):
    """Synthetic SPY history whose 'traded' prices sit 1% above the adjusted ones, with a
    dividend every 20 bars."""
    inst = upsert_instrument(session, SPY)
    df = SyntheticProvider(annual_vol=0.4).fetch_bars(SPY, Timeframe.D1, utc(2021, 1, 1),
                                                      utc(2023, 1, 1))
    df["raw_open"], df["raw_close"] = df["open"] * 1.01, df["close"] * 1.01
    df["dividend"] = [0.4 if i % 20 == 10 else 0.0 for i in range(len(df))]
    df["split"] = 1.0
    store_bars(session, inst.id, Timeframe.D1, "synthetic", df)
    session.commit()
    return session


def _create(s, name):
    store.create_account(s, name, strategy_key="TF-SMA-001", symbol="SPY", timeframe="1d",
                         source="synthetic", params={"fast": 10, "slow": 40})
    s.commit()


def _acc(s, name):
    return s.scalar(select(PaperAccount).where(PaperAccount.name == name))


def test_fills_at_traded_open_and_dividends_are_paid(with_dividends):
    s = with_dividends
    _create(s, "a")
    out = store.run_account(s, "a", now=NOW)
    acc = _acc(s, "a")
    bars = load_bars(s, get_instrument(s, "SPY").id, Timeframe.D1, "synthetic")
    raw = dict(zip(bars["ts"], bars["raw_open"], strict=True))
    fills = s.scalars(select(PaperFill).where(PaperFill.account_id == acc.id)).all()
    assert fills and all(f.price == pytest.approx(raw[pd.Timestamp(f.ts)]) for f in fills)
    paid = s.scalars(select(PaperCashEvent).where(PaperCashEvent.account_id == acc.id)).all()
    assert paid and all(e.kind == "dividend" and e.units for e in paid)
    assert all(e.cash == pytest.approx(e.units * 0.4) for e in paid)
    assert store.reconcile(s, acc) == []  # dividends are part of the ledger
    # the report's value history ends at the account's value (traded prices + dividends)
    assert equity_history(s, "a").iloc[-1] == pytest.approx(out["equity"])
    rep = trades(s, "a", limit=1000)
    total = sum(t["dividends"] for t in rep["closed"]) + sum(t["dividends"]
                                                             for t in rep["open"])
    assert total == pytest.approx(sum(e.cash for e in paid))
    # backtest fills at the adjusted open; the gap check compares with what traded
    assert compare(s, "a")["max_fill_price_gap_bps"] <= 1.0


def test_restart_with_dividends_gives_identical_results(with_dividends):
    s = with_dividends
    _create(s, "straight")
    _create(s, "restarted")
    store.run_account(s, "straight", now=NOW)
    store.run_account(s, "restarted", now=NOW, max_bars=137)
    store.run_account(s, "restarted", now=NOW)
    a, b = _acc(s, "straight"), _acc(s, "restarted")
    assert a.cash == pytest.approx(b.cash)
    assert a.consecutive_losses == b.consecutive_losses
    assert store.reconcile(s, b) == []


def test_split_rescales_held_units(with_dividends):
    s = with_dividends
    _create(s, "a")
    store.run_account(s, "a", now=NOW, max_bars=200)
    acc = _acc(s, "a")
    held = store.load_trader(s, acc, NOW).pf.units.get("SPY", 0.0)
    if not held:
        pytest.skip("strategy flat at the split date in this synthetic history")
    nxt = s.scalar(select(PriceBar.ts).where(PriceBar.ts > acc.last_bar_ts)
                   .order_by(PriceBar.ts).limit(1))
    s.execute(update(PriceBar).where(PriceBar.ts >= nxt)
              .values(raw_open=PriceBar.raw_open / 2, raw_close=PriceBar.raw_close / 2))
    s.execute(update(PriceBar).where(PriceBar.ts == nxt).values(split=2.0, dividend=0.0))
    s.commit()
    store.run_account(s, "a", now=NOW, max_bars=1)
    ev = s.scalars(select(PaperCashEvent).where(PaperCashEvent.kind == "split")).all()
    assert len(ev) == 1 and ev[0].units == held and ev[0].units_change == held
    assert store.reconcile(s, acc) == []
    store.run_account(s, "a", now=NOW)  # restart after the split still reconciles
    assert store.reconcile(s, acc) == []


# --------------------------------------------------------------------------- back-dated fills
def test_market_open_is_new_york_morning():
    assert market_open(utc(2025, 1, 6), "equity", "1d") == utc(2025, 1, 6, 14, 30)  # EST
    assert market_open(utc(2025, 7, 7), "equity", "1d") == utc(2025, 7, 7, 13, 30)  # EDT
    assert market_open(utc(2025, 7, 7, 5), "crypto", "1h") == utc(2025, 7, 7, 5)


def test_back_dated_fills_are_flagged(with_dividends):
    s = with_dividends
    _create(s, "a")
    acc = _acc(s, "a")
    acc.starts_after = utc(2020, 1, 1)  # count every bar as the account's own
    store.run_account(s, "a", now=utc(2030, 1, 1))  # everything decided long after
    rep = late_fills(s, acc)
    assert rep["late"] == rep["checked"] > 0 and rep["unknown"] == 0
    s.execute(update(PaperOrder).values(created_at=None))
    assert late_fills(s, acc)["unknown"] == rep["checked"]
    # decided the evening before each fill: on time
    for o in s.scalars(select(PaperOrder)):
        o.created_at = o.signal_ts + timedelta(hours=23)
    s.flush()
    assert late_fills(s, acc)["late"] == 0
    from apex.paper_record import record
    assert "warnings" in record(s, "a", now=utc(2030, 1, 1))
