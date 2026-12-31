from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal

from pytossinvest.money import to_decimal

from .amounts import add, subtract
from .config import IDEMPOTENCY_WINDOW_SEC
from .paper import Fill, PaperError, PaperState, Position, PaperOrder, _as_cash_dict
from .safety import CONDITIONAL_KIND, ORDER_KIND, OrderSpec, order_currency


def _spec_to_dict(spec: OrderSpec) -> dict:
    return {
        "symbol": spec.symbol,
        "side": spec.side,
        "order_type": spec.order_type,
        "quantity": spec.quantity,
        "price": spec.price,
        "order_amount": spec.order_amount,
        "time_in_force": spec.time_in_force,
        "confirm_high_value_order": spec.confirm_high_value_order,
        "notional": str(spec.notional),
        "client_order_id": spec.client_order_id,
        "currency": spec.currency,
        "modify_order_id": spec.modify_order_id,
        "prev_notional": None if spec.prev_notional is None else str(spec.prev_notional),
        "kind": spec.kind,
        "conditional": spec.conditional,
    }


def _spec_from_dict(d: dict) -> OrderSpec:
    return OrderSpec(
        symbol=d["symbol"],
        side=d["side"],
        order_type=d["order_type"],
        quantity=d["quantity"],
        price=d["price"],
        order_amount=d["order_amount"],
        time_in_force=d["time_in_force"],
        confirm_high_value_order=d["confirm_high_value_order"],
        notional=to_decimal(d["notional"]),
        client_order_id=d["client_order_id"],
        currency=d["currency"],
        modify_order_id=d["modify_order_id"],
        prev_notional=None if d["prev_notional"] is None else to_decimal(d["prev_notional"]),
        kind=d.get("kind", ORDER_KIND),
        conditional=d.get("conditional"),
    )


# Must outlive the longest possible attempt, or a second caller could execute the token while
# the first is still in flight. The SDK bounds one call at six sends (three 429 retries and
# two token re-issues), each with a gate wait, a token fetch and per-phase HTTP timeouts, plus
# the backoffs: about 14 minutes with the defaults, twice that when the account lookup runs
# first. The claim only outlives its call when an instance dies mid-attempt.
CLAIM_TTL_SEC = 3600


class RedisTokenStore:
    # Conditional tokens get their own key space: a pre-conditional build sharing this redis only
    # reads the ordinary prefix, and would otherwise run a conditional spec as a plain order.
    def __init__(self, client, *, prefix: str = "tok:", conditional_prefix: str = "ctok:",
                 claim_prefix: str = "claim:", grace_sec: int = IDEMPOTENCY_WINDOW_SEC,
                 scope: tuple | None = None):
        self._r = client
        self._scope = scope
        self._prefixes = {ORDER_KIND: prefix, CONDITIONAL_KIND: conditional_prefix}
        self._claim_prefix = claim_prefix
        self._grace = grace_sec  # physical TTL; code checks expires_at for logical expiry

    def _key(self, prefix: str, token: str) -> str:
        if self._scope is None:
            return prefix + token
        # An instance must never execute a paper preview on a live account. Keep
        # scoped keys outside older builds' namespaces and raw tokens out of Redis.
        value = json.dumps([*self._scope, token]).encode()
        return "v2:" + prefix + hashlib.sha256(value).hexdigest()

    def _keys(self, token: str) -> list[str]:
        return [self._key(p, token) for p in self._prefixes.values()]

    def put(self, token: str, spec: OrderSpec, *, expires_at: float, issued_at: float) -> None:
        payload = json.dumps({
            "spec": _spec_to_dict(spec),
            "expires_at": expires_at,
            "issued_at": issued_at,
        })
        self._r.set(self._key(self._prefixes[spec.kind], token), payload, ex=self._grace)

    def get(self, token: str):
        raw = next((v for v in self._r.mget(self._keys(token)) if v is not None), None)
        if raw is None:
            return None
        d = json.loads(raw)
        return _spec_from_dict(d["spec"]), d["expires_at"], d["issued_at"]

    def delete(self, token: str) -> None:
        self._r.delete(*self._keys(token))

    def claim(self, token: str) -> bool:
        return bool(self._r.set(self._key(self._claim_prefix, token), "1", nx=True, ex=CLAIM_TTL_SEC))

    def unclaim(self, token: str) -> None:
        self._r.delete(self._key(self._claim_prefix, token))


