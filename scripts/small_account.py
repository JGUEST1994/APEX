"""Small-account study (research only: nothing is traded, no account is touched).

Question: what would it take to make about GBP 200 a month from a GBP 10,000 account
(2% a month, 24% a year), and how often would the attempt lose money?

For each candidate (buy-and-hold index funds and the strategies that passed the tournament)
it backtests the unleveraged version on stored daily prices, then applies leverage as a
spread bet, CFD or micro future would: each day's return times the leverage, less overnight
financing on the whole market exposure (base rate + broker markup, FIN_RATE a year). It
reports long-run growth, worst falls, how many months made 2% or more, and a "real life"
replay: start GBP 10,000 in every month since the data begins, take out GBP 200 at each
month end, and see where the account is after 12 and 24 months.

Caveat printed with the results: the fund-basket strategies were designed after seeing these
US funds, so their history flatters them; buy-and-hold has no such bias.

Usage: python scripts/small_account.py --source tiingo --start 2000-01-03 --end 2026-12-01
"""
from __future__ import annotations

import argparse
from datetime import UTC, datetime

import numpy as np
import pandas as pd

from apex.backtest.engine import BacktestConfig
from apex.backtest.experiments import _load_legs
from apex.backtest.portfolio import run_portfolio_backtest
from apex.core.config import get_settings
from apex.db.session import make_engine, make_session_factory
from apex.domain.market import Timeframe
from apex.strategies.multi import align, all_multi_strategies

START_GBP, TAKE_GBP = 10_000.0, 200.0
US13 = "SPY,QQQ,IWM,DIA,XLB,XLE,XLF,XLI,XLK,XLP,XLU,XLV,XLY"
CANDIDATES = [  # label, strategy key (None = buy and hold), symbols, params, cost multiplier
    ("Hold S&P 500 (SPY)", None, "SPY", {}, 1.0),
    ("Hold Nasdaq 100 (QQQ)", None, "QQQ", {}, 1.0),
    ("Fund basket dips (practice-run idea)", "MR-IBS-BASKET-001", US13, {}, 1.0),
    ("Fund basket dips, triple costs", "MR-IBS-BASKET-001", US13, {}, 3.0),
    ("Fund basket dips, QQQ/SPY only", "MR-IBS-BASKET-001", "QQQ,SPY", {}, 1.0),
    ("Ivy trend timing, 13 US funds", "TF-IVY-001", US13, {}, 1.0),
    ("Dual momentum SPY/EFA/AGG", "MOM-DUAL-001", "SPY,EFA,AGG", {}, 1.0),
]
LEVERAGES = [1, 2, 3, 5]


def daily_returns(session, key, symbols, params, cost_mult, source, start, end):
    """Unleveraged daily returns and the share of the money in the market each day."""
    syms = symbols.split(",")
    bars, specs, _ = _load_legs(session, syms, Timeframe.D1, source, start, end)
    if key is None:
        df = bars[syms[0]]
        close = pd.Series(df["close"].to_numpy(float), index=pd.DatetimeIndex(df["ts"]))
        r = close.pct_change().fillna(0.0)
        return r, pd.Series(1.0, index=r.index)
    strat = all_multi_strategies()[key]()
    p = strat.params(params)
    res = run_portfolio_backtest(bars, strat, specs, p, BacktestConfig(cost_multiplier=cost_mult))
    eq = res.equity
    r = eq.pct_change().fillna(0.0)
    frames = align(bars)
    w = strat.target_weights({s: f.copy() for s, f in frames.items()}, p)
    expo = w.abs().sum(axis=1).clip(upper=1.0).to_numpy(float)
    # orders fill at the next open, so money is in the market from the bar after the signal
    expo = pd.Series(np.r_[0.0, expo[:-1]], index=eq.index)
    return r, expo


def lever(r: pd.Series, expo: pd.Series, lev: float, fin_rate: float) -> pd.Series:
    out = lev * r - lev * expo * fin_rate / 252.0
    # once the account is wiped out it stays at zero (a broker closes you out before that)
    eq = (1 + out).cumprod()
    dead = (eq <= 0.0).cummax()
    return out.where(~dead, -1.0).where(~dead.shift(1, fill_value=False), 0.0)


def stats(r: pd.Series) -> dict:
    eq = (1 + r).cumprod()
    years = len(r) / 252.0
    cagr = eq.iloc[-1] ** (1 / years) - 1 if eq.iloc[-1] > 0 else -1.0
    dd = (eq / eq.cummax() - 1).min()
    m = (1 + r).groupby(r.index.tz_localize(None).to_period("M")).prod() - 1
    y = (1 + r).groupby(r.index.year).prod() - 1
    return {"cagr": cagr, "max_drop": dd, "worst_month": m.min(), "worst_year": y.min(),
            "months_2pct": (m >= 0.02).mean(), "months_losing": (m < 0).mean(),
            "monthly": m, "wiped": bool(eq.iloc[-1] <= 0)}


