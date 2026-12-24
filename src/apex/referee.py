"""The second calculator: works out a strategy's trades and money again, separately.

This file deliberately shares nothing with the rest of APEX: no import of the strategies,
the backtester, the cost settings or even pandas. The rules are written out again from
their plain-English description, one day at a time, so a mistake in the main code is not
copied here. Keep it that way: do not "tidy" it by calling shared helpers.

Two checks:
  * ``replay``: signals, fills and daily value of the fund strategies from daily prices;
  * ``check_ledger``: a practice account's trades against a second source of prices as
    really traded, with dividends paid in.

A day is a dict: date, open, high, low, close.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

START_MONEY = 100_000.0


def fee(units: float, price: float) -> float:
    """US shares: half a cent a share but at most 0.02% of the trade, plus 0.02% for the
    gap between buying and selling prices and for slippage."""
    value = abs(units) * price
    return min(abs(units) * 0.005, value * 0.0002) + value * 0.0002


# ---------------------------------------------------------------------------- the rules
def bounce_days(days: list[dict], threshold: float, max_bars: int) -> list[bool]:
    """Dip-buyer: hold after a close in the bottom ``threshold`` of the day's range; let go
    after a close above the day before's high, or ``max_bars`` days in. A new dip on the day
    it lets go keeps it in and restarts the count."""
    held, since, out = False, 0, []
    for i, d in enumerate(days):
        if held:
            since += 1
            if since >= max_bars or (i > 0 and d["close"] > days[i - 1]["high"]):
                held = False
        if not held:
            span = d["high"] - d["low"]
            if span > 0 and (d["close"] - d["low"]) / span < threshold:
                held, since = True, 0
        out.append(held)
    return out


def trend_days(days: list[dict], sma: int) -> list[bool]:
    """Monthly trend rule: on the first trading day of each month, hold for the month if the
    close is above the average of the last ``sma`` closes."""
    held, out = False, []
    for i, d in enumerate(days):
        if i == 0 or str(d["date"])[:7] != str(days[i - 1]["date"])[:7]:
            held = i + 1 >= sma and d["close"] > math.fsum(
                x["close"] for x in days[i + 1 - sma:i + 1]) / sma
        out.append(held)
    return out


def holdings(key: str, days: list[dict], params: dict) -> list[bool]:
    if key in ("MR-IBS-BASKET-001", "MR-IBS-001"):
        return bounce_days(days, params["threshold"], params["max_bars"])
    if key == "TF-IVY-001":
        return trend_days(days, params["sma"])
    raise KeyError(key)


COVERED = ("MR-IBS-BASKET-001", "MR-IBS-001", "TF-IVY-001")


# ---------------------------------------------------------------------------- the money
@dataclass
class Replay:
    weights: list[dict[str, float]]  # wanted share of the account per market, per day
    value: list[float]  # account value at each close
    fills: list[tuple[str, str, float, float]]  # date, market, units, price


def replay(key: str, markets: dict[str, list[dict]], params: dict,
           start_money: float = START_MONEY) -> Replay:
    """Buy or sell at the next day's open after each change of mind. When any market
    changes, all of them are set back to their share of the last close's account value."""
    names = list(markets)
    n = len(markets[names[0]])
    for name in names:
        if [d["date"] for d in markets[name]] != [d["date"] for d in markets[names[0]]]:
            raise ValueError(f"{name}: its days differ from {names[0]}'s")
    share = params.get("gross", 1.0) / len(names)
    held = {m: holdings(key, markets[m], params) for m in names}
    weights = [{m: share if held[m][i] else 0.0 for m in names} for i in range(n)]

    cash, units = start_money, dict.fromkeys(names, 0.0)
    now = dict.fromkeys(names, 0.0)
    value, fills = [], []
    for i in range(n):
        if i > 0 and weights[i - 1] != now:
            now = weights[i - 1]
            worth = value[-1]
            for m in names:
                price = markets[m][i]["open"]
                want = math.floor(now[m] * worth / price)
                move = want - units[m]
                if move:
                    cash -= move * price + fee(move, price)
                    units[m] = want
                    fills.append((str(markets[m][i]["date"]), m, float(move), price))
        value.append(cash + math.fsum(units[m] * markets[m][i]["close"] for m in names))
    return Replay(weights, value, fills)


@dataclass
class Verdict:
    agrees: bool
    problems: list[str] = field(default_factory=list)
    checked: int = 0


def compare(second: Replay, value: list[float], fills: list[tuple[str, str, float, float]],
            tolerance: float = 0.01) -> Verdict:
    """APEX's own daily values and fills against the second calculator's, to the penny."""
    out: list[str] = []
    if len(value) != len(second.value):
        out.append(f"APEX has {len(value)} days, the second calculator {len(second.value)}")
    for i, (a, b) in enumerate(zip(value, second.value, strict=False)):
        if not abs(a - b) <= tolerance:
            out.append(f"day {i + 1}: APEX says {a:.2f}, the second calculator {b:.2f}")
            break
    key = lambda f: (str(f[0]), f[1], round(f[2], 6), round(f[3], 6))  # noqa: E731
    mine, theirs = {key(f) for f in second.fills}, {key(f) for f in fills}
    for label, extra in (("only APEX has", theirs - mine),
                         ("only the second calculator has", mine - theirs)):
        if extra:
            d, m, u, p = sorted(extra)[0]
            out.append(f"{label} {len(extra)} trade(s), first: {d} {m} {u:g} at {p:g}")
    return Verdict(not out, out, len(second.fills))


def check_ledger(start_money: float, fills: list[dict], real_open: dict[tuple[str, str], float],
                 dividends: dict[tuple[str, str], float], cash: float,
                 units: dict[str, float], paid: dict[tuple[str, str], float],
                 price_tolerance: float = 0.001) -> Verdict:
    """Audit an account's record against what really happened.

    ``fills``: date, market, units (minus = sold), price, fee, in time order. ``real_open``:
    (date, market) -> the price as traded that morning, from ANOTHER source, never adjusted
    for dividends. ``dividends``: (ex-date, market) -> cash per share. ``paid``: what the
    account says it was paid. ``cash`` and ``units`` are what the account claims to hold."""
    out: list[str] = []
    money, own = start_money, {}
    for f in fills:
        d, m = str(f["date"]), f["market"]
        real = real_open.get((d, m))
        if real is None:
            out.append(f"{d} {m}: no second price to check the trade against")
        elif abs(f["price"] / real - 1) > price_tolerance:
            out.append(f"{d} {m}: traded at {f['price']:.4f}, but it really opened at {real:.4f}")
        money -= f["units"] * f["price"] + f["fee"]
        own[m] = own.get(m, 0.0) + f["units"]
    for (d, m), each in sorted(dividends.items()):
        # whoever held at the close before the ex-date gets paid; a trade on the day doesn't count
        had = sum(f["units"] for f in fills if f["market"] == m and str(f["date"]) < d)
        due, got = had * each, paid.get((d, m), 0.0)
        if abs(due - got) > 0.01:
            out.append(f"{d} {m}: dividend due {due:.2f}, account was paid {got:.2f}")
    money += math.fsum(paid.values())
    if abs(money - cash) > 0.01:
        out.append(f"cash should be {money:.2f}, the account says {cash:.2f}")
    for m in sorted(set(own) | set(units)):
        if abs(own.get(m, 0.0) - units.get(m, 0.0)) > 1e-6:
            out.append(f"{m}: trades add up to {own.get(m, 0.0):g} units, "
                       f"the account says {units.get(m, 0.0):g}")
    return Verdict(not out, out, len(fills))
