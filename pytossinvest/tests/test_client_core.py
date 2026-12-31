import httpx
import respx
import pytest

from pytossinvest.client import TossInvestClient
from pytossinvest.errors import ValidationError, RateLimitError

BASE = "https://openapi.tossinvest.com"


def _token_route():
    return respx.post(f"{BASE}/oauth2/token").mock(
        return_value=httpx.Response(200, json={"access_token": "tok", "token_type": "Bearer", "expires_in": 3600})
    )


def _client():
    # sleep is a no-op so rate-limit waits don't slow tests
    return TossInvestClient("cid", "secret", base_url=BASE, sleep=lambda s: None)


@respx.mock
def test_unwraps_result_and_sends_auth():
    _token_route()
    route = respx.get(f"{BASE}/api/v1/accounts").mock(
        return_value=httpx.Response(200, json={"result": [{"accountNo": "1", "accountSeq": 7, "accountType": "BROKERAGE"}]})
    )
    c = _client()
    result = c._request("GET", "/api/v1/accounts", group="ACCOUNT")
    assert result == [{"accountNo": "1", "accountSeq": 7, "accountType": "BROKERAGE"}]
    assert route.calls.last.request.headers["Authorization"] == "Bearer tok"


@respx.mock
def test_account_header_added_when_requested():
    _token_route()
    route = respx.get(f"{BASE}/api/v1/holdings").mock(
        return_value=httpx.Response(200, json={"result": {"items": []}})
    )
    c = _client()
    c._account_seq = 3  # pretend cached
    c._request("GET", "/api/v1/holdings", group="ASSET", account=True)
    assert route.calls.last.request.headers["X-Tossinvest-Account"] == "3"


@respx.mock
def test_maps_error_by_status():
    _token_route()
    respx.get(f"{BASE}/api/v1/holdings").mock(
        return_value=httpx.Response(400, json={"error": {"code": "account-header-required", "message": ""}})
    )
    c = _client()
    with pytest.raises(ValidationError) as exc:
        c._request("GET", "/api/v1/holdings", group="ASSET")
    assert exc.value.code == "account-header-required"


@respx.mock
def test_retries_once_on_expired_token():
    _token_route()
    route = respx.get(f"{BASE}/api/v1/accounts").mock(
        side_effect=[
            httpx.Response(401, json={"error": {"code": "expired-token", "message": ""}}),
            httpx.Response(200, json={"result": []}),
        ]
    )
    clock = _SteppingClock()
    with _client_on(clock) as c:
        result = c._request("GET", "/api/v1/accounts", group="ACCOUNT")
    assert clock.slept == [1.0]
    assert result == []
    assert route.call_count == 2


@respx.mock
def test_retries_once_on_revoked_token():
    # the API keeps one live token per client: another process re-issuing revokes ours
    token_route = _token_route()
    route = respx.get(f"{BASE}/api/v1/accounts").mock(
        side_effect=[
            httpx.Response(401, json={"error": {"code": "token-revoked", "message": ""}}),
            httpx.Response(200, json={"result": []}),
        ]
    )
    clock = _SteppingClock()
    with _client_on(clock) as c:
        result = c._request("GET", "/api/v1/accounts", group="ACCOUNT")
    assert clock.slept == [1.0]
    assert result == []
    assert route.call_count == 2
    assert token_route.call_count == 2  # the revoked token was dropped and re-issued


@respx.mock
def test_max_retries_zero_raises_immediately():
    _token_route()
    route = respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(
        429, json={"error": {"code": "rate-limit-exceeded"}}, headers={"Retry-After": "2"}))
    c = TossInvestClient("cid", "secret", base_url=BASE, sleep=lambda s: None, max_retries=0)
    with pytest.raises(RateLimitError) as exc:
        c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    assert route.call_count == 1                 # no retry
    assert exc.value.retry_after == 2.0


@respx.mock
def test_429_then_200_retries_to_success():
    _token_route()
    route = respx.get(f"{BASE}/api/v1/prices").mock(side_effect=[
        httpx.Response(429, json={"error": {"code": "rate-limit-exceeded"}}, headers={"Retry-After": "1"}),
        httpx.Response(200, json={"result": []}),
    ])
    c = _client()                                # default max_retries=3, sleep no-op
    result = c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    assert result == []
    assert route.call_count == 2


