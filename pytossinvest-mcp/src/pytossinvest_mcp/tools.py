from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime
from http import HTTPStatus
from typing import Any, Callable
from zoneinfo import ZoneInfo

import httpx
from pytossinvest.errors import OAuthError, SendDeadlineError, TossInvestError
from pytossinvest.money import to_decimal

from . import market_hours
from .amounts import product
from .audit import AuditLog, RedisAuditSink
from .config import Settings
from .paper import PaperBroker, PaperError, PaperOrder
from .safety import (
    CONDITIONAL_KIND, Attempt, ConfirmationError, GuardrailError, OrderSpec, SafetyManager, order_currency,
    _STORE_ERRORS, _guard_store,
)

_KST = ZoneInfo("Asia/Seoul")


@dataclass
class AppContext:
    config: Settings
    client: Any  # TossInvestClient or compatible
    paper: PaperBroker
    safety: SafetyManager
    audit: AuditLog | RedisAuditSink
    now_kst: Callable[[], datetime] = lambda: datetime.now(_KST)

    @property
    def use_paper(self) -> bool:
        return self.config.use_paper

    @property
    def is_live(self) -> bool:
        return self.config.is_live

    def require_write(self) -> None:
        # Keep the same boundary for callers using the Python functions directly.
        if not (self.use_paper or (self.is_live and self.config.allow_live)):
            raise GuardrailError("read-only", "orders are disabled in this mode")

    def preview(self, spec: OrderSpec, tool: str, **fields) -> str:
        self.require_write()
        is_open, enforce = _hours_for_spec(self, spec)
        self.safety.check_guardrails(spec, is_market_open=is_open, enforce_hours=enforce,
                                     prev_notional=spec.prev_notional)
        token = self.safety.issue_token(spec)
        decision = "previewed" if spec.modify_order_id is None else "modify_previewed"
        try:
            _guard_store(lambda: self.audit.record({
                "tool": tool, "mode": self.config.mode, "decision": decision, "kind": spec.kind,
                "symbol": spec.symbol, "side": spec.side, "currency": spec.currency,
                "notional": spec.notional, "clientOrderId": spec.client_order_id, **fields,
            }))
        except GuardrailError:
            with suppress(GuardrailError):
                self.safety.commit(token)  # discard the unreturned token
            raise
        return token

    def record_success(self, result: dict, event: dict) -> dict:
        try:
            self.audit.record({**event, "mode": self.config.mode})
        except _STORE_ERRORS as exc:
            return {**result, "warning": f"executed, but recording it failed: {exc}"}
        return result


def _paper_order_dict(o: PaperOrder) -> dict:
    return {
        "orderId": o.order_id,
        "symbol": o.symbol,
        "side": o.side,
        "orderType": o.order_type,
        "quantity": str(o.quantity),
        "price": str(o.price),
        "status": o.status,
        "clientOrderId": o.client_order_id,
    }


# --- market data (always the real client) ---

def get_quote(app: AppContext, symbols: list[str]) -> dict:
    prices = app.client.get_prices(symbols)
    out: dict = {
        "prices": [
            {"symbol": p.symbol, "lastPrice": str(p.last_price), "currency": p.currency}
            for p in prices
        ]
    }
    if len(symbols) == 1:
        out["orderbook"] = app.client.get_orderbook(symbols[0])
        out["trades"] = app.client.get_trades(symbols[0])
    return out


def get_candles(app: AppContext, symbol: str, interval: str,
                count: int = 100, before: str | None = None) -> dict:
    return app.client.get_candles(symbol, interval, count=count, before=before)


def get_stock_info(app: AppContext, symbols: list[str]) -> dict:
    return {"stocks": app.client.get_stocks(symbols)}


def get_market_info(app: AppContext, country: str = "KR",
                    base_currency: str | None = None,
                    quote_currency: str | None = None) -> dict:
    out: dict = {"calendar": app.client.get_market_calendar(country)}
    if base_currency and quote_currency:
        out["exchangeRate"] = app.client.get_exchange_rate(base_currency, quote_currency)
    return out


# --- account / order reads (paper-routed) ---

def get_accounts(app: AppContext) -> dict:
    if app.use_paper:
        return {"accounts": [{"accountNo": "PAPER", "accountSeq": 0, "accountType": "PAPER"}]}
    return {"accounts": [a.model_dump(by_alias=True) for a in app.client.get_accounts()]}


