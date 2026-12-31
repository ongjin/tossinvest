from __future__ import annotations

import math
import random
import re
import threading
import time as _time
from datetime import datetime
from decimal import Decimal
from typing import Any, Callable
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from .auth import TokenCache, TokenManager
from .errors import error_from_response, SendDeadlineError, TossInvestError
from .models import Account, BuyingPower, OrderResponse, Price
from .money import decimal_to_str, to_decimal
from .ratelimit import TokenBucket, effective_rate, backoff_wait

__all__ = ["TossInvestClient"]

_KST = ZoneInfo("Asia/Seoul")

# Seed TPS per group: static documented defaults used until the server's
# X-RateLimit-* headers are seen, which then reconcile the bucket (header is the
# source of truth) and suppress peak-halving for that group. 429s are auto-retried
# (bounded); RateLimitError surfaces only once retries are exhausted.
_GROUP_RATES: dict[str, float] = {
    "ACCOUNT": 1,
    "ASSET": 5,
    "STOCK": 5,
    "MARKET_INFO": 3,
    "MARKET_DATA": 10,
    "MARKET_DATA_CHART": 5,
    "ORDER": 6,
    "ORDER_HISTORY": 5,
    "ORDER_INFO": 6,
    "CONDITIONAL_ORDER": 5,
    "CONDITIONAL_ORDER_HISTORY": 10,
    "STOCK_ALL": 1,
    "STOCK_TRADING_TREND": 10,
    "RANKING": 5,
    "MARKET_INDICATOR": 10,
    "MARKET_INDICATOR_CHART": 5,
}

# 401 codes where a fresh token fixes the call. token-revoked: the API keeps one live token
# per client, so another process issuing a token for the same client kills ours.
_REISSUE_TOKEN_CODES = frozenset({"expired-token", "token-revoked"})

# A re-issued token can be revoked again before the retry lands when another process on the
# same client id is issuing too, so one more round is allowed after a short random pause that
# lets the two fall out of step.
_MAX_TOKEN_REISSUES = 2
_REISSUE_JITTER_SEC = 0.5

# httpx drops an idle connection after 5s. Calls driven by an LLM or a person arrive further
# apart than that, so each one paid a new TCP+TLS handshake. The two pool caps restate httpx's
# client defaults: a bare httpx.Limits() would lift them to "unlimited".
_HTTP_LIMITS = httpx.Limits(
    max_connections=100, max_keepalive_connections=20, keepalive_expiry=60.0
)

# A caller-supplied path value is refused, not encoded, when it could change which endpoint
# is addressed. "." and ".." navigate the path and "" removes the segment. The characters
# would restructure the path if a server or proxy decoded them again ("/", "\\", "%"), start
# a query or fragment ("?", "#") or carry path parameters (";"): what the far side does with
# %2F is not something the client can know.
_UNSAFE_PATH_VALUES = frozenset({"", ".", ".."})
_PATH_STRUCTURE_CHARS = frozenset("/\\%?#;")


_OrderValue = str | Decimal | int
_MAX_ORDER_CHARS = 30  # OpenAPI decimal fields
_ORDER_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def _order_value(value: _OrderValue) -> str:
    if isinstance(value, str) and len(value) > _MAX_ORDER_CHARS:
        raise ValueError("order value exceeds the maximum decimal length")
    number = to_decimal(value)
    if number <= 0:
        raise ValueError("order prices, quantities and amounts must be positive")
    # Bound expansion before formatting Decimal values with a large exponent.
    if number.adjusted() >= _MAX_ORDER_CHARS or number.as_tuple().exponent < -_MAX_ORDER_CHARS:
        raise ValueError("order value exceeds the maximum decimal length")
    text = value if isinstance(value, str) else decimal_to_str(number)
    if len(text) > _MAX_ORDER_CHARS or not _ORDER_DECIMAL.fullmatch(text):
        raise ValueError("order values must be plain decimal strings up to 30 characters")
    return text


def _check_price(order_type: str, price: _OrderValue | None) -> None:
    if order_type == "LIMIT" and price is None:
        raise ValueError("LIMIT requires a price")
    if order_type == "MARKET" and price is not None:
        raise ValueError("MARKET takes no price")


