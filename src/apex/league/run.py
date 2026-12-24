"""One daily run of the shadow league (research only: pretend money, no orders, no accounts).

After each US close, every entrant's rules say what they want to hold. That decision is
written down with the time it was made, before the next opening bell, and is never changed.
Results are then worked out from the written decisions only: a decision counts from the
first opening bell after it was written. A missed run therefore means the old holdings stay
on, as they would have in real life; nothing is ever filled in afterwards.

Prices are used in memory and never written to the league's files (the data provider's
terms). Kept: ``decisions.jsonl`` (append-only), ``standings.json`` and ``REPORT.md``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from importlib.resources import files
from pathlib import Path

import numpy as np
import pandas as pd

from apex import referee
from apex.backtest import fading
from apex.backtest.benchmark import net_invested
from apex.backtest.portfolio import run_portfolio_backtest
from apex.domain.instruments import by_symbol
from apex.domain.market import Timeframe
from apex.marketdata.calendars import NY, get_calendar, nyse_early_closes
from apex.marketdata.validation import validate_bars
from apex.strategies.multi import MultiStrategy, align, all_multi_strategies
from apex.strategies.registry import all_strategies

HISTORY_START = datetime(2016, 1, 4, tzinfo=UTC)
WARM_UP = 252  # first days of history left out of "what is normal" (averages still filling)
SETTLE = timedelta(hours=1)  # wait after the close before a day's prices count as final
Fetch = Callable[[str], pd.DataFrame]


@dataclass(frozen=True)
class Entrant:
    id: str
    name: str
    why: str
    joined: str
    strategy: str
    version: str
    params: dict
    markets: list[str]
    retired: str | None = None


@dataclass
class RunReport:
    written: int = 0
    standings: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return any("error" not in s for s in self.standings)


def load_entrants(path: Path | None = None) -> list[Entrant]:
    raw = (path or files("apex.league") / "entrants.json").read_text(encoding="utf-8")
    out = [Entrant(**e) for e in json.loads(raw)["entrants"]]
    if len({e.id for e in out}) != len(out):
        raise ValueError("two league entrants share an id")
    return out


def session_open(d: date) -> datetime:
    return datetime.combine(d, time(9, 30), NY).astimezone(UTC)


def session_close(d: date) -> datetime:
    return datetime.combine(d, time(13) if d in nyse_early_closes(d.year) else time(16),
                            NY).astimezone(UTC)


def last_finished_session(now: datetime) -> date:
    cal, d = get_calendar("us_equity_rth"), now.astimezone(NY).date()
    while not (cal.is_session_day(d) and session_close(d) + SETTLE <= now):
        d -= timedelta(days=1)
    return d


def _strategy(e: Entrant):  # noqa: ANN202
    cls = {**all_strategies(), **all_multi_strategies()}[e.strategy]
    if cls.meta.version != e.version:
        raise ValueError(f"{e.strategy} is now version {cls.meta.version}; this entrant was "
                         f"frozen on {e.version}. Retire it and enter the new version")
    return cls()


def wanted(e: Entrant, frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """What the entrant's rules want to hold after each close: share of the account."""
    strat = _strategy(e)
    params = strat.params(e.params)
    if isinstance(strat, MultiStrategy):
        return strat.target_weights({s: f.copy() for s, f in frames.items()}, params)
    (sym, bars), = frames.items()
    return pd.DataFrame({sym: strat.target_position(bars.copy(), params)})


class _Replay(MultiStrategy):
    """Feeds ready-made weights to the backtester (one market is fine too)."""

    legs = None

    def __init__(self, like, weights: pd.DataFrame) -> None:  # noqa: ANN001
        self.meta, self._w = like, weights

    @classmethod
    def check_legs(cls, n: int) -> None:
        pass

    def params(self, overrides=None) -> dict:  # noqa: ANN001
        return {}

    def target_weights(self, bars, params):  # noqa: ANN001, ANN201
        return self._w


def _backtest(e: Entrant, frames: dict[str, pd.DataFrame], weights: pd.DataFrame):  # noqa: ANN202
    specs = by_symbol()
    return run_portfolio_backtest(
        frames, _Replay(_strategy(e).meta, weights.reset_index(drop=True)),
        {s: specs[s] for s in frames})