@respx.mock
def test_429_honors_retry_after_in_sleep():
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(side_effect=[
        httpx.Response(429, json={"error": {}}, headers={"Retry-After": "2"}),
        httpx.Response(200, json={"result": []}),
    ])
    slept = []
    c = TossInvestClient("cid", "secret", base_url=BASE, sleep=lambda s: slept.append(s))
    c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    assert slept == [2.0]


@respx.mock
def test_429_backoff_jitter_when_no_retry_after():
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(side_effect=[
        httpx.Response(429, json={"error": {}}),    # no Retry-After
        httpx.Response(200, json={"result": []}),
    ])
    slept = []
    c = TossInvestClient("cid", "secret", base_url=BASE,
                         sleep=lambda s: slept.append(s), rng=lambda: 0.5)
    c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    assert slept == [0.5]                         # 1 * 2**0 * 0.5


@respx.mock
def test_429_exhausts_retries_then_raises():
    _token_route()
    route = respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(
        429, json={"error": {"code": "rate-limit-exceeded"}}, headers={"Retry-After": "1"}))
    c = TossInvestClient("cid", "secret", base_url=BASE, sleep=lambda s: None, max_retries=2)
    with pytest.raises(RateLimitError):
        c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    assert route.call_count == 3                  # 1 initial + 2 retries


@respx.mock
def test_5xx_is_not_retried():
    from pytossinvest.errors import ServerError
    _token_route()
    route = respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(
        503, json={"error": {"code": "server-error"}}))
    c = _client()                                # default max_retries=3
    with pytest.raises(ServerError):
        c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    assert route.call_count == 1                  # no retry on 5xx


@respx.mock
def test_429_retry_preserves_client_order_id_on_post():
    import json as _json
    _token_route()
    route = respx.post(f"{BASE}/api/v1/orders").mock(side_effect=[
        httpx.Response(429, json={"error": {}}, headers={"Retry-After": "1"}),
        httpx.Response(200, json={"result": {"orderId": "1", "clientOrderId": "abc"}}),
    ])
    c = _client()
    c._account_seq = 1
    c.place_order(symbol="005930", side="BUY", order_type="LIMIT",
                  quantity="1", price="100", client_order_id="abc")
    assert route.call_count == 2
    for call in route.calls:
        assert _json.loads(call.request.content)["clientOrderId"] == "abc"  # idempotent retry


def test_gate_applies_peak_hour_halving():
    from datetime import datetime

    peak = datetime(2026, 6, 17, 9, 5)  # inside 09:00-09:10 KST window
    off = datetime(2026, 6, 17, 11, 0)

    c_peak = TossInvestClient("cid", "secret", base_url=BASE, sleep=lambda s: None, now_kst=lambda: peak)
    c_peak._gate("ORDER")
    assert c_peak._buckets["ORDER"].capacity == 3  # 6 -> 3 during peak
    c_peak._gate("MARKET_DATA")
    assert c_peak._buckets["MARKET_DATA"].capacity == 10  # non-order group unaffected

    c_off = TossInvestClient("cid", "secret", base_url=BASE, sleep=lambda s: None, now_kst=lambda: off)
    c_off._gate("ORDER")
    assert c_off._buckets["ORDER"].capacity == 6  # full rate outside window


@respx.mock
def test_non_json_error_body_raises_typed_error():
    from pytossinvest.errors import TossInvestError
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(
        return_value=httpx.Response(502, text="<html>Bad Gateway</html>")
    )
    c = _client()
    with pytest.raises(TossInvestError) as exc:
        c._request("GET", "/api/v1/prices", group="MARKET_DATA")
    assert exc.value.http_status == 502


@respx.mock
def test_200_non_json_body_raises_invalid_response():
    from pytossinvest.errors import TossInvestError
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(
        return_value=httpx.Response(200, text="not json")
    )
    c = _client()
    with pytest.raises(TossInvestError) as exc:
        c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    assert exc.value.code == "invalid-response"


