import pytest

import pytossinvest_mcp.tools as T


@pytest.fixture(params=["memory", "redis"])
def backend(request):
    if request.param == "redis":
        pytest.importorskip("fakeredis")
    return request.param


def test_preview_place_parity(app_factory, backend):
    app = app_factory(mode="paper", backend=backend)
    prev = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                           quantity="1", price="70000")
    res = T.place_order(app, confirmation_token=prev["confirmationToken"])
    assert res["status"] == "FILLED"
    assert res["clientOrderId"] == prev["clientOrderId"]


def test_daily_cap_parity(app_factory, backend):
    app = app_factory(mode="paper", backend=backend, daily_order_limit="100000")
    p1 = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="1", price="70000")
    T.place_order(app, confirmation_token=p1["confirmationToken"])
    from pytossinvest_mcp.safety import GuardrailError
    with pytest.raises(GuardrailError, match="daily-limit"):
        T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                        quantity="1", price="70000")  # 140000 > 100000 cap


def test_paper_place_parity(app_factory, backend):
    app = app_factory(mode="paper", backend=backend)
    prev = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                           quantity="1", price="70000")
    res = T.place_order(app, confirmation_token=prev["confirmationToken"])
    assert res["status"] == "FILLED"
    h = T.get_holdings(app)
    assert h["items"][0]["quantity"] == "1"


def test_paper_read_filters(app_factory, backend):
    app = app_factory(mode="paper", backend=backend)
    for symbol in ("005930", "000660"):
        preview = T.preview_order(app, symbol=symbol, side="BUY", order_type="LIMIT",
                                  quantity="1", price="70000")
        T.place_order(app, confirmation_token=preview["confirmationToken"])

    assert [p["symbol"] for p in T.get_holdings(app, "005930")["items"]] == ["005930"]
    assert not T.get_holdings(app, "NO_POSITION")["items"]
    assert not T.list_orders(app)["orders"]
    assert len(T.list_orders(app, status="CLOSED")["orders"]) == 2
    closed = T.list_orders(app, status="CLOSED", symbol="000660")
    assert [(o["symbol"], o["status"]) for o in closed["orders"]] == [("000660", "FILLED")]


def test_rejection_after_midnight_releases_the_day_actually_reserved(app_factory, backend, fake_client):
    from datetime import date
    from pytossinvest.errors import BusinessRuleError

    app = app_factory(mode="live", allow_live=True, backend=backend, enforce_market_hours=False)
    preview = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                              quantity="1", price="70000")

    def reject_after_midnight(**kwargs):
        app.safety._today = lambda: date(2026, 6, 18)
        raise BusinessRuleError("rejected", http_status=422)

    fake_client.place_order = reject_after_midnight
    with pytest.raises(BusinessRuleError):
        T.place_order(app, confirmation_token=preview["confirmationToken"])
    assert app.safety.spend_store.current("2026-06-17", "KRW") == 0
    assert app.safety.spend_store.current("2026-06-18", "KRW") == 0


@pytest.mark.parametrize("mode", ["live", "paper"])
def test_market_confirmation_checks_current_notional_and_reserves_that_amount(
        app_factory, backend, fake_client, mode):
    from decimal import Decimal
    from pytossinvest.models import Price
    from pytossinvest_mcp.safety import GuardrailError
    app = app_factory(mode=mode, allow_live=True, backend=backend, enforce_market_hours=False,
                      max_order_amount="80000", daily_order_limit="75000")
    token = T.preview_order(app, symbol="005930", side="BUY", order_type="MARKET",
                            quantity="1")["confirmationToken"]
    fake_client.get_prices = lambda symbols: [Price(symbol="005930", currency="KRW", last_price=last)]
    for last, code in [("85000", "order-amount-cap"), ("76000", "daily-limit")]:
        with pytest.raises(GuardrailError, match=code):
            T.place_order(app, confirmation_token=token)
    assert not fake_client.place_payloads and not app.paper.list_orders()
    last = "72000"
    T.place_order(app, confirmation_token=token)
    assert app.safety.spend_store.current("2026-06-17", "KRW") == Decimal("72000")
    assert app.audit.read_events()[-1]["notional"] == "72000"


def test_market_retry_preserves_original_reservation_and_expiry(
        app_factory, backend, fake_client):
    from decimal import Decimal
    from pytossinvest.models import Price
    from pytossinvest_mcp.safety import GuardrailError
    app = app_factory(mode="live", allow_live=True, backend=backend, enforce_market_hours=False)
    token = T.preview_order(app, symbol="005930", side="BUY", order_type="MARKET",
                            quantity="2")["confirmationToken"]
    original = fake_client.place_order

    def timeout(**kwargs):
        raise TimeoutError

    fake_client.place_order = timeout
    app.safety._now = lambda: 1040.0
    last = "71000"
    fake_client.get_prices = lambda symbols: [Price(symbol="005930", currency="KRW", last_price=last)]
    with pytest.raises(TimeoutError):
        T.place_order(app, confirmation_token=token)
    assert app.safety.token_store.get(token)[1:] == (1120, 1000)
    fake_client.place_order = original
    last = "73000"
    with pytest.raises(GuardrailError, match="list_orders"):
        T.place_order(app, confirmation_token=token)
    last = "69000"
    T.place_order(app, confirmation_token=token)
    assert app.safety.spend_store.current("2026-06-17", "KRW") == Decimal("142000")
    assert app.audit.read_events()[-1]["notional"] == "142000"