def _order_leg(leg: dict) -> dict:
    result = leg.copy()
    if "triggerPrice" in leg:
        result["triggerPrice"] = _order_value(leg["triggerPrice"])
    if leg.get("orderPrice") is not None:
        result["orderPrice"] = _order_value(leg["orderPrice"])
    return result


def _drop_none(params: dict) -> dict:
    return {k: v for k, v in params.items() if v is not None}


def _path_seg(value: str) -> str:
    """A caller-supplied id or symbol as exactly one URL path segment. Values that could
    reach another endpoint raise ValueError; other reserved characters are percent-encoded."""
    text = str(value)
    unsafe = (
        text in _UNSAFE_PATH_VALUES
        or not _PATH_STRUCTURE_CHARS.isdisjoint(text)
        or any(ch.isspace() or not ch.isprintable() for ch in text)
    )
    if unsafe:
        raise ValueError(f"invalid path value: {text!r}")
    return quote(text, safe="")


class TossInvestClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        base_url: str = "https://openapi.tossinvest.com",
        timeout: float = 10.0,
        sleep: Callable[[float], None] = _time.sleep,
        monotonic: Callable[[], float] = _time.monotonic,
        now_kst: Callable[[], datetime] = lambda: datetime.now(_KST),
        max_retries: int = 3,
        retry_max_wait: float = 60.0,
        rng: Callable[[], float] = random.random,
        account_seq: int | None = None,
        token_cache: TokenCache | None = None,
    ):
        """account_seq picks the account that account-scoped calls use; left unset, the first
        account from get_accounts() is used. One client may be shared between threads.
        token_cache lets several processes on one client id share its single live token."""
        if type(max_retries) is not int or max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        if not math.isfinite(retry_max_wait) or retry_max_wait < 0:
            raise ValueError("retry_max_wait must be finite and non-negative")
        self._http = httpx.Client(base_url=base_url, timeout=timeout, limits=_HTTP_LIMITS)
        self._token = TokenManager(client_id, client_secret, http=self._http, now=monotonic,
                                   cache=token_cache)
        self._sleep = sleep
        self._monotonic = monotonic
        self._now_kst = now_kst
        self._max_retries = max_retries
        self._retry_max_wait = retry_max_wait
        self._rng = rng
        self._buckets: dict[str, TokenBucket] = {
            g: TokenBucket(capacity=r, refill_per_sec=r, now=monotonic)
            for g, r in _GROUP_RATES.items()
        }
        self._account_seq: int | None = account_seq
        self._account_lock = threading.Lock()
        self._rate_from_header: dict[str, bool] = {}
        self._rate_lock = threading.Lock()  # guards the buckets and _rate_from_header

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "TossInvestClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _stop_if_late(self, deadline: float | None, after: float = 0.0) -> None:
        """Raise when a call with a send deadline has reached it, or would after `after` more
        seconds. Nothing is sent from then on."""
        if deadline is not None and self._monotonic() + after >= deadline:
            raise SendDeadlineError(
                "send-deadline-exceeded", "the request could not be sent within send_within"
            )

    def _pause(self, seconds: float, deadline: float | None) -> None:
        """Sleep, unless that would overrun the call's send deadline: waiting only to refuse
        at the end helps nobody."""
        self._stop_if_late(deadline, after=seconds)
        self._sleep(seconds)

    def _gate(self, group: str, deadline: float | None = None) -> None:
        bucket = self._buckets.get(group)
        if bucket is None:
            return
        while True:
            with self._rate_lock:
                # Once the server's X-RateLimit-* headers have been seen for this group, they
                # are the source of truth (they already reflect the 09:00-09:10 peak halving),
                # so don't re-apply the static effective_rate. Until then, use the documented
                # default.
                if not self._rate_from_header.get(group):
                    rate = effective_rate(group, _GROUP_RATES[group], self._now_kst())
                    bucket.capacity = rate
                    bucket.refill_per_sec = rate
                if bucket.try_acquire():
                    return
                wait = bucket.time_until_available()

            self._pause(wait, deadline)  # outside the lock: other threads keep moving

    def _sync_bucket_from_headers(self, group: str, headers) -> None:
        """Reconcile a group's bucket to the server's X-RateLimit-* headers (source of truth).
        No-op if any header is absent, unparseable or nonsensical."""
        bucket = self._buckets.get(group)
        if bucket is None:
            return
        limit = headers.get("X-RateLimit-Limit")
        remaining = headers.get("X-RateLimit-Remaining")
        reset = headers.get("X-RateLimit-Reset")
        if limit is None or remaining is None or reset is None:
            return
        try:
            limit_f = float(limit)
            remaining_f = float(remaining)
            reset_f = float(reset)
        except (TypeError, ValueError):
            return
        # A bucket that can never hand out a token (capacity below one request, NaN, a zero
        # refill rate) would park every caller in the gate for good.
        if not all(map(math.isfinite, (limit_f, remaining_f, reset_f))):
            return
        if limit_f < 1 or remaining_f < 0 or reset_f < 0:
            return

        # Never wait in the gate longer than a 429 retry would: past retry_max_wait the request
        # is sent anyway and the bounded 429 path takes over.
        refill_period = min(reset_f, self._retry_max_wait)

        if refill_period > 0 and not math.isfinite(1.0 / refill_period):
            return
        with self._rate_lock:
            bucket.sync(limit_f, remaining_f, refill_period)
            self._rate_from_header[group] = True

    def _request(
        self,
        method: str,
        path: str,
        *,
        group: str,
        account: bool = False,
        params: dict | None = None,
        json: dict | None = None,
        send_within: float | None = None,
        invalid_response_hint: str = "",
    ) -> Any:
        """send_within: seconds from now after which the request must not be sent any more
        (SendDeadlineError). For a request with an idempotency key that the server remembers
        for a limited time: a retry held up by rate limiting until after that time would be
        taken as a new request."""
        deadline = None
        if send_within is not None:
            if not math.isfinite(send_within):
                raise ValueError("send_within must be finite")
            deadline = self._monotonic() + send_within
            self._stop_if_late(deadline)
        if account and self._account_seq is None:
            with self._account_lock:  # threads arriving together share one lookup
                if self._account_seq is None:
                    self.get_accounts()  # caches the first account's accountSeq
            if self._account_seq is None:
                raise RuntimeError("account context required but the API returned no account")
        attempts = reissues = 0
        while True:
            self._stop_if_late(deadline)
            self._gate(group, deadline)
            token = self._token.get_token()
            headers = {"Authorization": f"Bearer {token}"}
            if account:
                headers["X-Tossinvest-Account"] = str(self._account_seq)

            self._stop_if_late(deadline)  # account lookup or token issue may have taken time
            resp = self._http.request(method, path, params=params, json=json, headers=headers)
            self._sync_bucket_from_headers(group, resp.headers)
            if resp.status_code == 204:
                if method == "DELETE":  # conditional order cancellation has no body
                    return None
                raise TossInvestError(
                    "missing-result", "unexpected empty response" + invalid_response_hint, http_status=204,
                )

            try:
                body = resp.json()
            except (ValueError, RecursionError):
                if resp.status_code == 200:
                    raise TossInvestError(
                        "invalid-response", "200 response body was not valid JSON" + invalid_response_hint,
                        http_status=200,
                    ) from None
                body = {}

            if resp.status_code == 200:
                if not isinstance(body, dict) or "result" not in body:
                    raise TossInvestError(
                        "missing-result", "200 response had no 'result' field" + invalid_response_hint,
                        http_status=200,
                    )
                return body["result"]

            error = error_from_response(resp.status_code, body, resp.headers)
            if resp.status_code == 401 and error.code in _REISSUE_TOKEN_CODES:
                self._token.invalidate(token)
                if reissues >= _MAX_TOKEN_REISSUES:
                    raise error
                if reissues:
                    self._pause(self._rng() * _REISSUE_JITTER_SEC, deadline)
                reissues += 1
                continue
            if resp.status_code == 429 and attempts < self._max_retries:
                wait = backoff_wait(attempts, error.retry_after,
                                    cap=self._retry_max_wait, rng=self._rng)
                self._pause(wait, deadline)
                attempts += 1
                continue
            raise error

    def access_token(self) -> str:
        """A current OAuth access token (cached, refreshed when near expiry), e.g. for the
        WebSocket handshake in pytossinvest.stream."""
        return self._token.get_token()

    # --- account / asset ---
    def get_accounts(self) -> list:
        result = self._request("GET", "/api/v1/accounts", group="ACCOUNT")
        accounts = [Account.model_validate(a) for a in result]
        if self._account_seq is None and accounts:
            self._account_seq = accounts[0].account_seq
        return accounts

    def get_holdings(self, symbol: str | None = None) -> dict:
        params = {"symbol": symbol} if symbol else None
        return self._request("GET", "/api/v1/holdings", group="ASSET", account=True, params=params)

    # --- market data ---
    def get_prices(self, symbols: list[str]) -> list:
        result = self._request(
            "GET", "/api/v1/prices", group="MARKET_DATA",
            params={"symbols": ",".join(symbols)},
        )
        return [Price.model_validate(p) for p in result]

    def get_orderbook(self, symbol: str) -> dict:
        return self._request("GET", "/api/v1/orderbook", group="MARKET_DATA", params={"symbol": symbol})

    def get_trades(self, symbol: str, count: int = 50) -> list:
        return self._request("GET", "/api/v1/trades", group="MARKET_DATA", params={"symbol": symbol, "count": count})

    def get_candles(self, symbol: str, interval: str, count: int = 100, before: str | None = None) -> dict:
        params = {"symbol": symbol, "interval": interval, "count": count}
        if before:
            params["before"] = before
        return self._request("GET", "/api/v1/candles", group="MARKET_DATA_CHART", params=params)

    # --- stock / market info ---
    def get_stocks(self, symbols: list[str]) -> list:
        return self._request("GET", "/api/v1/stocks", group="STOCK", params={"symbols": ",".join(symbols)})

    def get_exchange_rate(self, base: str, quote: str) -> dict:
        return self._request("GET", "/api/v1/exchange-rate", group="MARKET_INFO",
                             params={"baseCurrency": base, "quoteCurrency": quote})

    def get_market_calendar(self, country: str, date: str | None = None) -> dict:
        params = {"date": date} if date else None
        return self._request("GET", f"/api/v1/market-calendar/{_path_seg(country)}", group="MARKET_INFO", params=params)

    def get_all_stocks(self, market: str, *, status: str | None = None,
                       security_type: str | None = None, common_share: bool | None = None) -> list:
        """Every symbol of one market (KOSPI, KOSDAQ, NYSE, NASDAQ, AMEX, KR_ETC, US_ETC). Large."""
        params = _drop_none({"market": market, "status": status, "securityType": security_type,
                             "commonShare": common_share})
        return self._request("GET", "/api/v1/stocks/all", group="STOCK_ALL", params=params)

    # --- KR trading trends (newest first; page with until=nextUntil) ---
    def _trading_trend(self, kind: str, symbol: str, count: int, until: str | None) -> dict:
        params = _drop_none({"count": count, "until": until})
        return self._request("GET", f"/api/v1/stocks/{_path_seg(symbol)}/{kind}", group="STOCK_TRADING_TREND",
                             params=params)

    def get_investor_trading(self, symbol: str, count: int = 10, until: str | None = None) -> dict:
        return self._trading_trend("investor-trading", symbol, count, until)

    def get_program_trades(self, symbol: str, count: int = 10, until: str | None = None) -> dict:
        return self._trading_trend("program-trades", symbol, count, until)

    def get_short_selling(self, symbol: str, count: int = 10, until: str | None = None) -> dict:
        return self._trading_trend("short-selling", symbol, count, until)

    def get_credit_trades(self, symbol: str, count: int = 10, until: str | None = None) -> dict:
        return self._trading_trend("credit-trades", symbol, count, until)

    def get_securities_lending(self, symbol: str, count: int = 10, until: str | None = None) -> dict:
        return self._trading_trend("securities-lending", symbol, count, until)

    def get_rankings(self, type: str, market_country: str, duration: str, *,
                     exclude_investment_caution: bool = False, count: int = 100) -> dict:
        params = {"type": type, "marketCountry": market_country, "duration": duration,
                  "excludeInvestmentCaution": exclude_investment_caution, "count": count}
        return self._request("GET", "/api/v1/rankings", group="RANKING", params=params)

    # --- market indicators (KOSPI, KOSDAQ, KR_BOND_2Y..30Y) ---
    def get_indicator_prices(self, symbols: list[str]) -> list:
        return self._request("GET", "/api/v1/market-indicators/prices", group="MARKET_INDICATOR",
                             params={"symbols": ",".join(symbols)})

    def get_indicator_candles(self, symbol: str, interval: str, count: int = 100,
                              before: str | None = None) -> dict:
        params = _drop_none({"interval": interval, "count": count, "before": before})
        return self._request("GET", f"/api/v1/market-indicators/{_path_seg(symbol)}/candles",
                             group="MARKET_INDICATOR_CHART", params=params)

    def get_index_investor_trading(self, symbol: str, interval: str, count: int = 10,
                                   until: str | None = None) -> dict:
        """Trading value by investor type for KOSPI or KOSDAQ."""
        params = _drop_none({"interval": interval, "count": count, "until": until})
        return self._request("GET", f"/api/v1/market-indicators/{_path_seg(symbol)}/investor-trading",
                             group="MARKET_INDICATOR", params=params)

    # --- order info ---
    def get_buying_power(self, currency: str) -> "BuyingPower":
        result = self._request("GET", "/api/v1/buying-power", group="ORDER_INFO",
                              account=True, params={"currency": currency})
        return BuyingPower.model_validate(result)

    def get_sellable_quantity(self, symbol: str) -> dict:
        return self._request("GET", "/api/v1/sellable-quantity", group="ORDER_INFO",
                            account=True, params={"symbol": symbol})

    def get_commissions(self) -> list:
        return self._request("GET", "/api/v1/commissions", group="ORDER_INFO", account=True)

    # --- order history ---
    def list_orders(self, status: str = "OPEN", symbol: str | None = None, cursor: str | None = None, limit: int = 20) -> dict:
        params = {"status": status, "limit": limit}
        if symbol:
            params["symbol"] = symbol
        if cursor:
            params["cursor"] = cursor
        return self._request("GET", "/api/v1/orders", group="ORDER_HISTORY", account=True, params=params)

    def get_order(self, order_id: str) -> dict:
        return self._request("GET", f"/api/v1/orders/{_path_seg(order_id)}", group="ORDER_HISTORY", account=True)

    # --- order write ---
    def _post_order(self, path: str, payload: dict, *, group: str,
                    send_within: float | None = None) -> dict:
        """A malformed acknowledgement leaves the outcome unknown. Keep its
        HTTP status so the MCP can distinguish it from a definite rejection."""
        conditional = group == "CONDITIONAL_ORDER"
        id_field = "conditionalOrderId" if conditional else "orderId"
        lookup = "list_conditional_orders" if conditional else "list_orders"
        advice = f"Order outcome unknown. Check {lookup} before submitting again."
        result = self._request("POST", path, group=group, account=True, json=payload,
                               send_within=send_within, invalid_response_hint=f". {advice}")
        order_id = result.get(id_field) if isinstance(result, dict) else None
        if not isinstance(order_id, str) or not order_id.strip():
            raise TossInvestError("invalid-response", f"Invalid {id_field}. {advice}", http_status=200)
        echoed = result.get("clientOrderId")
        expected = payload.get("clientOrderId")
        if echoed is not None and (not isinstance(echoed, str) or expected is not None and echoed != expected):
            raise TossInvestError("invalid-response", f"Invalid clientOrderId. {advice}", http_status=200)
        return result

    def place_order(self, *, symbol: str, side: str, order_type: str,
                    quantity: _OrderValue | None = None, price: _OrderValue | None = None,
                    order_amount: _OrderValue | None = None, time_in_force: str = "DAY",
                    client_order_id: str | None = None,
                    confirm_high_value_order: bool = False,
                    send_within: float | None = None) -> "OrderResponse":
        """send_within bounds how late the order may still be sent (see _request). Give it
        when retrying with a client_order_id: the API deduplicates that id for 10 minutes."""
        payload: dict = {"symbol": symbol, "side": side, "orderType": order_type,
                         "confirmHighValueOrder": confirm_high_value_order}
        if quantity is not None:
            payload["quantity"] = _order_value(quantity)
        if price is not None:
            payload["price"] = _order_value(price)
        if order_amount is not None:
            payload["orderAmount"] = _order_value(order_amount)
            if order_type != "MARKET" or time_in_force != "DAY":
                raise ValueError("order_amount requires MARKET without a time_in_force override")
        else:
            payload["timeInForce"] = time_in_force
        if (quantity is None) == (order_amount is None):
            raise ValueError("specify exactly one of quantity and order_amount")
        _check_price(order_type, price)
        if client_order_id is not None:
            payload["clientOrderId"] = client_order_id
        result = self._post_order("/api/v1/orders", payload, group="ORDER", send_within=send_within)
        return OrderResponse.model_validate(result)

    def modify_order(self, order_id: str, *, order_type: str, price: _OrderValue | None = None,
                     quantity: _OrderValue | None = None, confirm_high_value_order: bool = False) -> dict:
        path = f"/api/v1/orders/{_path_seg(order_id)}/modify"
        payload: dict = {"orderType": order_type, "confirmHighValueOrder": confirm_high_value_order}
        if price is not None:
            payload["price"] = _order_value(price)
        if quantity is not None:
            payload["quantity"] = _order_value(quantity)
        _check_price(order_type, price)
        return self._post_order(path, payload, group="ORDER")

    def cancel_order(self, order_id: str) -> dict:
        return self._post_order(f"/api/v1/orders/{_path_seg(order_id)}/cancel", {}, group="ORDER")

    # --- conditional orders ---
    # first/second use the wire shape {"orderSide", "triggerPrice", "orderPrice"?} with string prices.
    @staticmethod
    def _conditional_payload(type: str, quantity: _OrderValue, order_type: str, expire_date: str,
                             first: dict, second: dict | None, confirm_high_value_order: bool) -> dict:
        payload: dict = {"type": type, "quantity": _order_value(quantity), "orderType": order_type,
                         "expireDate": expire_date, "first": _order_leg(first),
                         "confirmHighValueOrder": confirm_high_value_order}
        if second is not None:
            payload["second"] = _order_leg(second)
        return payload

    def create_conditional_order(self, *, symbol: str, type: str, quantity: _OrderValue, order_type: str,
                                 expire_date: str, first: dict, second: dict | None = None,
                                 client_order_id: str | None = None,
                                 confirm_high_value_order: bool = False,
                                 send_within: float | None = None) -> dict:
        """Register a SINGLE / OCO / OTO order that fires when its trigger price is reached.
        send_within works as in place_order."""
        payload = self._conditional_payload(type, quantity, order_type, expire_date, first, second,
                                            confirm_high_value_order)
        payload["symbol"] = symbol
        if client_order_id is not None:
            payload["clientOrderId"] = client_order_id
        return self._post_order("/api/v1/conditional-orders", payload, group="CONDITIONAL_ORDER",
                                send_within=send_within)

    def modify_conditional_order(self, conditional_order_id: str, *, type: str, quantity: _OrderValue,
                                 order_type: str, expire_date: str, first: dict,
                                 second: dict | None = None,
                                 confirm_high_value_order: bool = False) -> dict:
        """Replace the whole order. The API cancels and re-creates it: the returned id is new."""
        payload = self._conditional_payload(type, quantity, order_type, expire_date, first, second,
                                            confirm_high_value_order)
        path = f"/api/v1/conditional-orders/{_path_seg(conditional_order_id)}/modify"
        return self._post_order(path, payload, group="CONDITIONAL_ORDER")

    def cancel_conditional_order(self, conditional_order_id: str) -> None:
        self._request("DELETE", f"/api/v1/conditional-orders/{_path_seg(conditional_order_id)}",
                      group="CONDITIONAL_ORDER", account=True)

    def list_conditional_orders(self, status: str = "OPEN", symbol: str | None = None,
                                cursor: str | None = None, limit: int = 20) -> dict:
        """Includes conditional orders made in other channels (e.g. the app)."""
        params = {"status": status, "limit": limit}
        if symbol:
            params["symbol"] = symbol
        if cursor:
            params["cursor"] = cursor
        return self._request("GET", "/api/v1/conditional-orders", group="CONDITIONAL_ORDER_HISTORY",
                             account=True, params=params)

    def get_conditional_order(self, conditional_order_id: str) -> dict:
        return self._request("GET", f"/api/v1/conditional-orders/{_path_seg(conditional_order_id)}",
                             group="CONDITIONAL_ORDER_HISTORY", account=True)
