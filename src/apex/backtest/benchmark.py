"""The fair comparison: what simply holding the same market(s) would have made.

Two yardsticks, both without costs:
  * holding: every market of the strategy bought in equal parts and held;
  * same money: the same, but with only the share of the account the strategy had in the
    market on average. A strategy that is mostly in cash should not be marked down for a
    rising market it was barely in, nor praised for missing a fall.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from apex.strategies.multi import align


def holding_returns(bars: pd.DataFrame | dict[str, pd.DataFrame]) -> pd.Series:
    """Per-bar close-to-close return of holding the market, or all legs in equal parts
    (kept equal every bar). The first bar is 0."""
    if not isinstance(bars, dict):
        bars = {"": bars}
    frames = align(bars)
    moves = [f["close"].astype(float).pct_change().fillna(0.0).to_numpy()
             for f in frames.values()]
    ts = pd.DatetimeIndex(next(iter(frames.values()))["ts"])
    return pd.Series(np.mean(moves, axis=0), index=ts)


def net_invested(signal: pd.Series | pd.DataFrame, leverage: float = 1.0) -> np.ndarray:
    """Net share of the account in the market at each bar (long minus short), from a
    strategy's target position or weights."""
    if isinstance(signal, pd.DataFrame):
        w = signal.fillna(0.0).to_numpy(float)
        gross = np.abs(w).sum(axis=1)
        return w.sum(axis=1) * np.where(gross > leverage, leverage / np.maximum(gross, 1e-12), 1.0)
    return signal.fillna(0.0).clip(-1.0, 1.0).to_numpy(float) * leverage