def get_holdings(app: AppContext, symbol: str | None = None) -> dict:
    if app.use_paper:
        return app.paper.holdings(symbol)
    return app.client.get_holdings(symbol)


BUYING_POWER_CURRENCIES = ("KRW", "USD")


def _buying_power_item(app: AppContext, currency: str) -> dict:
    bp = app.client.get_buying_power(currency)
    return {"currency": bp.currency, "cashBuyingPower": str(bp.cash_buying_power)}


def get_buying_power(app: AppContext, currency: str | None = None) -> dict:
    currencies = (currency,) if currency else BUYING_POWER_CURRENCIES
    if app.use_paper:
        cash = app.paper.balances().cash
        return {"buyingPower": [
            {"currency": c, "cashBuyingPower": str(cash.get(c, "0"))} for c in currencies
        ]}
    return {"buyingPower": [_buying_power_item(app, c) for c in currencies]}


def list_orders(app: AppContext, status: str = "OPEN", symbol: str | None = None,
                cursor: str | None = None) -> dict:
    if app.use_paper:
        if status == "OPEN":  # the paper broker fills every order immediately
            return {"orders": [], "hasNext": False}
        items = [_paper_order_dict(o) for o in app.paper.list_orders()
                 if symbol is None or o.symbol == symbol]
        return {"orders": items, "hasNext": False}
    return app.client.list_orders(status=status, symbol=symbol, cursor=cursor)


def get_order(app: AppContext, order_id: str) -> dict:
    if app.use_paper:
        o = app.paper.get_order(order_id)
        if o is None:
            raise ValueError(f"paper order not found: {order_id}")
        return _paper_order_dict(o)
    return app.client.get_order(order_id)


# --- write tools (readiness, preview -> place, modify/cancel) ---

# 4xx codes that do not settle whether this clientOrderId executed:
# - request-in-progress: the same clientOrderId is still being processed (an attempt that timed
#   out here, typically) and may yet go through;
# - duplicate-conditional-order: a same-token retry can meet this when the first, timed-out
#   attempt did register, since Toss may check "one OCO/OTO per symbol" before echoing the
#   idempotent result.
_UNSETTLED_CODES = frozenset({"request-in-progress", "duplicate-conditional-order"})


def _is_rejection(app: AppContext, e: Exception, attempt: Attempt) -> bool:
    """True when a failed place/modify certainly did not execute, so its reservation can go.

    Once an earlier attempt of the token has ended without a known outcome, no later refusal
    releases the reservation: a 401 or 429 never reached order handling, and "already filled"
    on a re-sent modify does not undo the first one. Only a retry that succeeds settles it.

    A paper fill is local, so a first attempt that fails did not fill, unless the paper store
    itself failed: with the state in redis the fill may have been saved before the error.

    Once sent, only a Toss 4xx is certain: a timeout, dropped connection or 5xx may have filled, so
    the reservation stays (a retry with the same token reuses it via the clientOrderId dedup
    key, a fresh preview counts on top of it)."""
    if attempt is Attempt.RETRY:
        return False
    if app.use_paper:
        return not isinstance(e, _STORE_ERRORS)
    if isinstance(e, (SendDeadlineError, ConfirmationError, OAuthError)):
        # OAuthError is specific to token issuance. The order was never sent,
        # or the SDK was refreshing after an explicit 401 refusing that send.
        return True
    if not isinstance(e, TossInvestError) or e.code in _UNSETTLED_CODES:
        return False
    # Only a 4xx is a refusal. The SDK also raises for a 200 it could not read, and a 200
    # means the broker took the order.
    status = e.http_status
    return status is not None and HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR


@dataclass(frozen=True)
class _Reservation:
    day: str
    attempt: Attempt
    spec: OrderSpec
    fill_price: str | None