@respx.mock
def test_200_missing_result_raises_missing_result():
    from pytossinvest.errors import TossInvestError
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(
        return_value=httpx.Response(200, json={"data": [1, 2, 3]})  # no "result" key
    )
    c = _client()
    with pytest.raises(TossInvestError) as exc:
        c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    assert exc.value.code == "missing-result"


@respx.mock
def test_200_deeply_nested_json_raises_invalid_response():
    from pytossinvest.errors import TossInvestError
    _token_route()
    deep = b"[" * 50000 + b"]" * 50000
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(200, content=deep))
    c = _client()
    with pytest.raises(TossInvestError) as exc:
        c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    # Python 3.12's json parser gives up (RecursionError); 3.14 parses it into a non-object.
    # Either way it must be a typed error, never a crash.
    assert exc.value.code in {"invalid-response", "missing-result"}


@respx.mock
def test_syncs_bucket_from_ratelimit_headers():
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(
        200, json={"result": []},
        headers={"X-RateLimit-Limit": "20", "X-RateLimit-Remaining": "5", "X-RateLimit-Reset": "2"},
    ))
    c = _client()
    c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    b = c._buckets["MARKET_DATA"]
    assert b.capacity == 20.0
    assert b.refill_per_sec == 0.5          # 1 / Reset(2)
    assert b._tokens <= 5.0                  # clamped down to Remaining


@respx.mock
def test_no_ratelimit_headers_keeps_static_rate():
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(200, json={"result": []}))
    c = _client()
    c._request("GET", "/api/v1/prices", group="MARKET_DATA", params={"symbols": "005930"})
    c._gate("MARKET_DATA")                   # no header seen -> static default applies
    assert c._buckets["MARKET_DATA"].capacity == 10


@respx.mock
def test_header_rate_overrides_peak_halving():
    from datetime import datetime
    _token_route()
    respx.post(f"{BASE}/api/v1/orders").mock(return_value=httpx.Response(
        200, json={"result": {"orderId": "1"}},
        headers={"X-RateLimit-Limit": "6", "X-RateLimit-Remaining": "6", "X-RateLimit-Reset": "1"},
    ))
    peak = datetime(2026, 6, 17, 9, 5)       # inside 09:00-09:10 peak window
    c = TossInvestClient("cid", "secret", base_url=BASE, sleep=lambda s: None, now_kst=lambda: peak)
    c._account_seq = 1
    c._request("POST", "/api/v1/orders", group="ORDER", account=True, json={})
    c._gate("ORDER")                         # header seen -> must NOT re-halve 6 to 3
    assert c._buckets["ORDER"].capacity == 6.0


@respx.mock
def test_401_with_non_standard_body_raises_auth_error():
    from pytossinvest.errors import AuthError
    _token_route()
    route = respx.get(f"{BASE}/api/v1/prices").mock(
        return_value=httpx.Response(401, json={"error": "Unauthorized"}))  # edge/gateway shape
    c = _client()
    with pytest.raises(AuthError) as exc:
        c._request("GET", "/api/v1/prices", group="MARKET_DATA")
    assert exc.value.code == "unknown"
    assert route.call_count == 1  # not a token problem we recognise, so no re-issue


@respx.mock
@pytest.mark.parametrize("content", [b"null", b"7", b'"result"', b'["result"]'])
def test_200_non_object_body_raises_missing_result(content):
    from pytossinvest.errors import TossInvestError
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(200, content=content))
    c = _client()
    with pytest.raises(TossInvestError) as exc:
        c._request("GET", "/api/v1/prices", group="MARKET_DATA")
    assert exc.value.code == "missing-result"


class _SteppingClock:
    """monotonic + sleep pair: sleeping advances time, and a runaway gate loop is cut short."""

    MAX_SLEEPS = 50

    def __init__(self):
        self.t = 1000.0
        self.slept = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        assert len(self.slept) <= self.MAX_SLEEPS, "rate gate never opened"
        self.t += seconds


def _client_on(clock, **kwargs):
    return TossInvestClient("cid", "secret", base_url=BASE, sleep=clock.sleep,
                            monotonic=clock.now, **kwargs)


