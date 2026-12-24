"""Shadow league: decisions are written before the bell, never changed, and scored as written."""

import json
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from apex.league.run import (
    Entrant,
    last_finished_session,
    load_entrants,
    read_decisions,
    run,
    session_open,
)
from apex.marketdata.calendars import get_calendar

CAL = get_calendar("us_equity_rth")
DIP = Entrant("dip", "Dip-buyer", "test", "2026-12-24", "MR-IBS-BASKET-001", "1.0.0",
              {"threshold": 0.2, "max_bars": 5, "gross": 1.0}, ["SPY", "QQQ"])
ONE = Entrant("one", "Dip-buyer, one fund", "test", "2026-12-24", "MR-IBS-001", "0.1.0",
              {"threshold": 0.2, "max_bars": 5}, ["SPY"])


def prices(seed, start=date(2024, 1, 2), end=date(2027, 3, 31)):
    days = [d.date() for d in pd.date_range(start, end) if CAL.is_session_day(d.date())]
    rng, n = np.random.default_rng(seed), len(days)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, n)))
    open_ = np.concatenate([[close[0]], close[:-1]]) * np.exp(rng.normal(0, 0.003, n))
    return pd.DataFrame({"ts": pd.to_datetime(days, utc=True), "open": open_,
                         "high": np.maximum(open_, close) * 1.004,
                         "low": np.minimum(open_, close) * 0.996, "close": close,
                         "volume": 1.0})


FULL = {"SPY": prices(1), "QQQ": prices(2)}


def fetch_at(now):
    # like the provider: today's unfinished bar can be in there too
    return lambda s: FULL[s][FULL[s]["ts"] <= now].reset_index(drop=True)


def go(folder, now, entrants=(DIP, ONE), fetch=None):
    return run(folder, fetch or fetch_at(now), now, list(entrants))


def evenings(start, n):
    out, d = [], start
    while len(out) < n:
        if CAL.is_session_day(d):
            out.append(datetime(d.year, d.month, d.day, 22, 30, tzinfo=UTC))
        d += timedelta(days=1)
    return out


def test_last_finished_session_knows_early_closes_and_holidays():
    # 24 Dec 2026 closes at 13:00 New York (18:00 UTC); the 25th is a holiday
    assert last_finished_session(datetime(2026, 12, 24, 18, 30, tzinfo=UTC)) == date(2026, 12, 23)
    assert last_finished_session(datetime(2026, 12, 24, 19, 0, tzinfo=UTC)) == date(2026, 12, 24)
    assert last_finished_session(datetime(2026, 12, 27, 12, 0, tzinfo=UTC)) == date(2026, 12, 24)


def test_first_run_writes_decisions_and_claims_no_results(tmp_path):
    rep = go(tmp_path, evenings(date(2026, 12, 24), 1)[0])
    assert rep.written == 2 and not rep.problems
    assert [s["days"] for s in rep.standings] == [0, 0]
    assert all(s["second_calculator"] == "agrees" for s in rep.standings)
    assert "return" not in rep.standings[0]
    assert "Dip-buyer, one fund" in (tmp_path / "REPORT.md").read_text(encoding="utf-8")


def test_running_twice_never_changes_a_decision(tmp_path):
    now = evenings(date(2026, 12, 24), 1)[0]
    go(tmp_path, now)
    first = (tmp_path / "decisions.jsonl").read_text()
    assert go(tmp_path, now + timedelta(hours=5)).written == 0
    assert (tmp_path / "decisions.jsonl").read_text() == first


def test_daily_runs_score_like_a_backtest_of_the_same_days(tmp_path):
    from apex.league.run import _backtest, _cut, wanted

    runs = evenings(date(2026, 12, 24), 30)
    for now in runs:
        rep = go(tmp_path, now)
    s = rep.standings[0]
    assert s["days"] == 29 and s["decisions"] == 30
    frames = {k: v[v["ts"] <= runs[-1]].reset_index(drop=True) for k, v in FULL.items()}
    lo = len(frames["SPY"]) - 30
    want = wanted(DIP, frames).iloc[lo:]
    direct = _backtest(DIP, _cut(frames, lo), want).equity
    assert s["return"] == pytest.approx(direct.iloc[-1] / 100_000 - 1)
    assert s["decisions_changed_by_later_prices"] == 0
    assert s["fading"]["level"] != "too_early"