def _reserve(app: AppContext, tool: str, spec: OrderSpec, token: str) -> _Reservation:
    """Count spec's charge, then log it, before anything is sent. The log line is what a
    restart restores the reservation from (memory backend), so it comes first: a call whose
    outcome never gets logged, because it is unknown or the process died, still counts."""
    candidate, fill_price = _execution_quote(app, spec)
    is_open, enforce = _hours_for_spec(app, spec)
    day = app.safety.spend_day()
    attempt = app.safety.attempt(spec, day=day)
    app.safety.check_guardrails(
        candidate, is_market_open=is_open, enforce_hours=enforce,
        check_daily=spec.modify_order_id is not None, prev_notional=spec.prev_notional, attempt=attempt,
    )
    if candidate.notional != spec.notional:
        if attempt is Attempt.FIRST:
            # A timeout must leave a retry with the exact same reservation.
            app.safety.update_estimate(token, candidate)
            spec = candidate
        elif candidate.notional > spec.notional:
            raise GuardrailError(
                "market-price-changed",
                "an earlier attempt may have filled and the new estimate exceeds its reservation; "
                "check list_orders before previewing again",
            )
    if not app.safety.reserve(spec, day=day):
        raise GuardrailError("daily-limit", "this order would push today's total over the cap")
    held = _Reservation(day, attempt, spec, fill_price)
    try:
        _guard_store(lambda: app.audit.record({
            "tool": tool, "mode": app.config.mode, "decision": "reserved", "spendDay": day,
            "clientOrderId": spec.client_order_id, "currency": spec.currency,
            "notional": app.safety.spend_delta(spec),
        }), error_type=ConfirmationError)
    except ConfirmationError as exc:
        # The line may already be visible if fsync failed. A restart needs
        # the release just as much as the in-memory counter does.
        _settle_failure(app, held, exc, {"tool": tool})
        raise
    return held


def _settle_failure(app: AppContext, held: _Reservation, e: Exception, event: dict) -> None:
    """Release the reservation only for a certain rejection, and log the failure. Both steps
    are best effort: the caller re-raises the real error, which a store failure here must not
    replace. A reservation that could not be released simply stays counted."""
    spec = held.spec
    reservation = "kept"
    if _is_rejection(app, e, held.attempt):
        try:
            app.safety.release(spec, day=held.day)
            reservation = "released"
        except GuardrailError:
            pass
    try:
        app.audit.record({**event, "mode": app.config.mode, "decision": "error", "spendDay": held.day,
                          "error": getattr(e, "code", type(e).__name__),
                          "clientOrderId": spec.client_order_id, "reservation": reservation})
    except _STORE_ERRORS:
        pass


# What the model reads when an order was not sent because its send deadline had passed. Its
# reflex is a fresh preview, which is a second order if an earlier attempt went through.
_TOO_LATE_TO_SEND = (
    "not sent: too late to send this order under its confirmation (the broker deduplicates a "
    "re-sent order for 10 minutes only). An earlier attempt may have gone through: check "
    "list_orders / list_conditional_orders before previewing again"
)


def _settle_success(app: AppContext, confirmation_token: str, result: dict, event: dict) -> dict:
    """The broker call went through. A bookkeeping failure from here on must not surface as
    an error: the caller would answer it with a new preview and a second order. The charge is
    already counted and logged, so the daily limit loses nothing."""
    try:
        app.safety.commit(confirmation_token)
    except GuardrailError as e:
        return {**result, "warning": f"executed, but recording it failed: {e}"}
    return app.record_success(result, event)


def _country_for_order(symbol: str, currency: "str | None") -> str:
    """Market country for the hours gate. Authoritative currency wins; else symbol shape."""
    return "US" if order_currency(symbol, currency) == "USD" else "KR"


def _market_gate(app: AppContext, symbol: str,
                 currency: "str | None" = None) -> "tuple[bool, bool]":
    """Return (is_market_open, enforce_hours). Hours are enforced only in live mode."""
    enforce = app.config.enforce_market_hours and app.is_live
    if not enforce:
        return True, False
    country = _country_for_order(symbol, currency)
    cal = app.client.get_market_calendar(country)
    return market_hours.is_market_open(cal, app.now_kst(), country), True


def _hours_for_spec(app: AppContext, spec: OrderSpec) -> tuple[bool, bool]:
    if spec.kind == CONDITIONAL_KIND:
        return True, False  # a registration is allowed at any hour
    return _market_gate(app, spec.symbol, spec.currency)


def _execution_quote(app: AppContext, spec: OrderSpec) -> tuple[OrderSpec, str | None]:
    if spec.kind == CONDITIONAL_KIND or spec.order_type != "MARKET":
        return spec, spec.price
    if app.is_live and spec.order_amount is not None:
        return spec, None  # the broker calculates the quantity for a fixed dollar amount

    last, currency = _price_and_currency(app, spec.symbol)
    if last is None or to_decimal(last) <= 0:
        if app.use_paper:
            raise PaperError(f"no reference price available for MARKET fill of {spec.symbol}; retry")
        raise GuardrailError("quote-unavailable", "MARKET needs a positive current quote")
    if currency and order_currency(spec.symbol, currency) != spec.currency:
        raise GuardrailError("quote-mismatch", "quote currency changed since preview")
    if spec.quantity is not None:
        spec = replace(spec, notional=product(last, spec.quantity))
    return spec, last


