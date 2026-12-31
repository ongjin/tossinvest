from __future__ import annotations

import contextlib
import re
import unicodedata
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from typing import Callable

from pytossinvest.money import to_decimal

from .amounts import MAX_ORDER_CHARS, add, product, subtract
from .config import IDEMPOTENCY_WINDOW_SEC, SEND_MARGIN_SEC, Settings
from .stores import TokenStore, SpendStore

_KST = ZoneInfo("Asia/Seoul")

HIGH_VALUE_THRESHOLD = Decimal("100000000")    # 1억 KRW: requires explicit confirm
MAX_ORDER_THRESHOLD = Decimal("3000000000")    # 30억 KRW: always rejected
HIGH_VALUE_THRESHOLD_USD = Decimal("100000")   # $100k: requires explicit confirm
MAX_ORDER_THRESHOLD_USD = Decimal("3000000")   # $3M: always rejected
_ORDER_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def order_currency(symbol: str, currency: str | None = None) -> str:
    """Use the quote currency when supplied, otherwise infer it from the symbol."""
    code = (currency or "").strip().upper()
    if code in ("KRW", "USD"):
        return code
    if code:
        raise GuardrailError("unsupported-currency", f"no order limits configured for {code}")
    first = symbol[:1]
    return "KRW" if first.isascii() and first.isdigit() else "USD"


def _is_positive_number(val: str) -> bool:
    """A finite value > 0. Unparseable strings, NaN and infinities are rejected here (as a
    guardrail the model can read) instead of escaping as decimal.InvalidOperation. Floats still
    raise TypeError from to_decimal: the float ban is a caller bug, not order input."""
    if isinstance(val, str) and (len(val) > MAX_ORDER_CHARS or not _ORDER_DECIMAL.fullmatch(val)):
        return False
    try:
        d = to_decimal(val)
    except InvalidOperation:
        return False
    return d.is_finite() and d > 0


def _canon_symbol(s: str) -> str:
    """Canonicalize a symbol for deny/allow matching: NFKC-fold, drop separator/control chars, uppercase."""
    s = unicodedata.normalize("NFKC", s)
    return "".join(ch for ch in s if unicodedata.category(ch)[0] not in ("Z", "C")).upper()


