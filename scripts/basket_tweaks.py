"""History tests of tweaks to the fund basket (throwaway research branch; never merge).

Each variant is MR-IBS-BASKET-001 on the 13 US funds at the practice account's size
(gross 0.38), backtested over all stored history with the portfolio backtester (next-open
fills, normal costs). Variants change only the target weights:

  base        the current rules
  true5       a real 5-day limit (the count does not restart) and, after a time-out exit,
              no new buy of that fund until it closes above its prior day's high
  sectors9    the nine sector funds only (no SPY, QQQ, IWM, DIA)
  groupcap    the four index funds together hold at most two funds' worth
  crowd       when more than 6 funds signal at once, each is cut so the total is 6 funds
  volsize     each fund sized by 1 / its 20-day volatility (scaled to the basket average,
              at most 2x a normal share, never more than gross in total)

For each it prints yearly figures, the worst month, the luck test (deflated Sharpe with every
variant counted as a try), the two halves of history, and how often the 6-in-a-row pause
would have tripped: counting losing trades (now) or losing days (tweak 6), and what the next
10 days did after each trip (a trip that skips a fall helps; one that skips a bounce hurts).
Usage: python basket_tweaks.py SOURCE SYMBOLS   (needs APEX_DATABASE_URL with the bars)
"""
import statistics
import sys

import numpy as np
import pandas as pd

from apex.backtest.metrics import max_drawdown
from apex.backtest.portfolio import run_portfolio_backtest
from apex.backtest.validation import deflated_sharpe
from apex.core.config import get_settings
from apex.db.session import make_engine, make_session_factory, session_scope
from apex.domain.market import Timeframe
from apex.marketdata.repository import get_instrument, load_bars, to_spec
from apex.strategies.base import StrategyMeta
from apex.strategies.multi import IbsBasket, MultiStrategy, align

source, symbols = sys.argv[1], sys.argv[2].split(",")
INDEX = {"SPY", "QQQ", "IWM", "DIA"}
GROSS, THR, MAXB = 0.38, 0.2, 5

factory = make_session_factory(make_engine(get_settings().database_url))
with session_scope(factory) as s:
    frames = align({sym: load_bars(s, get_instrument(s, sym).id, Timeframe("1d"), source,
                                   None, None) for sym in symbols})
    specs = {sym: to_spec(get_instrument(s, sym)) for sym in symbols}


def base_signal(b: pd.DataFrame) -> np.ndarray:
    from apex.strategies.builtin2 import InternalBarStrength
    return InternalBarStrength().target_position(b, {"threshold": THR, "max_bars": MAXB}
                                                 ).to_numpy(float)


def true5_signal(b: pd.DataFrame) -> np.ndarray:
    c, h, lo = (b[k].to_numpy(float) for k in ("close", "high", "low"))
    rng = np.where(h - lo > 0, h - lo, np.nan)
    ibs = (c - lo) / rng
    up = np.concatenate([[False], c[1:] > h[:-1]])
    out, state, age, blocked = np.zeros(len(c)), 0, 0, False
    for i in range(len(c)):
        if state:
            age += 1
            if up[i]:
                state = 0
            elif age >= MAXB:
                state, blocked = 0, True
                out[i] = 0
                continue  # no buy on the exit day either
        if blocked and up[i]:
            blocked = False
        if not state and not blocked and ibs[i] < THR:
            state, age = 1, 0
        out[i] = state
    return out


def weights(kind: str, bars: dict[str, pd.DataFrame]) -> pd.DataFrame:
    syms = list(bars)
    sig = {s: (true5_signal if kind == "true5" else base_signal)(b) for s, b in bars.items()}
    sig = pd.DataFrame(sig, index=next(iter(bars.values())).index)
    n = len(syms)
    share = GROSS / n
    w = sig * share
    if kind == "groupcap":
        idx = [s for s in syms if s in INDEX]
        k = sig[idx].sum(axis=1)
        w[idx] = w[idx].mul(np.minimum(1.0, 2.0 / k.replace(0, np.nan)).fillna(1.0), axis=0)
    elif kind == "crowd":
        k = sig.sum(axis=1)
        w = w.mul(np.minimum(1.0, 6.0 / k.replace(0, np.nan)).fillna(1.0), axis=0)
    elif kind == "volsize":
        vol = pd.DataFrame({s: np.log(b["close"]).diff().rolling(20).std().to_numpy()
                            for s, b in bars.items()}, index=sig.index)
        inv = 1.0 / vol
        scale = inv.div(inv.mean(axis=1), axis=0).clip(upper=2.0).fillna(1.0)
        w = (sig * share * scale)
        tot = w.sum(axis=1)
        w = w.mul(np.minimum(1.0, GROSS / tot.replace(0, np.nan)).fillna(1.0), axis=0)
    return w


class Variant(MultiStrategy):
    legs = None

    def __init__(self, kind: str):
        self.kind = kind
        self.meta = StrategyMeta(**{**IbsBasket.meta.__dict__, "key": f"TWEAK-{kind}",
                                    "default_params": {}})

    def target_weights(self, bars, params):  # noqa: ANN001
        return weights(self.kind, bars)