def _price_and_currency(app: AppContext, symbol: str) -> "tuple[str | None, str | None]":
    """One get_prices call -> (last_price, currency). Tolerates failure for graceful fallback."""
    try:
        prices = app.client.get_prices([symbol])
    except (TossInvestError, httpx.HTTPError, OSError, RuntimeError):
        return None, None
    if not prices:
        return None, None
    p = prices[0]
    if len(prices) != 1 or p.symbol.strip().upper() != symbol.strip().upper():
        raise GuardrailError("quote-mismatch", "quote did not match the requested symbol")
    last = str(p.last_price) if p.last_price is not None else None
    cur = (p.currency or "").strip() or None
    return last, cur


def get_order_readiness(app: AppContext, symbol: str, side: str = "BUY",
                        currency: str | None = None) -> dict:
    offline_paper = app.use_paper and not (app.config.client_id and app.config.client_secret)
    if currency is None and not offline_paper:
        _, currency = _price_and_currency(app, symbol)
    currency = order_currency(symbol, currency)
    if app.use_paper:
        state = app.paper.balances()
        position = state.positions.get(symbol)
        return {
            "currency": currency,
            "buyingPower": str(state.cash.get(currency, "0")),
            "sellableQuantity": str(position.quantity) if position else "0",
            "commissions": [],
        }
    bp = app.client.get_buying_power(currency)
    return {
        "buyingPower": {"currency": bp.currency, "cashBuyingPower": str(bp.cash_buying_power)},
        "sellableQuantity": app.client.get_sellable_quantity(symbol),
        "commissions": app.client.get_commissions(),
    }


def preview_order(app: AppContext, *, symbol: str, side: str, order_type: str,
                  quantity: "str | None" = None, price: "str | None" = None,
                  order_amount: "str | None" = None, time_in_force: str = "DAY",
                  confirm_high_value_order: bool = False) -> dict:
    app.require_write()
    last, currency = _price_and_currency(app, symbol)
    ref = last if (order_type == "MARKET" and order_amount is None) else None
    spec = app.safety.build_spec(
        symbol=symbol, side=side, order_type=order_type, quantity=quantity, price=price,
        order_amount=order_amount, time_in_force=time_in_force,
        confirm_high_value_order=confirm_high_value_order, ref_price=ref, currency=currency,
    )
    token = app.preview(spec, "preview_order")
    return {
        "confirmationToken": token,
        "clientOrderId": spec.client_order_id,
        "symbol": symbol,
        "side": side,
        "orderType": order_type,
        "estimatedNotional": str(spec.notional),
        "expiresInSec": app.config.confirmation_ttl_sec,
        "mode": app.config.mode,
    }


def place_order(app: AppContext, *, confirmation_token: str) -> dict:
    app.require_write()
    with app.safety.executing(confirmation_token):  # one call per token at a time
        return _place_order(app, confirmation_token)


def _place_order(app: AppContext, confirmation_token: str) -> dict:
    spec = app.safety.consume(confirmation_token)  # validates exists + not expired
    if spec.modify_order_id is not None:  # it reserves only a delta; placing with it dodges the cap
        raise GuardrailError("wrong-token", "this token is from a modify preview; use modify_order")
    held = _reserve(app, "place_order", spec, confirmation_token)
    spec = held.spec
    try:
        send_within = app.safety.send_within(confirmation_token)
        if spec.kind == CONDITIONAL_KIND:
            from .conditional import execute_place
            result = execute_place(app, spec, send_within)
        elif app.use_paper:
            order = app.paper.place(
                symbol=spec.symbol, side=spec.side, order_type=spec.order_type,
                fill_price=held.fill_price, quantity=spec.quantity, currency=spec.currency,
                order_amount=spec.order_amount,
                client_order_id=spec.client_order_id,
            )
            result = _paper_order_dict(order)
        else:
            resp = app.client.place_order(
                symbol=spec.symbol, side=spec.side, order_type=spec.order_type,
                quantity=spec.quantity, price=spec.price, order_amount=spec.order_amount,
                time_in_force=spec.time_in_force, client_order_id=spec.client_order_id,
                confirm_high_value_order=spec.confirm_high_value_order,
                send_within=send_within,
            )
            result = {"orderId": resp.order_id, "clientOrderId": resp.client_order_id}
    except Exception as e:
        _settle_failure(app, held, e, {"tool": "place_order"})
        if isinstance(e, SendDeadlineError):
            raise GuardrailError("send-deadline-exceeded", _TOO_LATE_TO_SEND) from e
        raise  # token NOT committed -> idempotent retry reuses same clientOrderId

    return _settle_success(app, confirmation_token, result, {
        "tool": "place_order", "decision": "placed", "kind": spec.kind, "spendDay": held.day,
        "result": result, "clientOrderId": spec.client_order_id,
        "currency": spec.currency, "notional": spec.notional,
    })