class GuardrailError(Exception):
    """An order rejected by a client-side safety guardrail (code-based)."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class ConfirmationError(GuardrailError):
    """A local confirmation check stopped this attempt before broker submission."""


def _store_errors() -> tuple:
    """What a store call raises when the backend is unreachable. redis-py has its own
    ConnectionError / TimeoutError that do not derive from the builtins; redis is an optional
    extra, so its base class is added only when installed."""
    errors = (ConnectionError, TimeoutError, OSError)
    try:
        from redis.exceptions import RedisError
    except ImportError:
        return errors
    return errors + (RedisError,)


_STORE_ERRORS = _store_errors()


def _guard_store(fn, *, error_type: type[GuardrailError] = GuardrailError):
    """Wrap a store I/O call: re-raise connection/timeout/OS errors as GuardrailError.

    Does NOT catch GuardrailError — guardrail rejections (invalid/expired tokens, daily
    limit, etc.) must propagate unchanged.
    """
    try:
        return fn()
    except _STORE_ERRORS as exc:
        raise error_type(
            "state-unavailable",
            f"order state store is unavailable: {exc}",
        ) from exc


ORDER_KIND = "order"
CONDITIONAL_KIND = "conditional"


class Attempt(Enum):
    """Where a place/modify call stands for its confirmation token."""

    FIRST = "first"  # nothing was sent for this token before, or what was sent was refused
    RETRY = "retry"  # an earlier call ended without a known outcome and its reservation was kept


@dataclass
class OrderSpec:
    symbol: str
    side: str
    order_type: str
    quantity: "str | None"
    price: "str | None"
    order_amount: "str | None"
    time_in_force: str
    confirm_high_value_order: bool
    notional: Decimal
    client_order_id: str
    currency: str
    modify_order_id: "str | None" = None
    prev_notional: "Decimal | None" = None
    kind: str = ORDER_KIND
    conditional: "dict | None" = None  # conditional.build_request() output (SDK kwargs sans symbol)


class SafetyManager:
    def __init__(
        self,
        config: Settings,
        *,
        now: Callable[[], float],
        today: Callable[[], date],
        gen_id: "Callable[[], str] | None" = None,
        token_store: TokenStore,
        spend_store: SpendStore,
    ):
        self._cfg = config
        self._now = now          # epoch seconds (token expiry; stored in redis, so not monotonic)
        self._today = today      # date (daily-cap reset)
        self._gen_id = gen_id or (lambda: uuid.uuid4().hex[:32])
        self.token_store = token_store
        self.spend_store = spend_store

    def build_spec(
        self,
        *,
        symbol: str,
        side: str,
        order_type: str,
        quantity: "str | None" = None,
        price: "str | None" = None,
        order_amount: "str | None" = None,
        time_in_force: str = "DAY",
        confirm_high_value_order: bool = False,
        ref_price: "str | None" = None,
        modify_order_id: "str | None" = None,
        currency: "str | None" = None,
    ) -> OrderSpec:
        for label, val in (("quantity", quantity), ("price", price), ("order_amount", order_amount)):
            if val is not None and not _is_positive_number(val):
                raise GuardrailError(
                    "invalid-order-value", f"{label} must be a positive number, got {val!r}"
                )
        if order_amount is not None and (price is not None or quantity is not None):
            raise GuardrailError(
                "invalid-order-params",
                "order_amount cannot be combined with price or quantity",
            )
        currency = order_currency(symbol, currency)
        if order_type == "MARKET" and price is not None:
            raise GuardrailError("invalid-order-params", "MARKET takes no price")
        if order_amount is not None:
            if order_type != "MARKET" or currency != "USD" or time_in_force != "DAY":
                raise GuardrailError("invalid-order-params", "order_amount requires US MARKET, DAY")
            notional = to_decimal(order_amount)
        elif order_type == "LIMIT" and price is not None and quantity is not None:
            notional = product(price, quantity)
        elif order_type == "MARKET" and quantity is not None and ref_price is not None:
            if to_decimal(ref_price) <= 0:
                raise GuardrailError("invalid-order-value", "MARKET needs a positive reference price")
            notional = product(ref_price, quantity)
        else:
            raise GuardrailError(
                "insufficient-order-params",
                "need price+quantity, order_amount, or quantity+ref_price",
            )
        return OrderSpec(
            symbol=symbol, side=side, order_type=order_type, quantity=quantity,
            price=price, order_amount=order_amount, time_in_force=time_in_force,
            confirm_high_value_order=confirm_high_value_order, notional=notional,
            client_order_id=self._gen_id(), currency=currency,
            modify_order_id=modify_order_id,
        )

    def build_conditional_spec(self, *, symbol: str, request: dict, notional: Decimal,
                               confirm_high_value_order: bool, currency: "str | None",
                               modify_id: "str | None" = None) -> OrderSpec:
        """Spec for a conditional order; request comes from conditional.build_request()."""
        return OrderSpec(
            symbol=symbol, side=request["first"]["orderSide"], order_type=request["order_type"],
            quantity=request["quantity"], price=None, order_amount=None, time_in_force="DAY",
            confirm_high_value_order=confirm_high_value_order, notional=notional,
            client_order_id=self._gen_id(),
            currency=order_currency(symbol, currency),
            modify_order_id=modify_id, kind=CONDITIONAL_KIND, conditional=request,
        )

    def _daily_cap(self, currency: str) -> Decimal:
        cfg = self._cfg
        return to_decimal(cfg.daily_order_limit_usd if currency == "USD" else cfg.daily_order_limit)

    def spend_delta(self, spec: OrderSpec) -> Decimal:
        """What reserve / release move on today's counter. A modify counts only its increase.
        Like a cancel, making an order smaller refunds nothing: the order may never have been
        counted here (placed in the app, or a conditional order from an earlier day), and a
        refund for it would free budget for new orders past the cap."""
        if spec.prev_notional is None:
            return spec.notional
        return max(Decimal("0"), subtract(spec.notional, spec.prev_notional))

    def check_symbol(self, symbol: str) -> None:
        """Deny / allow lists. Also guards cancels: a conditional order may be a stop-loss."""
        cfg = self._cfg
        sym = _canon_symbol(symbol)
        if cfg.deny_symbols and sym in {_canon_symbol(s) for s in cfg.deny_symbols}:
            raise GuardrailError("symbol-denied", f"{symbol} is in the deny list")
        if cfg.allow_symbols and sym not in {_canon_symbol(s) for s in cfg.allow_symbols}:
            raise GuardrailError("symbol-not-allowed", f"{symbol} is not in the allow list")

    def check_guardrails(
        self, spec: OrderSpec, *, is_market_open: bool, enforce_hours: bool,
        check_daily: bool = True, prev_notional: "Decimal | None" = None,
        attempt: Attempt = Attempt.FIRST,
    ) -> None:
        cfg = self._cfg
        if spec.currency == "USD":
            high_value = HIGH_VALUE_THRESHOLD_USD
            hard_ceiling = MAX_ORDER_THRESHOLD_USD
            per_order_cap = to_decimal(cfg.max_order_amount_usd)
            daily_cap = to_decimal(cfg.daily_order_limit_usd)
        elif spec.currency == "KRW":
            high_value = HIGH_VALUE_THRESHOLD
            hard_ceiling = MAX_ORDER_THRESHOLD
            per_order_cap = to_decimal(cfg.max_order_amount)
            daily_cap = to_decimal(cfg.daily_order_limit)
        else:
            raise GuardrailError("unsupported-currency", f"no order limits configured for {spec.currency}")
        self.check_symbol(spec.symbol)
        if spec.notional <= 0:
            raise GuardrailError("invalid-order-value", "order notional must be positive")
        if spec.notional >= hard_ceiling:
            raise GuardrailError(
                "max-order-exceeded",
                f"notional {spec.notional} {spec.currency} reaches the hard {hard_ceiling} ceiling",
            )
        if spec.notional >= high_value and not spec.confirm_high_value_order:
            raise GuardrailError(
                "confirm-high-value-required",
                f"orders >= {high_value} {spec.currency} require confirm_high_value_order=true",
            )
        if spec.notional > per_order_cap:
            raise GuardrailError(
                "order-amount-cap",
                f"notional {spec.notional} {spec.currency} exceeds per-order cap {per_order_cap}",
            )
        if check_daily:
            day = self._today().isoformat()
            increment = spec.notional
            if attempt is Attempt.RETRY:
                increment = Decimal("0")  # the previous uncertain call already reserved this delta
            elif prev_notional is not None:
                increment = max(Decimal("0"), subtract(spec.notional, prev_notional))
            current = _guard_store(lambda: self.spend_store.current(day, spec.currency))
            if add(current, increment) > daily_cap:
                raise GuardrailError(
                    "daily-limit",
                    f"this order would push today's {spec.currency} total over the cap",
                )
        if enforce_hours and not is_market_open:
            raise GuardrailError(
                "market-closed",
                "market is closed (set enforce_market_hours=false to override)",
            )

    def spend_day(self) -> str:
        return self._today().isoformat()

    def attempt(self, spec: OrderSpec, *, day: str | None = None) -> Attempt:
        """Read before reserve(): a reservation already held for this clientOrderId means an
        earlier call may have executed."""
        day = day or self.spend_day()
        held = _guard_store(lambda: self.spend_store.reserved(day, spec.client_order_id))
        return Attempt.RETRY if held else Attempt.FIRST

    def reserve(self, spec: OrderSpec, *, day: str | None = None) -> bool:
        day = day or self.spend_day()
        return _guard_store(lambda: self.spend_store.reserve(
            day, spec.currency, self.spend_delta(spec), self._daily_cap(spec.currency),
            spec.client_order_id,
        ))

    def release(self, spec: OrderSpec, *, day: str | None = None) -> None:
        day = day or self.spend_day()
        _guard_store(lambda: self.spend_store.release(
            day, spec.currency, self.spend_delta(spec), spec.client_order_id,
        ))

    def issue_token(self, spec: OrderSpec) -> str:
        token = self._gen_id()
        now = self._now()
        _guard_store(lambda: self.token_store.put(
            token, spec, expires_at=now + self._cfg.confirmation_ttl_sec, issued_at=now,
        ))
        return token

    @contextlib.contextmanager
    def executing(self, token: str):
        """Hold a confirmation token for the length of one place/modify call. Calls that share
        a token share its reservation, so a second one arriving while the first is in flight
        is refused: a refusal it got from the broker would release the reservation the first
        still depends on."""
        if not _guard_store(lambda: self.token_store.claim(token)):
            raise GuardrailError(
                "confirmation-in-progress",
                "this confirmation_token is already being executed; wait for that call's result",
            )
        try:
            yield
        finally:
            try:
                self.token_store.unclaim(token)
            except _STORE_ERRORS:
                # The claim expires on its own. Raising here would turn an order that just
                # went through into an error the caller then retries with a fresh preview.
                pass

    def _confirmation(self, token: str) -> tuple[OrderSpec, float, float]:
        rec = _guard_store(lambda: self.token_store.get(token), error_type=ConfirmationError)
        if rec is None:
            raise ConfirmationError(
                "invalid-confirmation",
                "unknown or already-used confirmation_token. An earlier order may have succeeded. "
                "Check list_orders / list_conditional_orders before previewing again",
            )
        spec, expires_at, issued_at = rec
        now = self._now()
        if now >= expires_at:
            _guard_store(lambda: self.token_store.delete(token), error_type=ConfirmationError)
            raise ConfirmationError(
                "expired-confirmation",
                "confirmation_token expired; check list_orders / list_conditional_orders before previewing again",
            )
        delay = self._cfg.live_confirm_min_delay_sec
        if self._cfg.is_live and delay > 0 and now - issued_at < delay:
            raise ConfirmationError(
                "confirm-too-soon",
                f"live order must wait {delay}s after preview before placing",
            )
        return rec

    def consume(self, token: str) -> OrderSpec:
        return self._confirmation(token)[0]

    def update_estimate(self, token: str, spec: OrderSpec) -> None:
        """Keep a refreshed MARKET estimate under the original confirmation deadline.
        Only the executing owner may change it, before its first reservation."""
        _, expires_at, issued_at = self._confirmation(token)
        _guard_store(lambda: self.token_store.put(
            token, spec, expires_at=expires_at, issued_at=issued_at,
        ))

    def send_within(self, token: str) -> float:
        """Seconds left in which an order for this token may still be sent.

        Every attempt of a token re-uses one clientOrderId, and the broker deduplicates that
        id only for IDEMPOTENCY_WINDOW_SEC after it first sees it. A retry held up past that
        (rate-limit backoff inside the SDK) would be taken as a new order. The time is counted
        from the preview, which is never later than the first send, so every send stays
        inside the window."""
        # The calendar, quote or durable pre-send audit can take us past TTL.
        # An accepted send still has a separate deduplication deadline in the SDK.
        _, _, issued_at = self._confirmation(token)
        deadline = issued_at + IDEMPOTENCY_WINDOW_SEC - SEND_MARGIN_SEC
        return max(0.0, deadline - self._now())

    def commit(self, token: str) -> None:
        _guard_store(lambda: self.token_store.delete(token))

    def restore_spend(self, events: Iterable[dict]) -> None:
        """Rebuild today's per-currency spend from the audit log (UTC ts -> KST date).

        Every reservation still standing counts: one logged before its call ('reserved') and
        not given back since ('error' with reservation 'released'), plus what was 'placed' or
        'modified'. A call whose outcome is unknown, or that died before logging one, has only
        its 'reserved' line and so stays counted. Events for one clientOrderId count once."""
        today = self._today().isoformat()
        standing: dict[object, tuple[str, Decimal]] = {}
        for index, ev in enumerate(events):
            if not isinstance(ev, dict):
                continue
            decision = ev.get("decision")
            order_key = ev.get("clientOrderId")
            if not isinstance(order_key, str):
                # logs from before clientOrderId was recorded, or a damaged line: on its own
                order_key = ("event", index)
            # New logs identify the reservation day explicitly, including when
            # the broker answered after midnight. Legacy events only have ts.
            day = ev.get("spendDay")
            if day is not None and day != today:
                continue
            if decision == "error" and ev.get("reservation") == "released":
                standing.pop(order_key, None)
                continue
            if decision not in ("reserved", "placed", "modified"):
                continue
            notional = ev.get("notional")
            ts = ev.get("ts")
            if notional is None or ts is None:
                continue
            try:
                if day is None and datetime.fromisoformat(ts).astimezone(_KST).date().isoformat() != today:
                    continue
                amount = to_decimal(notional)
            except (ValueError, TypeError, InvalidOperation, OverflowError, OSError):
                continue
            currency = ev.get("currency", "KRW")
            if currency in ("KRW", "USD"):
                standing[order_key] = (currency, amount)

        for currency, amount in standing.values():
            self.spend_store.seed(today, currency, amount)