class RedisSpendStore:
    """Daily spend counters as Decimal strings. reserve and release are optimistic
    transactions (WATCH / MULTI): the amount is computed here in Decimal, and the write only
    lands if nothing touched the keys since they were read, else the whole step is retried.
    A lock with a TTL cannot give that guarantee: a holder that stalls past the TTL writes
    over whatever another instance reserved in the meantime."""

    def __init__(self, client, *, ttl_sec: int = 172800):
        self._r = client
        self._ttl = ttl_sec  # 2-day GC backstop; keys roll by day

    def _spend_key(self, day: str, currency: str) -> str:
        return f"spend:{day}:{currency}"

    def _reserved_key(self, day: str) -> str:
        return f"reserved:{day}"

    def reserve(self, day: str, currency: str, delta: Decimal, cap: Decimal, dedup_key: str) -> bool:
        spend_key, reserved_key = self._spend_key(day, currency), self._reserved_key(day)

        def step(pipe) -> bool:
            if pipe.sismember(reserved_key, dedup_key):
                return True
            cur = to_decimal(pipe.get(spend_key) or "0")
            total = add(cur, delta)
            if total > cap:
                return False
            # floored: a downsize of an order never counted here must not bank credit under the cap
            new = max(Decimal("0"), total)
            pipe.multi()
            pipe.set(spend_key, str(new), ex=self._ttl)
            pipe.sadd(reserved_key, dedup_key)
            pipe.expire(reserved_key, self._ttl)
            return True

        return self._r.transaction(step, spend_key, reserved_key, value_from_callable=True)

    def release(self, day: str, currency: str, delta: Decimal, dedup_key: str) -> None:
        spend_key, reserved_key = self._spend_key(day, currency), self._reserved_key(day)

        def step(pipe) -> None:
            if not pipe.sismember(reserved_key, dedup_key):
                return
            cur = to_decimal(pipe.get(spend_key) or "0")
            new = max(Decimal("0"), subtract(cur, delta))
            pipe.multi()
            pipe.srem(reserved_key, dedup_key)
            pipe.set(spend_key, str(new), ex=self._ttl)

        self._r.transaction(step, spend_key, reserved_key)

    def reserved(self, day: str, dedup_key: str) -> bool:
        return bool(self._r.sismember(self._reserved_key(day), dedup_key))

    def current(self, day: str, currency: str) -> Decimal:
        return to_decimal(self._r.get(self._spend_key(day, currency)) or "0")

    def seed(self, day: str, currency: str, amount: Decimal) -> None:
        # Redis counters survive restarts; re-seeding from audit would double-count. No-op.
        return None


def _order_dict(order: PaperOrder) -> dict:
    return {
        "order_id": order.order_id, "symbol": order.symbol, "side": order.side,
        "order_type": order.order_type, "quantity": str(order.quantity),
        "price": str(order.price), "status": order.status,
        "client_order_id": order.client_order_id,
    }


def _parse_order(row: dict) -> PaperOrder:
    return PaperOrder(
        order_id=row["order_id"], symbol=row["symbol"], side=row["side"],
        order_type=row["order_type"], quantity=to_decimal(row["quantity"]),
        price=to_decimal(row["price"]), status=row["status"],
        client_order_id=row.get("client_order_id"),
    )


def _paper_state_to_dict(state: PaperState) -> dict:
    return {
        "cash": {cur: str(amt) for cur, amt in state.cash.items()},
        "realized_pnl": {cur: str(amt) for cur, amt in state.realized_pnl.items()},
        "counter": state.counter,
        "positions": {
            s: {"quantity": str(p.quantity), "avg_price": str(p.avg_price),
                "currency": p.currency}
            for s, p in state.positions.items()
        },
        "orders": [_order_dict(order) for order in state.orders],
    }


def _paper_state_from_dict(d: dict) -> PaperState:
    raw_cash = d["cash"]
    cash = ({c: to_decimal(v) for c, v in raw_cash.items()} if isinstance(raw_cash, dict)
            else {"KRW": to_decimal(raw_cash)})  # legacy scalar -> KRW
    raw_pnl = d.get("realized_pnl", {})
    realized = ({c: to_decimal(v) for c, v in raw_pnl.items()} if isinstance(raw_pnl, dict)
                else {"KRW": to_decimal(raw_pnl)})
    positions = {}
    for s, p in d["positions"].items():
        cur = p.get("currency") or order_currency(s)
        positions[s] = Position(quantity=to_decimal(p["quantity"]),
                                avg_price=to_decimal(p["avg_price"]), currency=cur)
    return PaperState(
        cash=cash,
        realized_pnl=realized,
        counter=d["counter"],
        positions=positions,
        orders=[_parse_order(row) for row in d["orders"]],
    )


_STATE = "state"
_ORDER = "order:"
_CLIENT = "client:"


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


def _index_order(fields: dict, order: PaperOrder, sequence: int) -> None:
    key = _ORDER + order.order_id
    if key in fields:
        raise PaperError("duplicate paper order ID")
    # The hash field already contains the order ID. Keep the other immutable
    # fields in a fixed order so every fill needn't repeat the JSON property names.
    fields[key] = json.dumps([
        sequence, order.symbol, order.side, order.order_type, str(order.quantity),
        str(order.price), order.status, order.client_order_id,
    ], separators=(",", ":"))
    if order.client_order_id is not None:
        client = _CLIENT + order.client_order_id
        if client in fields:
            raise PaperError("duplicate paper client order ID")
        fields[client] = key


