"""Paper broker and portfolio: simulated fills only, same cost model as the backtester.

A market order accepted on bar t fills at the OPEN of the next bar it sees (latency >= 1
bar), exactly like the event-driven backtester. There is no code path to a real broker.

Where a bar says what actually traded (``raw_open``, see ``apex.marketdata.base``), orders
fill at that price rather than at the dividend-adjusted one, and dividends are paid into
cash for units held when the dividend goes ex.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from apex.backtest.engine import fill_cost
from apex.domain.market import InstrumentSpec
from apex.execution.orders import Order, OrderStatus


@dataclass
class Fill:
    client_order_id: str
    symbol: str
    qty: float
    price: float
    cost: float


@dataclass
class Portfolio:
    cash: float
    units: dict[str, float] = field(default_factory=dict)
    avg_cost: dict[str, float] = field(default_factory=dict)
    realised: float = 0.0
    consecutive_losses: int = 0
    trade_pnl: dict[str, float] = field(default_factory=dict)  # open round trip, net of costs

    def apply(self, f: Fill, spec: InstrumentSpec) -> None:
        m = spec.contract_multiplier
        cur = self.units.get(f.symbol, 0.0)
        new = cur + f.qty
        open_pnl = self.trade_pnl.get(f.symbol, 0.0) - f.cost
        if cur != 0 and (cur > 0) != (f.qty > 0):  # closing (part of) a position
            closed = min(abs(f.qty), abs(cur)) * (1 if cur > 0 else -1)
            pnl = closed * (f.price - self.avg_cost[f.symbol]) * m
            self.realised += pnl
            open_pnl += pnl
            if new == 0 or (new > 0) != (cur > 0):  # round trip finished: one trade
                self.consecutive_losses = self.consecutive_losses + 1 if open_pnl < 0 else 0
                open_pnl = 0.0
        if new == 0:
            self.trade_pnl.pop(f.symbol, None)
        else:
            self.trade_pnl[f.symbol] = open_pnl
        if new == 0:
            self.avg_cost.pop(f.symbol, None)
        elif cur == 0 or (cur > 0) != (new > 0):
            self.avg_cost[f.symbol] = f.price
        elif abs(new) > abs(cur):
            self.avg_cost[f.symbol] = (self.avg_cost[f.symbol] * cur + f.price * f.qty) / new
        self.units[f.symbol] = new
        self.cash -= f.qty * f.price * m + f.cost

    def dividend(self, symbol: str, per_share: float, spec: InstrumentSpec) -> float:
        """Pay (or, for a short, charge) a dividend on the units held. It counts towards the
        open trade's result, like a fill's price change. Returns the cash moved."""
        units = self.units.get(symbol, 0.0)
        if not units or not per_share:
            return 0.0
        amount = units * per_share * spec.contract_multiplier
        self.cash += amount
        self.trade_pnl[symbol] = self.trade_pnl.get(symbol, 0.0) + amount
        return amount

    def split(self, symbol: str, factor: float) -> float:
        """Apply a share split (``factor`` new shares per old) to a held position: more units
        at a proportionally lower average cost, same value. Returns the units added."""
        units = self.units.get(symbol, 0.0)
        if not units or not factor or factor == 1:
            return 0.0
        self.units[symbol] = units * factor
        self.avg_cost[symbol] = self.avg_cost[symbol] / factor
        return units * factor - units

    def equity(self, prices: dict[str, float], specs: dict[str, InstrumentSpec]) -> float:
        return self.cash + sum(u * prices[s] * specs[s].contract_multiplier
                               for s, u in self.units.items() if u)

    def notionals(self, prices: dict[str, float],
                  specs: dict[str, InstrumentSpec]) -> dict[str, float]:
        return {s: u * prices[s] * specs[s].contract_multiplier
                for s, u in self.units.items() if u}


class PaperBroker:
    simulated = True

    def __init__(self, specs: dict[str, InstrumentSpec], cost_multiplier: float = 1.0) -> None:
        self.specs = specs
        self.cost_multiplier = cost_multiplier
        self.working: dict[str, Order] = {}
        self.orders: dict[str, Order] = {}

    def submit(self, order: Order) -> Order:
        if order.client_order_id in self.orders:  # idempotent: return the existing order
            return self.orders[order.client_order_id]
        order.to(OrderStatus.SUBMITTED)
        order.to(OrderStatus.ACKNOWLEDGED)
        self.orders[order.client_order_id] = order
        self.working[order.client_order_id] = order
        return order

    def cancel(self, coid: str) -> None:
        o = self.working.pop(coid, None)
        if o:
            o.to(OrderStatus.CANCELLED, "cancelled")

    def split(self, symbol: str, factor: float) -> None:
        """A split took effect: working orders for the symbol are for split-adjusted units."""
        for o in self.working.values():
            if o.symbol == symbol:
                o.qty *= factor
                o.filled_qty *= factor

    def on_bar_open(self, symbol: str, open_price: float) -> list[Fill]:
        fills = []
        for coid, o in list(self.working.items()):
            if o.symbol != symbol:
                continue
            spec = self.specs[symbol]
            qty = o.qty - o.filled_qty
            cost = fill_cost(spec, qty, open_price, self.cost_multiplier)
            o.fill(qty, open_price)
            fills.append(Fill(coid, symbol, qty, open_price, cost))
            del self.working[coid]
        return fills