def test_a_missed_run_keeps_the_old_holdings_and_fills_nothing_in(tmp_path):
    runs = evenings(date(2026, 12, 24), 12)
    for now in runs[:3] + runs[8:]:
        rep = go(tmp_path, now)
    s = next(x for x in rep.standings if x["id"] == "one")
    assert s["decisions"] == 7 and s["days"] == 11
    logged = [d for d in read_decisions(tmp_path / "decisions.jsonl") if d["id"] == "one"]
    assert {d["day"] for d in logged} == {str(r.date()) for r in runs[:3] + runs[8:]}


def test_a_decision_written_after_the_bell_does_not_count_for_that_day(tmp_path):
    first, second = evenings(date(2026, 12, 24), 2)
    late = session_open(second.date()) + timedelta(minutes=1)
    rep = go(tmp_path, late)  # still the 24th's prices, but the 28th has already opened
    assert rep.written == 2
    assert go(tmp_path, second).standings[0]["days"] == 0


def test_revised_prices_are_noticed_but_the_written_decision_stands(tmp_path):
    a, b = evenings(date(2026, 12, 24), 2)
    go(tmp_path, a)
    path = tmp_path / "decisions.jsonl"
    rows = read_decisions(path)
    rows[1]["weights"] = {} if rows[1]["weights"] else {"SPY": 1.0}
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    s = go(tmp_path, b).standings[1]
    assert s["decisions_changed_by_later_prices"] == 1


def test_missing_or_stale_prices_are_reported_and_others_carry_on(tmp_path):
    now = evenings(date(2026, 12, 28), 1)[0]

    def fetch(s):
        if s == "QQQ":  # yesterday's prices only
            return FULL[s][FULL[s]["ts"] < pd.Timestamp("2026-12-28", tz="UTC")]
        return fetch_at(now)(s)

    rep = go(tmp_path, now, fetch=fetch)
    assert rep.ok and rep.written == 1
    assert any("QQQ" in p for p in rep.problems) and "error" in rep.standings[0]


def test_a_changed_strategy_version_stops_that_entrant(tmp_path):
    old = Entrant(**{**DIP.__dict__, "version": "0.9.0"})
    rep = go(tmp_path, evenings(date(2026, 12, 24), 1)[0], entrants=(old, ONE))
    assert "frozen on 0.9.0" in rep.standings[0]["error"] and rep.written == 1


def test_no_prices_are_kept(tmp_path):
    now = evenings(date(2026, 12, 24), 1)[0]
    go(tmp_path, now)
    text = "".join(p.read_text(encoding="utf-8") for p in tmp_path.iterdir())
    last = fetch_at(now)("SPY").iloc[-1]
    assert str(last["close"]) not in text and f"{last['close']:.4f}" not in text


def test_the_real_entrants_are_frozen_on_current_versions():
    from apex.league.run import _strategy

    for e in load_entrants():
        s = _strategy(e)
        assert set(e.params) == set(s.params(e.params)), e.id  # every setting pinned


def test_the_command_runs_end_to_end(tmp_path, monkeypatch, capsys):
    from apex import cli
    from apex.league import run as league

    monkeypatch.setattr(league, "load_entrants", lambda: [ONE])

    class Provider:
        def fetch_bars(self, spec, timeframe, start, end):
            assert start == league.HISTORY_START and end < datetime.now(UTC)
            return prices(1, date(2024, 1, 2), last_finished_session(datetime.now(UTC)))

    monkeypatch.setattr(cli, "make_provider", lambda *a, **k: Provider())
    assert cli.main(["league-run", "--data", str(tmp_path / "out")]) == 0
    out = capsys.readouterr().out
    assert "Dip-buyer, one fund" in out and "1 new decision(s) written down" in out