def replay(monthly: pd.Series, horizon: int) -> dict:
    """Start GBP 10k in every month, take GBP 200 out at each month end."""
    ends, taken, stopped = [], [], 0
    vals = monthly.to_numpy(float)
    for i in range(len(vals) - horizon + 1):
        bal, got = START_GBP, 0.0
        for j in range(horizon):
            bal *= 1 + vals[i + j]
            pay = min(TAKE_GBP, max(bal, 0.0))
            bal -= pay
            got += pay
            if bal <= 0:
                break
        ends.append(bal)
        taken.append(got)
        stopped += bal < 0.5 * START_GBP
    ends = np.array(ends)
    return {"starts": len(ends), "median_end": float(np.median(ends)),
            "worst_end": float(ends.min()), "below_start": float((ends < START_GBP).mean()),
            "below_half": float((ends < 0.5 * START_GBP).mean())}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", default="tiingo")
    ap.add_argument("--start", default="2000-01-03")
    ap.add_argument("--end", default=datetime.now(UTC).strftime("%Y-%m-01"))
    ap.add_argument("--fin-rate", type=float, default=0.065,
                    help="overnight financing a year on market exposure (base + markup)")
    a = ap.parse_args()
    start = datetime.fromisoformat(a.start).replace(tzinfo=UTC)
    end = datetime.fromisoformat(a.end).replace(tzinfo=UTC)
    factory = make_session_factory(make_engine(get_settings().database_url))
    print(f"SMALL-ACCOUNT STUDY (SIMULATED) {a.source} daily {a.start}..{a.end}, "
          f"financing {a.fin_rate:.1%}/yr on exposure when leveraged; GBP {START_GBP:,.0f} "
          f"start, GBP {TAKE_GBP:,.0f} taken monthly in the replay")
    head = (f"{'idea':38} {'lev':>3} {'growth/yr':>9} {'worst drop':>10} {'worst yr':>8} "
            f"{'worst mo':>8} {'mo>=2%':>6} {'mo<0':>5} | {'12m median':>10} {'<start':>6} "
            f"{'<half':>5} | {'24m median':>10} {'<start':>6} {'<half':>5} {'worst':>7}")
    print(head)
    rows = []
    with factory() as s:
        for label, key, syms, params, cm in CANDIDATES:
            try:
                r, expo = daily_returns(s, key, syms, params, cm, a.source, start, end)
            except Exception as exc:  # noqa: BLE001 - one missing market skips one row
                print(f"{label}: skipped ({exc})")
                continue
            print(f"# {label}: {r.index[0].date()}..{r.index[-1].date()}, "
                  f"time in market {expo.mean():.0%}")
            for lev in LEVERAGES:
                fin = a.fin_rate if lev > 1 else 0.0
                st = stats(lever(r, expo, lev, fin))
                r12, r24 = replay(st["monthly"], 12), replay(st["monthly"], 24)
                print(f"{label[:38]:38} {lev:>3} {st['cagr']:>9.1%} {st['max_drop']:>10.1%} "
                      f"{st['worst_year']:>8.1%} {st['worst_month']:>8.1%} "
                      f"{st['months_2pct']:>6.0%} {st['months_losing']:>5.0%} | "
                      f"{r12['median_end']:>10,.0f} {r12['below_start']:>6.0%} "
                      f"{r12['below_half']:>5.0%} | {r24['median_end']:>10,.0f} "
                      f"{r24['below_start']:>6.0%} {r24['below_half']:>5.0%} "
                      f"{r24['worst_end']:>7,.0f}" + ("  WIPED OUT" if st["wiped"] else ""))
                rows.append({"idea": label, "leverage": lev, "cagr": st["cagr"],
                             "max_drop": st["max_drop"], "worst_year": st["worst_year"],
                             "worst_month": st["worst_month"],
                             "months_2pct": st["months_2pct"],
                             "months_losing": st["months_losing"],
                             "m12_median": r12["median_end"],
                             "m12_below_start": r12["below_start"],
                             "m12_below_half": r12["below_half"],
                             "m24_median": r24["median_end"],
                             "m24_below_start": r24["below_start"],
                             "m24_below_half": r24["below_half"],
                             "m24_worst": r24["worst_end"]})
    print("----- small-account.csv")
    print(pd.DataFrame(rows).to_csv(index=False, float_format="%.4f"), end="")
    print("----- end")
    print("Note: the fund-basket ideas were designed after seeing these US funds, so their "
          "history flatters them. Past prices do not promise future results.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