def fund_trades(fills: pd.DataFrame) -> list[tuple[pd.Timestamp, float]]:
    """(exit time, P&L after costs) of each fund's round trip, flat to flat."""
    out = []
    for sym, f in fills.groupby("symbol", sort=False):
        units = avg = pnl = 0.0
        for r in f.itertuples(index=False):
            pnl -= r.cost
            new = units + r.units
            if units and (units > 0) != (r.units > 0):
                pnl += min(abs(r.units), abs(units)) * np.sign(units) * (r.price - avg)
            elif new:
                avg = (avg * units + r.price * r.units) / new if units else r.price
            units = 0.0 if abs(new) < 1e-9 else new
            if not units:
                out.append((r.ts, pnl))
                pnl = avg = 0.0
    return sorted(out)


def trips(flags: list[tuple[pd.Timestamp, bool]]) -> list[pd.Timestamp]:
    """Times a 6-in-a-row run completes (the count restarts after each trip)."""
    out, run = [], 0
    for t, bad in flags:
        run = run + 1 if bad else 0
        if run >= 6:
            out.append(t)
            run = 0
    return out


def after(eq: pd.Series, at: list[pd.Timestamp], days: int = 10) -> list[float]:
    res = []
    for t in at:
        i = eq.index.searchsorted(t)
        if i + days < len(eq):
            res.append(float(eq.iloc[i + days] / eq.iloc[i] - 1))
    return res


kinds = ["base", "true5", "sectors9", "groupcap", "crowd", "volsize"]
results = {}
for kind in kinds:
    use = {s: f for s, f in frames.items() if kind != "sectors9" or s not in INDEX}
    bt = run_portfolio_backtest(use, Variant(kind), {s: specs[s] for s in use})
    results[kind] = bt

print(f"fund basket tweaks on {len(symbols)} funds, {frames[symbols[0]]['ts'].iloc[0]:%Y-%m-%d}"
      f" to {frames[symbols[0]]['ts'].iloc[-1]:%Y-%m-%d}, gross {GROSS}")
hdr = ("variant   yr%   sharpe  maxDD   worstM  bestM  upM%  trades/yr  days-in  "
       "luck(DSR)  first-half yr%  second-half yr%")
print(hdr)
for kind, bt in results.items():
    eq = bt.equity
    r = eq.pct_change().dropna()
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    cagr = (eq.iloc[-1] / eq.iloc[0]) ** (1 / yrs) - 1
    sh = r.mean() / r.std() * np.sqrt(252)
    m = eq.resample("ME").last().pct_change().dropna()
    dsr = deflated_sharpe(r, len(kinds))["dsr"]
    mid = eq.index[len(eq) // 2]
    h1, h2 = eq[eq.index <= mid], eq[eq.index >= mid]
    y1 = (h1.iloc[-1] / h1.iloc[0]) ** (365.25 / (h1.index[-1] - h1.index[0]).days) - 1
    y2 = (h2.iloc[-1] / h2.iloc[0]) ** (365.25 / (h2.index[-1] - h2.index[0]).days) - 1
    ft = fund_trades(bt.fills)
    expo = (bt.position > 0).mean()
    print(f"{kind:9s} {cagr:5.2%} {sh:6.2f} {max_drawdown(eq):7.2%} {m.min():7.2%} "
          f"{m.max():6.2%} {(m > 0).mean():5.0%} {len(ft) / yrs:9.0f} {expo:8.0%} "
          f"{dsr:9.1%} {y1:14.2%} {y2:15.2%}")

print("\n6-in-a-row pause: trips per year and what the next 10 days did after a trip")
print("variant   losing-trades: trips/yr  next10 mean  next10 up%   |  losing-days: trips/yr"
      "  next10 mean  next10 up%")
for kind, bt in results.items():
    eq = bt.equity
    yrs = (eq.index[-1] - eq.index[0]).days / 365.25
    ft = fund_trades(bt.fills)
    t_tr = trips([(t, p < 0) for t, p in ft])
    d = eq.diff().dropna()
    invested = bt.position.reindex(d.index) > 0
    t_dy = trips([(t, v < 0) for t, v, inv in zip(d.index, d.to_numpy(), invested, strict=True)
                  if inv])
    a_tr, a_dy = after(eq, t_tr), after(eq, t_dy)

    def fmt(a, t):  # noqa: ANN001
        return (f"{len(t) / yrs:8.1f}  {statistics.mean(a) if a else 0:+10.2%}  "
                f"{(np.array(a) > 0).mean() if a else 0:9.0%}")
    print(f"{kind:9s} {fmt(a_tr, t_tr)}   |  {fmt(a_dy, t_dy)}")

print("\nyearly return by variant")
print("year " + " ".join(f"{k:>9s}" for k in kinds))
yearly = {k: bt.equity.resample("YE").last().pct_change() for k, bt in results.items()}
first = {k: bt.equity.iloc[0] for k, bt in results.items()}
for y in sorted({t.year for t in results["base"].equity.index}):
    row = []
    for k, bt in results.items():
        e = bt.equity[bt.equity.index.year == y]
        prev = bt.equity[bt.equity.index.year < y]
        start = prev.iloc[-1] if len(prev) else first[k]
        row.append(f"{e.iloc[-1] / start - 1:+9.2%}")
    print(f"{y} " + " ".join(row))
