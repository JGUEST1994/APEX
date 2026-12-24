"""Fading alarm: rings for a broken idea, stays mostly quiet for a healthy one."""

import numpy as np
import pandas as pd

from apex.backtest import fading

RNG = np.random.default_rng(3)
HISTORY = pd.Series(RNG.normal(0.0006, 0.007, 2000))


def test_no_verdict_before_enough_days_or_history():
    assert fading.check(HISTORY, HISTORY[:0]).level == "too_early"
    assert fading.check(HISTORY, HISTORY[:19]).level == "too_early"
    assert fading.check(HISTORY[:100], HISTORY[:60]).level == "unknown"
    assert fading.check(HISTORY * 0, HISTORY[:60]).level == "unknown"


def test_rings_when_the_edge_turns_into_a_steady_loss():
    broken = pd.Series(RNG.normal(-0.003, 0.007, 120))
    f = fading.check(HISTORY, broken)
    assert f.level == "alarm" and f.score < f.alarm_line < f.watch_line
    assert f.total_return < 0 < f.expected_return


def test_a_healthy_idea_checked_every_day_for_a_year_rarely_rings():
    """The point of the simulated line: 5% over the whole year, not 5% a day."""
    rang, naive = [], []
    for seed in range(20):  # many possible histories of the same healthy idea
        rng = np.random.default_rng(seed)
        h = np.log1p(rng.normal(0.0006, 0.007, 2000))
        _, alarm = fading.lines(h, 252, paths=2000)
        fresh = np.log1p(rng.normal(0.0006, 0.007, (500, 252)))
        z = fading._scores(fresh, h.mean(), h.std())
        rang.append((z < alarm).any(axis=1).mean())
        naive.append((z < -1.645).any(axis=1).mean())
    assert 0.03 < np.mean(rang) < 0.075
    assert np.mean(naive) > 0.12  # what a plain "worst 5%" line would do


def test_ok_within_normal_range():
    assert fading.check(HISTORY, HISTORY[:100]).level == "ok"
