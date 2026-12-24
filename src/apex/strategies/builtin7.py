"""Strategy batch 7: well-known rules from popular trading books (H55-H60).

Each rule is written from the book's published, widely quoted idea, in our own words; no
book text is reproduced. The multi-market book ideas (Dual Momentum, Ivy Portfolio timing)
live in ``multi.py``. Same contract as the other batches: causal, positions in [-1, 1],
the backtester fills a signal at the next bar's open.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from apex.domain.market import AssetClass, Timeframe
from apex.strategies import indicators as ind
from apex.strategies.base import Strategy
from apex.strategies.builtin import _meta
from apex.strategies.builtin2 import _trade
from apex.strategies.registry import register

DAILY = (Timeframe.D1,)
STOCKS = (AssetClass.EQUITY, AssetClass.FUTURES)


def _no_stop(bars: pd.DataFrame) -> pd.Series:
    return pd.Series(-np.inf, index=bars.index)


@register
class DoubleSevens(Strategy):
    meta = _meta("MR-D7-001", "Double 7s", "mean_reversion",
                 "Larry Connors' 'Double 7s' (Short Term Trading Strategies That Work): in a "
                 "market above its 200-day average, a close at a 7-day low tends to bounce; "
                 "sell into the bounce at a 7-day high.",
                 "close > SMA(`trend`) and close is the lowest close of the last `n` bars",
                 "close is the highest close of the last `n` bars",
                 "none (as in the book)", "the `n`-bar high close",
                 {"trend": 200, "n": 7},
                 tfs=DAILY, assets=STOCKS, regimes=("trending",))

    def target_position(self, bars, p):
        c, n = bars["close"], int(p["n"])
        sig = ((c > ind.sma(c, int(p["trend"]))) & (c <= c.rolling(n, min_periods=n).min()))
        return _trade(bars, sig.astype(float), _no_stop(bars),
                      exit_long=c >= c.rolling(n, min_periods=n).max())


@register
class TrendTemplate(Strategy):
    meta = _meta("TF-TMPL-001", "Trend Template", "trend_following",
                 "Mark Minervini's 'Trend Template' (Trade Like a Stock Market Wizard): only "
                 "own a stock in a clean, mature uptrend, near its yearly high and well off "
                 "its yearly low. The book's relative-strength ranking needs a stock universe "
                 "and is left out here.",
                 "all true: close > SMA150 and SMA200; SMA150 > SMA200; SMA200 above its "
                 "value `rising` bars ago; SMA50 > SMA150; close > SMA50; close >= "
                 "(1 + `off_low`) x 252-bar low; close >= (1 - `near_high`) x 252-bar high",
                 "close below SMA50", "`stop_pct` below the entry close (the book's 7-8% "
                 "maximum loss)", "none (ride the trend)",
                 {"rising": 21, "off_low": 0.30, "near_high": 0.25, "stop_pct": 0.08},
                 tfs=DAILY, assets=STOCKS, regimes=("trending",))

    def target_position(self, bars, p):
        c, h, lo = bars["close"], bars["high"], bars["low"]
        s50, s150, s200 = ind.sma(c, 50), ind.sma(c, 150), ind.sma(c, 200)
        hi52, lo52 = h.rolling(252, min_periods=252).max(), lo.rolling(252, min_periods=252).min()
        ok = ((c > s150) & (c > s200) & (s150 > s200) & (s200 > s200.shift(int(p["rising"])))
              & (s50 > s150) & (c > s50) & (c >= (1 + p["off_low"]) * lo52)
              & (c >= (1 - p["near_high"]) * hi52))
        return _trade(bars, ok.astype(float), c * (1 - p["stop_pct"]), exit_long=c < s50)


@register
class HolyGrail(Strategy):
    meta = _meta("TF-HOLY-001", "Holy Grail pullback", "trend_following",
                 "Linda Raschke's 'Holy Grail' (Street Smarts): when ADX shows a strong "
                 "trend, the first pullback to the 20-period EMA is a low-risk entry back in "
                 "the trend's direction.",
                 "ADX(14) > `adx_min` with +DI > -DI, the low touched the 20 EMA within the "
                 "last `touch_bars` bars, then a close above the prior bar's high (mirror "
                 "image for shorts)",
                 "stop or target", "the lowest low of the last `touch_bars` bars (highest "
                 "high for shorts)",
                 "the highest high of the prior `swing` bars, and at least 1x the risk",
                 {"adx_min": 30.0, "ema": 20, "touch_bars": 3, "swing": 20,
                  "allow_short": True},
                 tfs=DAILY, regimes=("trending",))

    def target_position(self, bars, p):
        h, lo, c = bars["high"], bars["low"], bars["close"]
        a, pdi, mdi = ind.adx(bars, 14)
        e, k = ind.ema(c, int(p["ema"])), int(p["touch_bars"])
        strong = a > p["adx_min"]
        touched_dn = (lo <= e).astype(float).rolling(k, min_periods=k).max() == 1
        touched_up = (h >= e).astype(float).rolling(k, min_periods=k).max() == 1
        long_ = strong & (pdi > mdi) & touched_dn & (c > h.shift(1)) & (c > e)
        short = (strong & (mdi > pdi) & touched_up & (c < lo.shift(1)) & (c < e)
                 & bool(p["allow_short"]))
        sig = long_.astype(float) - short.astype(float)
        lo_k, hi_k = lo.rolling(k, min_periods=k).min(), h.rolling(k, min_periods=k).max()
        stop = pd.Series(np.where(sig > 0, lo_k, hi_k), index=bars.index)
        risk = (c - stop).abs()
        sw = int(p["swing"])
        tgt_long = np.maximum(h.shift(1).rolling(sw, min_periods=sw).max(), c + risk)
        tgt_short = np.minimum(lo.shift(1).rolling(sw, min_periods=sw).min(), c - risk)
        target = pd.Series(np.where(sig > 0, tgt_long, tgt_short), index=bars.index)
        return _trade(bars, sig, stop, target)


def _session_dates(bars: pd.DataFrame) -> pd.Series:
    return pd.to_datetime(bars["ts"], utc=True).dt.tz_localize(None).dt.normalize()


@register
class BestSixMonths(Strategy):
    meta = _meta("SEAS-6M-001", "Best six months", "seasonal",
                 "The Stock Trader's Almanac 'best six months' (Yale Hirsch): shares have "
                 "historically done most of their gaining from November to April, so hold "
                 "them then and sit in cash from May to October.",
                 "a bar dated in `start_month` .. `end_month` (wrapping over the year end); "
                 "filled at the next open",
                 "the first bar outside those months", "none", "none",
                 {"start_month": 11, "end_month": 4},
                 tfs=DAILY, assets=STOCKS)

    def target_position(self, bars, p):
        m = _session_dates(bars).dt.month
        a, b = int(p["start_month"]), int(p["end_month"])
        inside = (m >= a) | (m <= b) if a > b else (m >= a) & (m <= b)
        return inside.astype(float).set_axis(bars.index)


@register
class TurnOfMonth(Strategy):
    meta = _meta("SEAS-TOM-001", "Turn of the month", "seasonal",
                 "The turn-of-the-month effect (Stock Trader's Almanac and many studies): "
                 "share prices have tended to rise around the last trading day of a month "
                 "and the first few of the next, as monthly pay and fund flows arrive.",
                 "hold from the open of the month's last `days_before` weekdays to the "
                 "close of its `days_after`-th trading day of the next month (the calendar "
                 "is known in advance; exchange holidays are not, so a holiday at month end "
                 "can shift the entry by a day)",
                 "after the `days_after`-th trading day of the new month", "none", "none",
                 {"days_before": 1, "days_after": 3},
                 tfs=DAILY, assets=STOCKS)

    def target_position(self, bars, p):
        d = _session_dates(bars)
        nxt = (d + pd.offsets.MonthBegin(1)).to_numpy("datetime64[D]")
        day = d.to_numpy("datetime64[D]")
        left = np.busday_count(day + np.timedelta64(1, "D"), nxt)  # weekdays after today
        month = d.dt.year * 12 + d.dt.month
        idx = month.groupby(month).cumcount().to_numpy()  # trading day of month, from 0
        # the signal at bar t sets the position from bar t+1's open
        sig = (left <= int(p["days_before"])) | (idx < int(p["days_after"]) - 1)
        return pd.Series(sig.astype(float), index=bars.index)


@register
class ParabolicSar(Strategy):
    meta = _meta("TF-PSAR-001", "Parabolic SAR", "trend_following",
                 "Welles Wilder's Parabolic stop-and-reverse (New Concepts in Technical "
                 "Trading Systems): a trailing stop that speeds up as the trend makes new "
                 "extremes; when price crosses it, reverse.",
                 "always in the market: long while price stays above the SAR, short below "
                 "it (flat instead of short when allow_short is off)",
                 "the bar's range crosses the SAR (stop and reverse)",
                 "the SAR itself", "none",
                 {"af_start": 0.02, "af_step": 0.02, "af_max": 0.2, "allow_short": True},
                 tfs=DAILY, regimes=("trending",))

    def target_position(self, bars, p):
        h, lo = bars["high"].to_numpy(float), bars["low"].to_numpy(float)
        n = len(h)
        out = np.zeros(n)
        if n < 2:
            return pd.Series(out, index=bars.index)
        a0, step, amax = p["af_start"], p["af_step"], p["af_max"]
        trend = 1.0 if h[1] >= h[0] else -1.0
        sar = lo[0] if trend > 0 else h[0]
        ep = h[1] if trend > 0 else lo[1]
        af = a0
        for i in range(1, n):
            sar = sar + af * (ep - sar)
            if trend > 0:
                sar = min(sar, lo[i - 1], lo[i - 2] if i >= 2 else lo[i - 1])
                if lo[i] < sar:  # stop hit: reverse
                    trend, sar, ep, af = -1.0, ep, lo[i], a0
                elif h[i] > ep:
                    ep, af = h[i], min(af + step, amax)
            else:
                sar = max(sar, h[i - 1], h[i - 2] if i >= 2 else h[i - 1])
                if h[i] > sar:
                    trend, sar, ep, af = 1.0, ep, h[i], a0
                elif lo[i] < ep:
                    ep, af = lo[i], min(af + step, amax)
            out[i] = trend if (trend > 0 or p["allow_short"]) else 0.0
        return pd.Series(out, index=bars.index)