@respx.mock
@pytest.mark.parametrize("limit, remaining, reset", [
    ("0", "0", "1"),      # capacity 0: a token could never be acquired
    ("nan", "5", "1"),
    ("10", "0", "inf"),   # refill rate 0
    ("-3", "0", "1"),
])
def test_nonsense_ratelimit_headers_are_ignored(limit, remaining, reset):
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(
        200, json={"result": []},
        headers={"X-RateLimit-Limit": limit, "X-RateLimit-Remaining": remaining,
                 "X-RateLimit-Reset": reset},
    ))
    clock = _SteppingClock()
    c = _client_on(clock)
    c._request("GET", "/api/v1/prices", group="MARKET_DATA")

    c._gate("MARKET_DATA")  # must return: the documented default (10/s) still applies

    assert c._buckets["MARKET_DATA"].capacity == 10
    assert clock.slept == []


@respx.mock
def test_gate_wait_is_bounded_by_retry_max_wait():
    # a server-reported refill period far beyond retry_max_wait must not park the caller:
    # past the cap we send anyway and let the bounded 429 retry path decide
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(
        200, json={"result": []},
        headers={"X-RateLimit-Limit": "10", "X-RateLimit-Remaining": "0",
                 "X-RateLimit-Reset": "3600"},
    ))
    clock = _SteppingClock()
    c = _client_on(clock, retry_max_wait=60.0)
    c._request("GET", "/api/v1/prices", group="MARKET_DATA")

    c._gate("MARKET_DATA")

    assert 0 < sum(clock.slept) <= 60.0


def _revoked():
    return httpx.Response(401, json={"error": {"code": "token-revoked", "message": ""}})


@respx.mock
def test_recovers_when_the_reissued_token_is_revoked_again():
    # a second process on the same client id can issue between our re-issue and our retry
    token_route = _token_route()
    route = respx.get(f"{BASE}/api/v1/prices").mock(side_effect=[
        _revoked(), _revoked(), httpx.Response(200, json={"result": []})])
    slept = []
    c = TossInvestClient("cid", "secret", base_url=BASE, sleep=slept.append, rng=lambda: 0.5)

    assert c._request("GET", "/api/v1/prices", group="MARKET_DATA") == []

    assert route.call_count == 3
    assert token_route.call_count == 3
    assert slept == [0.25]  # one jittered pause, before the second re-issue only


@respx.mock
def test_token_reissue_is_bounded():
    from pytossinvest.errors import AuthError
    _token_route()
    route = respx.get(f"{BASE}/api/v1/prices").mock(return_value=_revoked())
    c = _client()

    with pytest.raises(AuthError):
        c._request("GET", "/api/v1/prices", group="MARKET_DATA")

    assert route.call_count == 3  # the first send and two re-issues


@respx.mock
def test_clients_sharing_a_token_cache_issue_one_token():
    from test_auth import SharedCache
    token_route = _token_route()
    respx.get(f"{BASE}/api/v1/prices").mock(return_value=httpx.Response(200, json={"result": []}))
    cache = SharedCache()
    first = TossInvestClient("cid", "secret", base_url=BASE, sleep=lambda s: None, token_cache=cache)
    second = TossInvestClient("cid", "secret", base_url=BASE, sleep=lambda s: None, token_cache=cache)

    first._request("GET", "/api/v1/prices", group="MARKET_DATA")
    second._request("GET", "/api/v1/prices", group="MARKET_DATA")

    assert token_route.call_count == 1


# --- send deadline: an idempotent retry must not be sent after the broker forgot its key ---

ORDER = dict(symbol="005930", side="BUY", order_type="LIMIT", quantity="1", price="100",
             client_order_id="abc")
ORDER_OK = {"result": {"orderId": "1", "clientOrderId": "abc"}}


def _order_client(clock, **kwargs):
    c = _client_on(clock, **kwargs)
    c._account_seq = 1
    return c


@respx.mock
def test_order_sent_promptly_is_unaffected_by_its_send_deadline():
    _token_route()
    route = respx.post(f"{BASE}/api/v1/orders").mock(return_value=httpx.Response(200, json=ORDER_OK))
    c = _order_client(_SteppingClock())

    assert c.place_order(**ORDER, send_within=30.0).order_id == "1"
    assert route.call_count == 1