def _cut(frames: dict[str, pd.DataFrame], lo: int, hi: int | None = None
         ) -> dict[str, pd.DataFrame]:
    return {s: f.iloc[lo:hi].reset_index(drop=True) for s, f in frames.items()}


def _nonzero(row: pd.Series) -> dict[str, float]:
    return {str(s): round(float(v), 8) for s, v in row.items() if abs(v) > 1e-12}


def score(e: Entrant, frames: dict[str, pd.DataFrame], want: pd.DataFrame,
          decisions: list[dict]) -> dict:
    """Results since the first written decision, from written decisions only."""
    days = [ts.date() for ts in next(iter(frames.values()))["ts"]]
    made = sorted((datetime.fromisoformat(d["written_at"]), d["weights"]) for d in decisions)
    first = next((i for i, d in enumerate(days) if made and made[0][0] < session_open(d)), None)
    by_day = {str(d): _nonzero(want.iloc[i]) for i, d in enumerate(days)}
    revised = [d["day"] for d in decisions
               if d["day"] in by_day and not _same(by_day[d["day"]], d["weights"])]
    out = {"id": e.id, "name": e.name, "why": e.why, "joined": e.joined, "days": 0,
           "decisions": len(decisions), "decisions_changed_by_later_prices": len(revised),
           "holding_now": made[-1][1] if made else {}}
    past = len(days) if first is None else first
    hist = _backtest(e, _cut(frames, 0, past), want.iloc[:past]).equity.pct_change().iloc[WARM_UP:]
    live = pd.Series(dtype=float)
    if first is not None and first > 0:
        rows = []
        for i in range(first, len(days)):
            bell = session_open(days[i])
            rows.append(next(w for at, w in reversed(made) if at < bell))
        rows.append({})  # the last day's own decision is not used: its fill is still to come
        w = pd.DataFrame(rows, columns=list(frames)).fillna(0.0).astype(float)
        part = _cut(frames, first - 1)
        res = _backtest(e, part, w)
        live = res.equity.pct_change().iloc[1:]
        hold = np.mean([_held(f) for f in part.values()], axis=0)
        invested = float(net_invested(w.iloc[:-1]).mean())
        out |= {"days": len(live), "since": str(days[first]),
                "return": float(res.equity.iloc[-1] / res.config.initial_capital - 1),
                "worst_drop": float((res.equity / res.equity.cummax() - 1).min()),
                "invested": invested, "holding_return": float(np.prod(1 + hold) - 1),
                "same_money_return": float(np.prod(1 + invested * hold) - 1),
                "values": {str(t.date()): round(float(v), 2)
                           for t, v in res.equity.iloc[1:].items()}}
    out["fading"] = fading.check(hist, live).as_dict()
    return out


def _held(f: pd.DataFrame) -> np.ndarray:
    """Daily return of buying at the first forward open (row 1) and holding."""
    o, c = f["open"].to_numpy(float), f["close"].to_numpy(float)
    return np.concatenate([[c[1] / o[1] - 1], c[2:] / c[1:-1] - 1])


def _same(a: dict[str, float], b: dict[str, float]) -> bool:
    return all(abs(a.get(k, 0.0) - b.get(k, 0.0)) < 1e-6 for k in set(a) | set(b))


def second_opinion(e: Entrant, frames: dict[str, pd.DataFrame], want: pd.DataFrame
                   ) -> referee.Verdict | None:
    """APEX's trades and daily values over the whole history against the second calculator."""
    if e.strategy not in referee.COVERED:
        return None
    res = _backtest(e, frames, want)
    markets = {s: [{"date": str(ts.date()), "open": o, "high": h, "low": lo, "close": c}
                   for ts, o, h, lo, c in f[["ts", "open", "high", "low", "close"]]
                   .itertuples(index=False)] for s, f in frames.items()}
    fills = [(str(f.ts.date()), f.symbol, float(f.units), float(f.price))
             for f in res.fills.itertuples(index=False)]
    return referee.compare(referee.replay(e.strategy, markets, e.params),
                           res.equity.tolist(), fills)


