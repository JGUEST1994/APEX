"""Fading alarm: is a strategy doing worse than its own history says is normal?

The strategy's daily returns before a start date say what it usually earns and how much it
swings. After the start date, each day's running total is compared with that. Because the
check is repeated every day, a plain "worse than 95% of the time" line would be crossed by
luck far more often than 5% of the time. So the line is set by simulation: histories are
reshuffled in blocks of days, and the line is placed where only the stated share of them
EVER crosses it over the whole period watched.

It cannot prove that an idea has stopped working, and it assumes the history itself was
fair; a history chosen because it looked good makes the alarm ring early.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

import numpy as np
import pandas as pd

MIN_DAYS = 20  # days of new results before any verdict
MIN_HISTORY = 250  # days of history needed to know what is normal
WATCH, ALARM = 0.20, 0.05  # chance that a healthy strategy ever crosses each line


@dataclass(frozen=True)
class Fading:
    level: str  # too_early | ok | watch | alarm | unknown
    days: int
    total_return: float
    expected_return: float | None
    score: float | None  # running total against expectation, in typical swings
    watch_line: float | None
    alarm_line: float | None
    note: str

    def as_dict(self) -> dict:
        return asdict(self)


def _scores(r: np.ndarray, mean: float, sd: float) -> np.ndarray:
    """Standardised running totals for days MIN_DAYS, MIN_DAYS+1, ... (last axis = days)."""
    n = np.arange(1, r.shape[-1] + 1)
    z = (np.cumsum(r, axis=-1) - mean * n) / (sd * np.sqrt(n))
    return z[..., MIN_DAYS - 1:]


def lines(history: np.ndarray, horizon: int, *, paths: int = 4000, block: int = 10,
          seed: int = 7) -> tuple[float, float]:
    """(watch, alarm) lines for the running score over ``horizon`` days."""
    rng = np.random.default_rng(seed)
    blocks = math.ceil(horizon / block)
    starts = rng.integers(0, len(history) - block + 1, size=(paths, blocks))
    idx = (starts[..., None] + np.arange(block)).reshape(paths, -1)[:, :horizon]
    # the history's own average is only an estimate of what the idea really earns
    doubt = rng.normal(0.0, history.std() / math.sqrt(len(history)), size=(paths, 1))
    worst = _scores(history[idx] + doubt, history.mean(), history.std()).min(axis=1)
    watch, alarm = np.quantile(worst, [WATCH, ALARM])
    return float(watch), float(alarm)


def check(history: pd.Series, live: pd.Series, horizon: int = 252) -> Fading:
    """Judge ``live`` daily returns against ``history`` (daily returns from before it)."""
    h = np.log1p(history.to_numpy(float))
    x = np.log1p(live.to_numpy(float))
    total = float(np.expm1(x.sum()))
    n = len(x)
    if len(h) < MIN_HISTORY or not np.isfinite(h).all() or h.std() == 0:
        return Fading("unknown", n, total, None, None, None, None,
                      "not enough history to know what is normal")
    expected = float(np.expm1(h.mean() * n))
    if n < MIN_DAYS:
        return Fading("too_early", n, total, expected, None, None, None,
                      f"needs {MIN_DAYS} days of new results, has {n}")
    watch, alarm = lines(h, max(horizon, n))
    score = float(_scores(x, h.mean(), h.std())[-1])
    if score < alarm:
        level, note = "alarm", (f"worse than a healthy version of this idea would ever be in "
                                f"{1 - ALARM:.0%} of simulated periods")
    elif score < watch:
        level, note = "watch", (f"worse than a healthy version of this idea would ever be in "
                                f"{1 - WATCH:.0%} of simulated periods")
    else:
        level, note = "ok", "within its normal range"
    return Fading(level, n, total, expected, score, watch, alarm, note)