@respx.mock
def test_backoff_that_would_overrun_the_send_deadline_ends_the_call_without_resending():
    from pytossinvest.errors import SendDeadlineError
    _token_route()
    route = respx.post(f"{BASE}/api/v1/orders").mock(side_effect=[
        httpx.Response(429, json={"error": {}}, headers={"Retry-After": "30"}),
        httpx.Response(200, json=ORDER_OK),
    ])
    clock = _SteppingClock()
    c = _order_client(clock)

    with pytest.raises(SendDeadlineError):
        c.place_order(**ORDER, send_within=10.0)

    assert route.call_count == 1   # the retry was never sent
    assert clock.slept == []       # and no time was spent waiting for nothing


@respx.mock
def test_rate_gate_wait_that_would_overrun_the_send_deadline_sends_nothing():
    from pytossinvest.errors import SendDeadlineError
    _token_route()
    respx.get(f"{BASE}/api/v1/orders").mock(return_value=httpx.Response(
        200, json={"result": {}},
        headers={"X-RateLimit-Limit": "6", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "60"},
    ))
    order_route = respx.post(f"{BASE}/api/v1/orders").mock(
        return_value=httpx.Response(200, json=ORDER_OK))
    clock = _SteppingClock()
    c = _order_client(clock)
    c._request("GET", "/api/v1/orders", group="ORDER", account=True)  # empties the ORDER bucket

    with pytest.raises(SendDeadlineError):
        c.place_order(**ORDER, send_within=5.0)

    assert order_route.call_count == 0
    assert clock.slept == []  # it does not sit out a 60s wait it already knows is too long


@respx.mock
def test_send_deadline_is_checked_again_right_before_the_request_goes_out():
    # issuing the token is not a sleep the client controls, and it can be slow
    from pytossinvest.errors import SendDeadlineError
    clock = _SteppingClock()

    def slow_issue(request):
        clock.t += 100.0
        return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
    respx.post(f"{BASE}/oauth2/token").mock(side_effect=slow_issue)
    order_route = respx.post(f"{BASE}/api/v1/orders").mock(
        return_value=httpx.Response(200, json=ORDER_OK))
    c = _order_client(clock)

    with pytest.raises(SendDeadlineError):
        c.place_order(**ORDER, send_within=10.0)

    assert order_route.call_count == 0


@respx.mock
def test_no_time_left_sends_nothing():
    from pytossinvest.errors import SendDeadlineError
    _token_route()
    order_route = respx.post(f"{BASE}/api/v1/orders").mock(
        return_value=httpx.Response(200, json=ORDER_OK))

    with pytest.raises(SendDeadlineError):
        _order_client(_SteppingClock()).place_order(**ORDER, send_within=0.0)

    assert order_route.call_count == 0


@respx.mock
def test_conditional_order_honours_its_send_deadline():
    from pytossinvest.errors import SendDeadlineError
    _token_route()
    route = respx.post(f"{BASE}/api/v1/conditional-orders").mock(side_effect=[
        httpx.Response(429, json={"error": {}}, headers={"Retry-After": "30"}),
        httpx.Response(200, json={"result": {"conditionalOrderId": "c1"}}),
    ])
    c = _order_client(_SteppingClock())

    with pytest.raises(SendDeadlineError):
        c.create_conditional_order(
            symbol="005930", type="SINGLE", quantity="1", order_type="LIMIT",
            expire_date="2026-12-31", first={"orderSide": "SELL", "triggerPrice": "1"},
            client_order_id="abc", send_within=10.0)

    assert route.call_count == 1


@respx.mock
def test_send_deadline_is_one_deadline_for_the_whole_call_not_per_retry():
    from pytossinvest.errors import SendDeadlineError
    _token_route()
    route = respx.post(f"{BASE}/api/v1/orders").mock(side_effect=[
        httpx.Response(429, json={"error": {}}, headers={"Retry-After": "30"}),
        httpx.Response(429, json={"error": {}}, headers={"Retry-After": "30"}),
        httpx.Response(200, json=ORDER_OK),
    ])
    clock = _SteppingClock()
    c = _order_client(clock)

    with pytest.raises(SendDeadlineError):
        c.place_order(**ORDER, send_within=50.0)

    assert clock.slept == [30.0]   # the first backoff fits, the second would end at 60s
    assert route.call_count == 2


