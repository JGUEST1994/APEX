"""Oil "risk fund" study (research only: nothing is traded, no account is touched).

Question: if GBP 100 goes into a separate pot every month and is used only for short bets on
oil (a spread bet or CFD that gains when oil falls), what would have happened since 2006?

Oil price: the USO fund (dividend-adjusted daily closes from Tiingo), which follows front-month
US oil futures much as an oil spread bet or CFD does, including the cost of rolling futures.
The ProShares 2x inverse oil fund (SCO) is shown too, as a ready-made "short oil" product.

Ideas, each sized as exposure = pot x leverage, decided at the close and held from the next day:
  always-short     short oil every day (the plain bet that oil goes down)
  trend-short      short only while oil is below its 200-day average, else in cash
  spike-fade       short for 10 days after oil rises 15% or more in 20 days, else in cash
Costs: 0.1% of exposure each time a position opens or closes (spread), plus 2.5% a year on
exposure while short (funding / rolling charges). A day that loses the whole pot closes it out
(a UK broker's negative-balance protection stops it going below zero); the next GBP 100 starts
it again. Guardrails tested: leverage 1, 2 and 5 (the FCA retail limit on oil is 10).

Usage: python scripts/oil_risk_fund.py --source tiingo --start 2006-04-10 --end 2026-12-01
"""
from __future__ import annotations

import argparse
from datetime import UTC, datetime

import numpy as np
import pandas as pd

from apex.core.config import get_settings
from apex.db.session import make_engine, make_session_factory
from apex.domain.market import Timeframe
from apex.marketdata.repository import get_instrument, load_bars

MONTHLY_GBP = 100.0
SPREAD = 0.001
HOLD_COST = 0.025
LEVERAGES = [1, 2, 5]


def closes(session, sym, source, start, end) -> pd.Series:
    b = load_bars(session, get_instrument(session, sym).id, Timeframe.D1, source, start, end)
    return pd.Series(b["close"].to_numpy(float), index=pd.DatetimeIndex(b["ts"]))


def positions(px: pd.Series) -> dict[str, pd.Series]:
    """1 = short oil, 0 = cash; decided at the close, so held from the next day."""
    always = pd.Series(1.0, index=px.index)
    trend = (px < px.rolling(200).mean()).astype(float)
    spike = px / px.shift(20) - 1 >= 0.15
    fade = spike.astype(float).rolling(10, min_periods=1).max().fillna(0.0)
    return {"always-short": always, "trend-short": trend, "spike-fade": fade}


def daily(px: pd.Series, pos: pd.Series, lev: float) -> pd.Series:
    r = px.pct_change().fillna(0.0)
    held = pos.shift(1).fillna(0.0)
    trades = held.diff().abs().fillna(held.iloc[0])
    return lev * (-held * r - held * HOLD_COST / 252.0 - trades * SPREAD)


def pot(rets: pd.Series) -> dict:
    """Add GBP 100 on each month's first trading day; a wiped-out pot restarts next month."""
    bal, paid, wipes, peak, worst = 0.0, 0.0, 0, 0.0, 0.0
    month = None
    by_year: dict[int, float] = {}
    start_of_year = 0.0
    for ts, r in rets.items():
        if ts.year not in by_year:
            start_of_year = bal
            by_year[ts.year] = 0.0
        if (ts.year, ts.month) != month:
            month = (ts.year, ts.month)
            bal += MONTHLY_GBP
            paid += MONTHLY_GBP
            start_of_year += MONTHLY_GBP
        if bal > 0:
            bal *= 1 + r
            if bal <= 0.01:
                bal, wipes = 0.0, wipes + 1
        by_year[ts.year] = bal - start_of_year
        peak = max(peak, bal)
        worst = min(worst, bal / peak - 1 if peak > 0 else 0.0)
    years = pd.Series(by_year)
    return {"paid": paid, "end": bal, "wipes": wipes, "worst_fall": worst,
            "losing_years": int((years < 0).sum()), "years": len(years),
            "best_year": float(years.max()), "worst_year": float(years.min())}


def per_trade(px: pd.Series, pos: pd.Series) -> str:
    r = px.pct_change().fillna(0.0)
    held = pos.shift(1).fillna(0.0)
    start = (held.diff() > 0) | ((held > 0) & (held.index == held.index[0]))
    tid = start.cumsum().where(held > 0)
    t = (1 - r).groupby(tid).prod() - 1 - 2 * SPREAD
    if len(t) == 0:
        return "no trades"
    return (f"{len(t)} trades, {100 * (t > 0).mean():.0f}% won, average {100 * t.mean():+.1f}%, "
            f"worst {100 * t.min():+.1f}% (unleveraged)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="tiingo")
    ap.add_argument("--start", default="2006-04-10")
    ap.add_argument("--end", default=datetime.now(UTC).strftime("%Y-%m-01"))
    a = ap.parse_args()
    start = datetime.fromisoformat(a.start).replace(tzinfo=UTC)
    end = datetime.fromisoformat(a.end).replace(tzinfo=UTC)
    session = make_session_factory(make_engine(get_settings().database_url))()

    px = closes(session, "USO", a.source, start, end)
    print(f"Oil (USO) {px.index[0].date()} to {px.index[-1].date()}: "
          f"{px.iloc[-1] / px.iloc[0] - 1:+.0%} over the period")
    print(f"GBP {MONTHLY_GBP:.0f} a month in; costs: {SPREAD:.1%} spread per open/close, "
          f"{HOLD_COST:.1%}/yr while short\n")
    print(f"{'idea':<14}{'lev':>4}{'paid in':>9}{'pot now':>10}{'wiped':>7}{'worst fall':>12}"
          f"{'losing yrs':>12}{'best yr':>10}{'worst yr':>10}")
    for name, pos in positions(px).items():
        for lev in LEVERAGES:
            s = pot(daily(px, pos, lev))
            print(f"{name:<14}{lev:>4}{s['paid']:>9,.0f}{s['end']:>10,.0f}{s['wipes']:>7}"
                  f"{s['worst_fall']:>12.0%}{s['losing_years']:>7}/{s['years']:<4}"
                  f"{s['best_year']:>10,.0f}{s['worst_year']:>10,.0f}")
        print(f"{'':<14}    {per_trade(px, pos)}")

    for sym, label in [("SCO", "Buy ProShares 2x short oil fund (SCO) monthly"),
                       ("SPY", "Same GBP 100 a month into the S&P 500 fund (SPY)")]:
        try:
            p = closes(session, sym, a.source, start, end)
        except Exception as e:  # noqa: BLE001
            print(f"\n{label}: no data ({e})")
            continue
        s = pot(p.pct_change().fillna(0.0))
        print(f"\n{label}, from {p.index[0].date()}: paid {s['paid']:,.0f}, now {s['end']:,.0f}, "
              f"worst fall {s['worst_fall']:.0%}, losing years {s['losing_years']}/{s['years']}")
    print("\nCaveats: USO's own futures-rolling losses make shorting it look better than shorting "
          "spot oil; spreads and funding vary by broker; no tax.")
    return 0


if __name__ == "__main__":
    np.seterr(all="ignore")
    raise SystemExit(main())