def _indexed_order(key: str, raw: str | bytes) -> tuple[int, PaperOrder]:
    sequence, symbol, side, order_type, qty, price, status, client_id = json.loads(raw)
    return sequence, PaperOrder(
        key.removeprefix(_ORDER), symbol, side, order_type, to_decimal(qty),
        to_decimal(price), status, client_id,
    )


class RedisPaperStore:
    """One watched hash. Only a history listing or format conversion loads every order."""

    def __init__(self, client, *, starting_cash, key: str = "paper"):
        self._r = client
        self._key = key
        self._starting = _as_cash_dict(starting_cash)

    def _read(self, client, *fields: str) -> dict:
        """Read a consistent hash snapshot. A legacy JSON string stays untouched on reads."""
        from redis.exceptions import ResponseError

        def read_hash():
            if not fields:
                return {_text(k): v for k, v in client.hgetall(self._key).items()}
            values = client.hmget(self._key, fields)
            return {k: v for k, v in zip(fields, values, strict=True) if v is not None}

        try:
            return read_hash()
        except ResponseError as exc:
            if "WRONGTYPE" not in str(exc):
                raise
        try:
            raw = client.get(self._key)
        except ResponseError as exc:
            if "WRONGTYPE" not in str(exc):
                raise
            return read_hash()  # another instance converted the string between the reads
        return {_STATE: raw} if raw is not None else {}

    def _state(self, fields: dict) -> tuple[PaperState, int, bool]:
        if not fields:
            return PaperState(cash=dict(self._starting), positions={}, orders=[],
                              realized_pnl={cur: Decimal("0") for cur in self._starting},
                              counter=0), 0, False
        if _STATE not in fields:
            raise PaperError("missing paper account state")
        data = json.loads(fields[_STATE])
        legacy = "order_count" not in data
        state = _paper_state_from_dict(data)
        count = len(state.orders) if legacy else data["order_count"]
        return state, count, legacy

    def _load(self, client, include_orders: bool) -> PaperState:
        fields = self._read(client) if include_orders else self._read(client, _STATE)
        state, count, legacy = self._state(fields)
        if not include_orders:
            state.orders = []
        elif not legacy:
            rows = [_indexed_order(k, v) for k, v in fields.items() if k.startswith(_ORDER)]
            if len(rows) != count:
                raise PaperError("incomplete paper order history")
            rows.sort(key=lambda row: row[0])
            state.orders = [order for _, order in rows]
        return state

    def load(self, *, include_orders: bool = True) -> PaperState:
        return self._load(self._r, include_orders)

    def get_order(self, order_id: str) -> PaperOrder | None:
        key = _ORDER + order_id
        fields = self._read(self._r, key)
        if _STATE in fields:  # legacy string
            state, _, _ = self._state(fields)
            return next((o for o in state.orders if o.order_id == order_id), None)
        return _indexed_order(key, fields[key])[1] if key in fields else None

    def fill(self, client_order_id: str | None, execute: Fill) -> PaperOrder:
        # WATCH retries the whole calculation if another worker wrote a fill.
        def step(pipe) -> PaperOrder | PaperError:
            client = _CLIENT + client_order_id if client_order_id is not None else None
            data = self._read(pipe, _STATE, client) if client else self._read(pipe, _STATE)
            if not data and pipe.exists(self._key):
                return PaperError("missing paper account state")
            state, count, legacy = self._state(data)
            if client and client in data:
                raw = pipe.hget(self._key, data[client])
                if raw is None:
                    return PaperError("missing indexed paper order")
                return _indexed_order(_text(data[client]), raw)[1]
            if legacy and client:
                for order in state.orders:
                    if order.client_order_id == client_order_id:
                        return order
            order = execute(state)
            fields = {}
            if legacy:
                for index, previous in enumerate(state.orders):
                    _index_order(fields, previous, index)
                state.orders = []
            elif pipe.hexists(self._key, _ORDER + order.order_id):
                # Let EXEC check WATCH first. A competing writer may have just
                # taken this ID, in which case the transaction must retry.
                return PaperError("duplicate paper order ID")
            _index_order(fields, order, count)
            fields[_STATE] = json.dumps({**_paper_state_to_dict(state), "order_count": count + 1})
            pipe.multi()
            if legacy:
                # Build before replacing. Never delete the old state to make room.
                staging = f"{self._key}:upgrade:{uuid.uuid4().hex}"
                pipe.hset(staging, mapping=fields)
                pipe.rename(staging, self._key)
            else:
                pipe.hset(self._key, mapping=fields)
            return order

        result = self._r.transaction(step, self._key, value_from_callable=True)
        if isinstance(result, PaperError):
            raise result
        return result

    def restore_legacy_format(self) -> None:
        """Run with writers stopped before rolling back to a JSON-only server."""
        def step(pipe):
            if not pipe.exists(self._key):
                return
            state = self._load(pipe, include_orders=True)
            pipe.multi()
            pipe.set(self._key, json.dumps(_paper_state_to_dict(state)))

        self._r.transaction(step, self._key)