def test_expired_send_budget_does_not_start_token_or_account_lookup(respx_mock):
    from pytossinvest.errors import SendDeadlineError
    with _client() as c:
        with pytest.raises(SendDeadlineError):
            c.place_order(**ORDER, send_within=0)
    assert not respx_mock.calls


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_nonfinite_deadline_never_sends(respx_mock, bad):
    with _client() as c:
        with pytest.raises(ValueError):
            c.place_order(**ORDER, send_within=bad)
    assert not respx_mock.calls


@respx.mock
def test_last_revoked_token_not_used_for_next_call():
    from pytossinvest.errors import AuthError
    respx.post(f"{BASE}/oauth2/token").mock(side_effect=[
        httpx.Response(200, json={"access_token": f"token-{i}", "expires_in": 3600})
        for i in range(4)
    ])
    prices = respx.get(f"{BASE}/api/v1/prices").mock(side_effect=[
        _revoked(), _revoked(), _revoked(), httpx.Response(200, json={"result": []})])
    with _client() as c:
        with pytest.raises(AuthError):
            c.get_prices(["005930"])
        c.get_prices(["005930"])
    assert prices.calls.last.request.headers["Authorization"] == "Bearer token-3"


@respx.mock
def test_deep_error_body_still_reports_http_status():
    from pytossinvest.errors import ServerError
    _token_route()
    respx.get(f"{BASE}/api/v1/prices").respond(status_code=503, text="[" * 2000 + "]" * 2000)
    with _client() as c:
        with pytest.raises(ServerError) as exc:
            c.get_prices(["005930"])
    assert exc.value.http_status == 503


def test_server_remaining_applies_from_the_response_time():
    clock = _SteppingClock()
    with _client_on(clock) as c:
        c._gate("MARKET_DATA")
        clock.t += 2
        c._sync_bucket_from_headers("MARKET_DATA", {
            "X-RateLimit-Limit": "10", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "0.25",
        })
        c._gate("MARKET_DATA")
    assert clock.slept == [0.25]


@pytest.mark.parametrize("options", [
    {"max_retries": -1}, {"max_retries": 1.5},
    {"retry_max_wait": -1}, {"retry_max_wait": float("nan")},
])
def test_invalid_retry_policy_refused_at_construction(options):
    with pytest.raises(ValueError):
        TossInvestClient("cid", "secret", base_url=BASE, **options)


@respx.mock
def test_long_retry_sequence_stays_bounded_without_growing_the_stack():
    _token_route()
    prices = respx.get(f"{BASE}/api/v1/prices").respond(429, json={"error": {}})
    clock = _SteppingClock()
    clock.MAX_SLEEPS = 1200
    with _client_on(clock, max_retries=1050, rng=lambda: 1) as client:
        with pytest.raises(RateLimitError):
            client.get_prices(["005930"])
    assert prices.call_count == 1051
    assert max(clock.slept) == 60


@respx.mock
def test_unexpected_empty_order_result_is_not_reported_as_success():
    from pytossinvest.errors import TossInvestError
    _token_route()
    respx.post(f"{BASE}/api/v1/orders/123/modify").respond(204)
    with TossInvestClient("cid", "secret", base_url=BASE, account_seq=1) as client:
        with pytest.raises(TossInvestError, match="missing-result") as exc:
            client.modify_order("123", order_type="LIMIT", quantity="1", price="100")
    assert exc.value.http_status == 204


def test_fractional_refill_wait_always_advances_the_clock():
    clock = _SteppingClock()
    with _client_on(clock) as c:
        c._sync_bucket_from_headers("MARKET_DATA", {
            "X-RateLimit-Limit": "10", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "0.3",
        })
        c._gate("MARKET_DATA")
        assert sum(clock.slept) == pytest.approx(0.3)