def preview_modify(app: AppContext, order_id: str, *, order_type: str,
                   price: "str | None" = None, quantity: "str | None" = None,
                   confirm_high_value_order: bool = False) -> dict:
    app.require_write()
    if app.use_paper:
        raise PaperError("paper mode fills orders immediately; modify is live-only")
    original = app.client.get_order(order_id)
    symbol = original.get("symbol")
    side = original.get("side")
    merged_price = original.get("price") if order_type == "LIMIT" and price is None else price
    merged_qty = quantity if quantity is not None else original.get("quantity")
    last, currency = _price_and_currency(app, symbol)
    currency = order_currency(symbol, currency or original.get("currency"))
    if currency == "USD" and quantity is not None:
        raise GuardrailError("invalid-order-params", "US orders do not support quantity changes")
    spec = app.safety.build_spec(
        symbol=symbol, side=side, order_type=order_type,
        quantity=merged_qty, price=merged_price, ref_price=last,
        confirm_high_value_order=confirm_high_value_order, modify_order_id=order_id,
        currency=currency,
    )
    orig_price = original.get("price")
    orig_qty = original.get("quantity")
    if orig_price is not None and orig_qty is not None:
        spec.prev_notional = product(orig_price, orig_qty)
    token = app.preview(spec, "preview_modify", orderId=order_id,
                        previousStatus=original.get("status"))
    return {
        "confirmationToken": token,
        "orderId": order_id,
        "symbol": symbol,
        "side": side,
        "orderType": order_type,
        "estimatedNotional": str(spec.notional),
        "expiresInSec": app.config.confirmation_ttl_sec,
        "mode": app.config.mode,
    }


def modify_order(app: AppContext, *, confirmation_token: str) -> dict:
    app.require_write()
    if app.use_paper:
        raise PaperError("paper mode fills orders immediately; modify is live-only")
    with app.safety.executing(confirmation_token):  # one call per token at a time
        return _modify_order(app, confirmation_token)


def _modify_order(app: AppContext, confirmation_token: str) -> dict:
    spec = app.safety.consume(confirmation_token)  # validates exists + not expired
    if spec.modify_order_id is None:
        raise GuardrailError("wrong-token", "this token is from an order preview; use place_order")
    held = _reserve(app, "modify_order", spec, confirmation_token)
    spec = held.spec
    try:
        app.safety.consume(confirmation_token)  # recheck TTL after all pre-send I/O
        if spec.kind == CONDITIONAL_KIND:
            from .conditional import execute_modify
            result = execute_modify(app, spec)
        else:
            result = app.client.modify_order(
                spec.modify_order_id, order_type=spec.order_type,
                price=spec.price, quantity=spec.quantity if spec.currency == "KRW" else None,
                confirm_high_value_order=spec.confirm_high_value_order,
            )
    except Exception as e:
        _settle_failure(app, held, e,
                        {"tool": "modify_order", "orderId": spec.modify_order_id})
        raise

    return _settle_success(app, confirmation_token, result, {
        "tool": "modify_order", "decision": "modified", "kind": spec.kind, "spendDay": held.day,
        "orderId": spec.modify_order_id, "result": result,
        "clientOrderId": spec.client_order_id,
        "notional": app.safety.spend_delta(spec), "currency": spec.currency,
    })


def cancel_order(app: AppContext, order_id: str) -> dict:
    app.require_write()
    if app.use_paper:
        raise PaperError("paper mode fills orders immediately; cancel is live-only")
    previous = app.client.get_order(order_id)
    app.safety.check_symbol(previous["symbol"])
    result = app.client.cancel_order(order_id)
    return app.record_success(result, {
        "tool": "cancel_order", "decision": "canceled", "orderId": order_id,
        "previousStatus": previous.get("status"), "result": result,
    })
