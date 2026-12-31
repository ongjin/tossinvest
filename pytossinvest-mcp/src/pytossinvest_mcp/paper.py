from __future__ import annotations

import threading
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Callable, Protocol

from pytossinvest.money import to_decimal

from .amounts import add, product, subtract


class PaperError(Exception):
    """Paper-broker rule violation (insufficient cash/quantity, bad side)."""


def _as_cash_dict(v) -> dict[str, Decimal]:
    """Normalize a starting-cash arg to {currency: Decimal}. A scalar -> {'KRW': scalar}."""
    if isinstance(v, dict):
        return {str(k): to_decimal(x) for k, x in v.items()}
    return {"KRW": to_decimal(v)}


@dataclass
class Position:
    quantity: Decimal
    avg_price: Decimal
    currency: str


@dataclass(frozen=True)
class PaperOrder:
    order_id: str
    symbol: str
    side: str
    order_type: str
    quantity: Decimal
    price: Decimal
    status: str
    client_order_id: "str | None" = None


@dataclass
class PaperState:
    cash: dict[str, Decimal]
    positions: dict[str, Position]
    orders: list[PaperOrder]
    realized_pnl: dict[str, Decimal]
    counter: int


Fill = Callable[[PaperState], PaperOrder]


class PaperStore(Protocol):
    def load(self, *, include_orders: bool = True) -> PaperState: ...
    def get_order(self, order_id: str) -> PaperOrder | None: ...
    def fill(self, client_order_id: str | None, execute: Fill) -> PaperOrder: ...


class MemoryPaperStore:
    def __init__(self, *, starting_cash: "str | int | Decimal | dict" = "10000000"):
        cash = _as_cash_dict(starting_cash)
        self._state = PaperState(
            cash=cash, positions={}, orders=[],
            realized_pnl={cur: Decimal("0") for cur in cash}, counter=0,
        )
        self._lock = threading.Lock()  # tools run in worker threads: fills must not interleave

        self._by_order_id: dict[str, PaperOrder] = {}
        self._by_client_id: dict[str, PaperOrder] = {}

    def _snapshot(self, include_orders: bool) -> PaperState:
        state = self._state
        return PaperState(
            cash=dict(state.cash),
            positions={symbol: replace(p) for symbol, p in state.positions.items()},
            orders=list(state.orders) if include_orders else [],
            realized_pnl=dict(state.realized_pnl),
            counter=state.counter,
        )

    def load(self, *, include_orders: bool = True) -> PaperState:
        with self._lock:
            return self._snapshot(include_orders)

    def get_order(self, order_id: str) -> PaperOrder | None:
        with self._lock:
            return self._by_order_id.get(order_id)

    def fill(self, client_order_id: str | None, execute: Fill) -> PaperOrder:
        with self._lock:
            if client_order_id is not None and client_order_id in self._by_client_id:
                return self._by_client_id[client_order_id]
            # History is append-only. Publish the new balances and append the
            # immutable order together, only after the calculation succeeds.
            state = self._snapshot(include_orders=False)
            order = execute(state)
            state.orders = self._state.orders
            state.orders.append(order)
            self._by_order_id[order.order_id] = order
            if client_order_id is not None:
                self._by_client_id[client_order_id] = order
            self._state = state
            return order


class PaperBroker:
    def __init__(self, store: PaperStore, *, next_id: "Callable[[], str] | None" = None):
        self._store = store
        self._next_id = next_id

    def _make_id(self, state: PaperState) -> str:
        if self._next_id is not None:
            return self._next_id()
        state.counter += 1
        return f"paper-{state.counter}"

    def balances(self) -> PaperState:
        return self._store.load(include_orders=False)

    def buying_power(self, currency: str) -> Decimal:
        return self.balances().cash.get(currency, Decimal("0"))

    def sellable_quantity(self, symbol: str) -> Decimal:
        pos = self.balances().positions.get(symbol)
        return pos.quantity if pos else Decimal("0")

    def place(
        self,
        *,
        symbol: str,
        side: str,
        order_type: str,
        fill_price: "str | int | Decimal",
        quantity: str | int | Decimal | None,
        order_amount: str | None = None,
        currency: str,
        client_order_id: "str | None" = None,
    ) -> PaperOrder:
        def execute(state: PaperState) -> PaperOrder:
            price = to_decimal(fill_price)
            if price <= 0 or (quantity is None) == (order_amount is None):
                raise PaperError("need a positive fill price and either quantity or amount")
            if order_amount is not None:
                # Division can repeat: multiplying the quotient back would change the cash.
                cost = to_decimal(order_amount)
                qty = cost / price
            else:
                qty = to_decimal(quantity)
                cost = product(price, qty)
            if qty <= 0:
                raise PaperError("fill quantity must be positive")
            if side == "BUY":
                have = state.cash.get(currency, Decimal("0"))
                if cost > have:
                    raise PaperError(f"insufficient {currency} cash: need {cost}, have {have}")
                state.cash[currency] = subtract(have, cost)
                pos = state.positions.get(symbol)
                if pos:
                    if pos.currency != currency:
                        raise PaperError("cannot combine positions in different currencies")
                    total = add(pos.quantity, qty)
                    pos.avg_price = (pos.avg_price * pos.quantity + cost) / total
                    pos.quantity = total
                else:
                    state.positions[symbol] = Position(
                        quantity=qty, avg_price=price, currency=currency)
            elif side == "SELL":
                pos = state.positions.get(symbol)
                if pos is None or pos.quantity < qty:
                    have = pos.quantity if pos else Decimal("0")
                    raise PaperError(f"insufficient quantity: need {qty}, have {have}")
                cur = pos.currency  # the position's currency is authoritative for the bucket
                state.realized_pnl[cur] = (
                    state.realized_pnl.get(cur, Decimal("0")) + (price - pos.avg_price) * qty)
                state.cash[cur] = add(state.cash.get(cur, Decimal("0")), cost)
                pos.quantity = subtract(pos.quantity, qty)
                if pos.quantity == 0:
                    del state.positions[symbol]
            else:
                raise PaperError(f"unknown side: {side}")

            return PaperOrder(
                order_id=self._make_id(state), symbol=symbol, side=side,
                order_type=order_type, quantity=qty, price=price, status="FILLED",
                client_order_id=client_order_id,
            )

        return self._store.fill(client_order_id, execute)

    def get_order(self, order_id: str) -> "PaperOrder | None":
        return self._store.get_order(order_id)

    def list_orders(self) -> list[PaperOrder]:
        return self._store.load().orders

    def holdings(self, symbol: str | None = None) -> dict:
        state = self.balances()
        return {
            "cash": {cur: str(amt) for cur, amt in state.cash.items()},
            "realizedPnl": {cur: str(amt) for cur, amt in state.realized_pnl.items()},
            "items": [
                {"symbol": s, "currency": p.currency, "quantity": str(p.quantity),
                 "averagePurchasePrice": str(p.avg_price)}
                for s, p in state.positions.items() if symbol is None or s == symbol
            ],
        }