def test_paper_dollar_order_charges_exact_amount_for_recurring_quotient(
        app_factory, backend, fake_client):
    from decimal import Decimal
    from pytossinvest.models import Price
    app = app_factory(backend=backend, paper_starting_cash={"USD": "10"})
    fake_client.get_prices = lambda symbols: [Price(symbol="AAPL", currency="USD", last_price="3")]
    pv = T.preview_order(app, symbol="AAPL", side="BUY", order_type="MARKET", order_amount="10")
    T.place_order(app, confirmation_token=pv["confirmationToken"])
    assert app.paper.buying_power("USD") == Decimal("0")


@pytest.mark.parametrize("operation", ["place", "modify"])
def test_slow_execution_calendar_cannot_use_expired_confirmation(
        app_factory, backend, fake_client, operation):
    from pytossinvest_mcp.safety import GuardrailError

    app = app_factory(mode="live", allow_live=True, backend=backend)
    if operation == "place":
        pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                             quantity="1", price="71000")
        submit = T.place_order
    else:
        pv = T.preview_modify(app, "original", order_type="LIMIT", price="71000")
        submit = T.modify_order
    calendar = fake_client.get_market_calendar

    def slow_lookup(country):
        app.safety._now = lambda: 1120.0
        return calendar(country)

    fake_client.get_market_calendar = slow_lookup
    with pytest.raises(GuardrailError, match="expired-confirmation"):
        submit(app, confirmation_token=pv["confirmationToken"])
    assert app.safety.spend_store.current("2026-06-17", "KRW") == 0
    assert not fake_client.place_payloads and not any(c[0] == "modify_order" for c in fake_client.calls)


def test_most_precise_wire_value_cannot_round_down_to_the_cap(app_factory, backend, fake_client):
    from pytossinvest.models import Price
    from pytossinvest_mcp.safety import GuardrailError

    fake_client.get_prices = lambda symbols: [Price(symbol="AAPL", currency="USD", last_price="1")]
    app = app_factory(backend=backend, max_order_amount_usd="1")
    with pytest.raises(GuardrailError, match="order-amount-cap"):
        T.preview_order(app, symbol="AAPL", side="BUY", order_type="LIMIT", quantity="1",
                        price="1.0000000000000000000000000001")


def test_atomic_daily_reservation_keeps_exact_decimal_boundary(app_factory, backend):
    from decimal import Decimal

    app = app_factory(backend=backend)
    store = app.safety.spend_store
    assert store.reserve("2026-06-17", "USD", Decimal("1"), Decimal("1"), "first")
    assert not store.reserve("2026-06-17", "USD", Decimal("1e-28"), Decimal("1"), "over")


def test_slow_audit_cannot_send_after_expiry_or_keep_a_phantom_charge(
        app_factory, backend, fake_client):
    from pytossinvest_mcp.safety import GuardrailError
    app = app_factory(mode="live", allow_live=True, backend=backend, enforce_market_hours=False)
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="1", price="71000")
    write = app.audit.record

    def delayed(event):
        write(event)
        if event["decision"] == "reserved":
            app.safety._now = lambda: 1121.0

    app.audit.record = delayed
    with pytest.raises(GuardrailError, match="expired-confirmation"):
        T.place_order(app, confirmation_token=pv["confirmationToken"])
    assert not fake_client.place_payloads
    assert app.safety.spend_store.current("2026-06-17", "KRW") == 0
    assert app.audit.read_events()[-1]["reservation"] == "released"


def test_expiry_after_uncertain_send_preserves_the_original_charge(
        app_factory, backend, fake_client):
    from pytossinvest_mcp.safety import GuardrailError
    app = app_factory(mode="live", allow_live=True, backend=backend, enforce_market_hours=False)
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="1", price="71000")

    def timeout(**kwargs):
        raise TimeoutError

    fake_client.place_order = timeout
    with pytest.raises(TimeoutError):
        T.place_order(app, confirmation_token=pv["confirmationToken"])
    write = app.audit.record

    def delayed(event):
        write(event)
        if event["decision"] == "reserved":
            app.safety._now = lambda: 1121.0

    app.audit.record = delayed
    with pytest.raises(GuardrailError, match="expired-confirmation"):
        T.place_order(app, confirmation_token=pv["confirmationToken"])
    assert app.safety.spend_store.current("2026-06-17", "KRW") == 71000
    assert app.audit.read_events()[-1]["reservation"] == "kept"


def test_caller_decimal_context_cannot_reduce_order_or_cash_precision(app_factory, backend):
    from decimal import Decimal, localcontext

    app = app_factory(backend=backend, paper_starting_cash="500000")
    with localcontext(prec=4):
        pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                             quantity="3", price="33333")
        assert pv["estimatedNotional"] == "99999"
        T.place_order(app, confirmation_token=pv["confirmationToken"])
        assert app.paper.buying_power("KRW") == Decimal("400001")
        assert app.safety.spend_store.current("2026-06-17", "KRW") == Decimal("99999")