def read_decisions(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def run(data: Path, fetch: Fetch, now: datetime, entrants: list[Entrant] | None = None
        ) -> RunReport:
    data.mkdir(parents=True, exist_ok=True)
    log = data / "decisions.jsonl"
    decisions, rep = read_decisions(log), RunReport()
    entrants = load_entrants() if entrants is None else entrants
    day, specs = last_finished_session(now), by_symbol()
    active = [e for e in entrants if not e.retired]
    bars: dict[str, pd.DataFrame] = {}
    for sym in sorted({m for e in active for m in e.markets}):
        try:
            df = validate_bars(fetch(sym), specs[sym], Timeframe.D1).clean
            df = df[df["ts"].dt.date <= day].reset_index(drop=True)
            if df.empty or df["ts"].iloc[-1].date() != day:
                raise ValueError(f"no price for {day} yet")
            bars[sym] = df
        except Exception as exc:  # noqa: BLE001 - one bad market must not stop the others
            rep.problems.append(f"{sym}: {type(exc).__name__}: {exc}")
    new = []
    for e in active:
        try:
            missing = [m for m in e.markets if m not in bars]
            if missing:
                raise ValueError(f"no prices for {', '.join(missing)}")
            frames = align({m: bars[m] for m in e.markets})
            want = wanted(e, frames)[e.markets]
            mine = [d for d in decisions if d["id"] == e.id]
            if str(day) not in {d["day"] for d in mine}:
                d = {"day": str(day), "id": e.id, "written_at": now.isoformat(),
                     "weights": _nonzero(want.iloc[-1])}
                new.append(d)
                mine.append(d)
            s = score(e, frames, want, mine)
            v = second_opinion(e, frames, want)
            s["second_calculator"] = ("not covered" if v is None else "agrees" if v.agrees
                                      else "DISAGREES: " + "; ".join(v.problems))
            if v is not None:
                s["trades_checked"] = v.checked
                if not v.agrees:
                    rep.problems.append(f"{e.id}: second calculator {s['second_calculator']}")
        except Exception as exc:  # noqa: BLE001 - report it and carry on with the rest
            rep.problems.append(f"{e.id}: {type(exc).__name__}: {exc}")
            s = {"id": e.id, "name": e.name, "error": str(exc)}
        rep.standings.append(s)
    with log.open("a", encoding="utf-8") as f:
        f.writelines(json.dumps(d, sort_keys=True) + "\n" for d in new)
    rep.written = len(new)
    (data / "standings.json").write_text(json.dumps(
        {"prices_to": str(day), "run_at": now.isoformat(), "code": os.getenv("GITHUB_SHA"),
         "simulated": True, "problems": rep.problems, "standings": rep.standings},
        indent=1) + "\n", encoding="utf-8")
    (data / "REPORT.md").write_text(to_markdown(rep, day, now), encoding="utf-8")
    return rep


_LIGHT = {"ok": "🟢 normal", "watch": "🟠 watch", "alarm": "🔴 fading", "too_early": "⚪ too early",
          "unknown": "⚪ not known"}


def _pc(x: float | None) -> str:
    return "" if x is None else f"{x:+.2%}"


def to_markdown(rep: RunReport, day: date, now: datetime) -> str:
    rows = sorted((s for s in rep.standings if "error" not in s),
                  key=lambda s: s.get("return", 0.0) - s.get("same_money_return", 0.0),
                  reverse=True)
    out = ["# APEX shadow league", "",
           f"Prices up to {day}, worked out {now:%Y-%m-%d %H:%M} UTC. Pretend money only.", "",
           "Each idea's rules were frozen on the day it joined, and each decision was written "
           "down before the market opened. Best first, by how far it beats simply holding the "
           "same funds with the same amount of money in the market.", "",
           "| Idea | Days | Result | Holding, same money | Worst drop | Fading alarm | "
           "Second calculator |", "| --- | ---: | ---: | ---: | ---: | --- | --- |"]
    for s in rows:
        second = s["second_calculator"]
        if second == "agrees":
            second = f"agrees ({s['trades_checked']:,} trades)"
        out.append(f"| {s['name']} | {s['days']} | {_pc(s.get('return'))} | "
                   f"{_pc(s.get('same_money_return'))} | {_pc(s.get('worst_drop'))} | "
                   f"{_LIGHT[s['fading']['level']]} | {second} |")
    out += ["", "A few weeks of results prove nothing either way. The fading alarm says nothing "
            f"before {fading.MIN_DAYS} days.", ""]
    if rep.problems:
        out += ["## Problems in this run", "", *(f"- {p}" for p in rep.problems), ""]
    return "\n".join(out)
