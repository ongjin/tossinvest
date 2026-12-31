import json
from decimal import Decimal
from pathlib import Path

import pytest

import pytossinvest_mcp.tools as T
from pytossinvest_mcp.safety import GuardrailError
from pytossinvest_mcp.paper import PaperError


def _audit_entries(app):
    lines = Path(app.config.audit_log_path).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_get_order_readiness_paper(app_factory):
    app = app_factory(mode="paper")
    out = T.get_order_readiness(app, "005930")
    assert out["buyingPower"] == "10000000"
    assert out["sellableQuantity"] == "0"


def test_preview_returns_token_and_estimate(app_factory):
    app = app_factory(mode="paper")
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="10", price="70000")
    assert pv["estimatedNotional"] == "700000"
    assert pv["confirmationToken"]
    assert pv["clientOrderId"]


def test_preview_rejected_by_guardrail(app_factory):
    app = app_factory(mode="paper", max_order_amount="100000")
    with pytest.raises(GuardrailError) as e:
        T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                        quantity="10", price="70000")  # 700,000 > 100,000
    assert e.value.code == "order-amount-cap"


def test_place_requires_valid_token(app_factory):
    app = app_factory(mode="paper")
    with pytest.raises(GuardrailError) as e:
        T.place_order(app, confirmation_token="bogus")
    assert e.value.code == "invalid-confirmation"


def test_preview_then_place_fills_paper_and_audits(app_factory):
    app = app_factory(mode="paper")
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="10", price="70000")
    out = T.place_order(app, confirmation_token=pv["confirmationToken"])
    assert out["status"] == "FILLED"
    assert str(app.paper.buying_power("KRW")) == "9300000"  # 10,000,000 - 700,000
    # token now consumed -> second place fails
    with pytest.raises(GuardrailError):
        T.place_order(app, confirmation_token=pv["confirmationToken"])
    # audit log: the preview, the reservation written before the fill, then the fill
    logged = [(e["tool"], e["decision"]) for e in _audit_entries(app)]
    assert logged == [("preview_order", "previewed"), ("place_order", "reserved"),
                      ("place_order", "placed")]


def test_place_live_calls_client_with_string_price(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="10", price="70000")
    out = T.place_order(app, confirmation_token=pv["confirmationToken"])
    assert out["orderId"] == "real-1"
    sent = fake_client.place_payloads[-1]
    assert sent["price"] == "70000"            # string, not number
    assert sent["client_order_id"] == pv["clientOrderId"]


def test_modify_and_cancel_are_live_only(app_factory):
    app = app_factory(mode="paper")
    with pytest.raises(PaperError):
        T.preview_modify(app, "paper-1", order_type="LIMIT", price="71000")
    with pytest.raises(PaperError):
        T.cancel_order(app, "paper-1")


def test_cancel_live_calls_client(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True)
    out = T.cancel_order(app, "real-1")
    assert out["orderId"] == "real-3"
    assert ("cancel_order", "real-1") in fake_client.calls


def test_place_market_paper_no_ref_price_errors_without_corruption(app_factory, fake_client):
    app = app_factory(mode="paper")
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="MARKET", quantity="10")
    # market data momentarily unavailable at place time (it was available at preview)
    fake_client.get_prices = lambda symbols: []
    with pytest.raises(PaperError):
        T.place_order(app, confirmation_token=pv["confirmationToken"])
    # no corrupt zero-price fill happened
    assert app.paper.holdings()["items"] == []
    assert str(app.paper.buying_power("KRW")) == "10000000"


def test_place_audit_records_currency_and_notional(app_factory):
    app = app_factory(mode="paper")
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="10", price="70000")
    T.place_order(app, confirmation_token=pv["confirmationToken"])
    placed = next(e for e in _audit_entries(app) if e["decision"] == "placed")
    assert placed["currency"] == "KRW"
    assert placed["notional"] == "700000"


def test_place_rechecks_daily_limit_after_other_fill(app_factory):
    app = app_factory(mode="paper", daily_order_limit="1000000", max_order_amount="1000000")
    pv1 = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                          quantity="10", price="70000")  # 700,000 (under limit individually)
    pv2 = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                          quantity="10", price="70000")  # 700,000 (also under, at preview time)
    T.place_order(app, confirmation_token=pv1["confirmationToken"])  # records 700,000
    with pytest.raises(GuardrailError) as e:
        T.place_order(app, confirmation_token=pv2["confirmationToken"])  # 1,400,000 > 1,000,000
    assert e.value.code == "daily-limit"
    # token NOT consumed -> still pending (idempotency preserved)
    assert app.safety.consume(pv2["confirmationToken"]).client_order_id == pv2["clientOrderId"]


def test_preview_modify_live_issues_token_with_merged_notional(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")  # qty 10 (orig) * 71000
    assert pv["confirmationToken"]
    assert pv["orderId"] == "real-1"
    assert pv["estimatedNotional"] == "710000"


def test_preview_then_modify_calls_client_and_releases_token(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")
    out = T.modify_order(app, confirmation_token=pv["confirmationToken"])
    assert out["orderId"] == "real-2"
    call = [c for c in fake_client.calls if c[0] == "modify_order"][-1]
    assert call[2]["price"] == "71000"
    with pytest.raises(GuardrailError):  # token released -> second modify fails
        T.modify_order(app, confirmation_token=pv["confirmationToken"])


def test_modify_accrues_delta_to_daily_bucket(app_factory, fake_client):
    from datetime import date
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    # original real-1: 70000 * 10 = 700,000 ; modify price -> 71000 => 710,000 ; delta +10,000
    pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")
    T.modify_order(app, confirmation_token=pv["confirmationToken"])
    day = date(2026, 6, 17).isoformat()
    assert app.safety.spend_store.current(day, "KRW") == Decimal("10000")  # M1: delta accrued


def test_modify_downsize_refunds_nothing(app_factory, fake_client):
    # like a cancel: making an order smaller does not hand today's budget back
    from datetime import date
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    day = date(2026, 6, 17).isoformat()
    app.safety.spend_store.seed(day, "KRW", Decimal("700000"))  # prior bucket
    # original real-1 = 700,000 ; modify down to 60000*10 = 600,000
    pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="60000")
    T.modify_order(app, confirmation_token=pv["confirmationToken"])
    assert app.safety.spend_store.current(day, "KRW") == Decimal("700000")


def test_preview_modify_enforces_per_order_cap(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False,
                      max_order_amount="100000")
    with pytest.raises(GuardrailError) as e:  # 10 * 71000 = 710,000 > 100,000
        T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")
    assert e.value.code == "order-amount-cap"


def test_cancel_records_previous_status(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True)
    T.cancel_order(app, "real-1")
    entry = _audit_entries(app)[-1]
    assert entry["decision"] == "canceled"
    assert entry["previousStatus"] == "PENDING"


def _live_cap_app(app_factory):
    # per-order 1,000,000 (default) / daily 1,000,000: two 600,000 orders cannot both fit
    return app_factory(mode="live", allow_live=True, daily_order_limit="1000000",
                       enforce_market_hours=False)


def _fresh_600k_fits(app):
    spec = app.safety.build_spec(symbol="005930", side="BUY", order_type="LIMIT",
                                 quantity="6", price="100000")
    return app.safety.reserve(spec)


def test_place_rejected_by_toss_releases_reservation(app_factory, fake_client):
    from pytossinvest.errors import BusinessRuleError
    app = _live_cap_app(app_factory)

    def reject(**kwargs):
        raise BusinessRuleError("insufficient-buying-power", "", http_status=422)
    fake_client.place_order = reject

    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="6", price="100000")
    with pytest.raises(BusinessRuleError):
        T.place_order(app, confirmation_token=pv["confirmationToken"])
    assert _fresh_600k_fits(app) is True  # a definite 4xx rejection frees the budget


def test_place_ambiguous_failure_keeps_reservation(app_factory, fake_client):
    from pytossinvest.errors import ServerError
    app = _live_cap_app(app_factory)
    real_place = fake_client.place_order

    def timeout(**kwargs):
        raise ServerError("internal-error", "", http_status=503)  # may or may not have filled
    fake_client.place_order = timeout

    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="6", price="100000")
    with pytest.raises(ServerError):
        T.place_order(app, confirmation_token=pv["confirmationToken"])
    # a second order via a NEW preview must not slip past the cap
    assert _fresh_600k_fits(app) is False

    # retrying the same token is still allowed and counted once
    fake_client.place_order = real_place
    T.place_order(app, confirmation_token=pv["confirmationToken"])
    from datetime import date
    assert app.safety.spend_store.current(date(2026, 6, 17).isoformat(), "KRW") == Decimal("600000")


def test_modify_ambiguous_failure_keeps_reservation(app_factory, fake_client):
    from datetime import date
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)

    def boom(order_id, **kwargs):
        raise RuntimeError("connection reset")  # unknown outcome
    fake_client.modify_order = boom

    # original real-1 = 700,000 ; modify to 71000*10 = 710,000 ; delta +10,000
    pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")
    with pytest.raises(RuntimeError):
        T.modify_order(app, confirmation_token=pv["confirmationToken"])
    assert app.safety.spend_store.current(date(2026, 6, 17).isoformat(), "KRW") == Decimal("10000")


def test_preview_uses_authoritative_currency_from_api(app_factory, fake_client):
    app = app_factory(mode="paper")
    from pytossinvest.models import Price
    # numeric symbol that the API says is actually USD-denominated
    fake_client.get_prices = lambda symbols: [
        Price.model_validate({"symbol": symbols[0], "lastPrice": "100", "currency": "USD"})
    ]
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="1", price="100")
    T.place_order(app, confirmation_token=pv["confirmationToken"])
    placed = next(e for e in _audit_entries(app) if e["decision"] == "placed")
    assert placed["currency"] == "USD"  # authoritative, not symbol-shape KRW


def test_preview_falls_back_to_symbol_shape_when_price_lookup_fails(app_factory, fake_client):
    app = app_factory(mode="paper")
    def boom(symbols):
        raise RuntimeError("market data down")
    fake_client.get_prices = boom
    pv = T.preview_order(app, symbol="AAPL", side="BUY", order_type="LIMIT",
                         quantity="1", price="100")
    T.place_order(app, confirmation_token=pv["confirmationToken"])
    placed = next(e for e in _audit_entries(app) if e["decision"] == "placed")
    assert placed["currency"] == "USD"  # AAPL -> symbol-shape fallback


def test_market_preview_uses_single_price_call(app_factory, fake_client):
    app = app_factory(mode="paper")
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="MARKET", quantity="10")
    assert pv["estimatedNotional"] == "700000"
    n = sum(1 for c in fake_client.calls if c[0] == "get_prices")
    assert n == 1  # currency + ref price share one call


def test_country_for_order_prefers_authoritative_currency():
    # authoritative currency wins over symbol shape
    assert T._country_for_order("BRK.B", "USD") == "US"   # dotted ticker (isalpha False) but USD
    assert T._country_for_order("ABCDE", "KRW") == "KR"   # alpha ticker but KRW
    assert T._country_for_order("AAPL", " usd ") == "US"  # normalized (strip/upper)
    # fall back to symbol shape when currency missing/blank
    assert T._country_for_order("AAPL", None) == "US"
    assert T._country_for_order("005930", None) == "KR"
    assert T._country_for_order("AAPL", "") == "US"
    assert T._country_for_order("BRK.B", None) == "US"  # punctuated US ticker, no quote


def test_market_gate_uses_authoritative_currency_for_country(app_factory, fake_client):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    kst = ZoneInfo("Asia/Seoul")
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=True,
                      now_kst=lambda: datetime(2026, 6, 17, 10, 0, tzinfo=kst))
    # numeric symbol that the API says is USD-denominated -> US market hours
    _, enforce = T._market_gate(app, "005930", currency="USD")
    assert enforce is True
    country = [c for c in fake_client.calls if c[0] == "get_market_calendar"][-1][1]
    assert country == "US"  # authoritative USD, not symbol-shape KR


def test_preview_order_passes_authoritative_currency_to_gate(app_factory, fake_client):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from pytossinvest.models import Price
    kst = ZoneInfo("Asia/Seoul")
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=True,
                      now_kst=lambda: datetime(2026, 6, 17, 10, 0, tzinfo=kst))
    fake_client.get_prices = lambda symbols: [
        Price.model_validate({"symbol": symbols[0], "lastPrice": "100", "currency": "USD"})]
    # open for both KR and US shapes so the gate never rejects -> test asserts only the country queried
    open_cal = {"today": {"regularMarket": {"startTime": "00:00", "endTime": "23:59"},
                          "integrated": {"regularMarket": {"startTime": "00:00", "endTime": "23:59"}}}}
    def cal(country, date=None):
        fake_client.calls.append(("get_market_calendar", country))
        return open_cal
    fake_client.get_market_calendar = cal
    T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                    quantity="1", price="100")
    country = [c for c in fake_client.calls if c[0] == "get_market_calendar"][-1][1]
    assert country == "US"  # numeric symbol but API currency USD -> US hours


def test_a_modify_token_cannot_place_a_new_order(app_factory, fake_client):
    # it reserves only the modify delta, so placing with it would dodge the daily cap
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")
    with pytest.raises(GuardrailError) as e:
        T.place_order(app, confirmation_token=pv["confirmationToken"])
    assert e.value.code == "wrong-token"
    assert fake_client.place_payloads == []
    T.modify_order(app, confirmation_token=pv["confirmationToken"])  # still valid where it belongs


def test_a_place_token_cannot_modify(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="1", price="70000")
    with pytest.raises(GuardrailError) as e:
        T.modify_order(app, confirmation_token=pv["confirmationToken"])
    assert e.value.code == "wrong-token"


def test_cancel_order_respects_the_deny_list(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True, deny_symbols=["005930"])
    with pytest.raises(GuardrailError) as e:
        T.cancel_order(app, "real-1")   # real-1 is a 005930 order
    assert e.value.code == "symbol-denied"
    assert not [c for c in fake_client.calls if c[0] == "cancel_order"]


def _place_600k_failing_with(app, fake_client, *errors):
    """Preview one 600,000 order, then place it once per error with the same token."""
    attempts = iter(errors)

    def fail(**kwargs):
        raise next(attempts)
    fake_client.place_order = fail

    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="6", price="100000")
    for error in errors:
        with pytest.raises(type(error)):
            T.place_order(app, confirmation_token=pv["confirmationToken"])


def test_request_in_progress_keeps_reservation(app_factory, fake_client):
    # 409 request-in-progress: the same clientOrderId is still being processed and may fill
    from pytossinvest.errors import ConflictError
    app = _live_cap_app(app_factory)

    _place_600k_failing_with(
        app, fake_client, ConflictError("request-in-progress", "", http_status=409))

    assert _fresh_600k_fits(app) is False


def test_refusal_of_a_retry_keeps_a_reservation_whose_first_attempt_is_unknown(
        app_factory, fake_client):
    # the first attempt may have filled; a 401 on the retry never reached order handling,
    # so it proves nothing about the first
    from pytossinvest.errors import AuthError, ServerError
    app = _live_cap_app(app_factory)

    _place_600k_failing_with(
        app, fake_client,
        ServerError("internal-error", "", http_status=503),
        AuthError("token-revoked", "", http_status=401),
    )

    assert _fresh_600k_fits(app) is False


def test_refusal_of_a_first_attempt_still_releases(app_factory, fake_client):
    from pytossinvest.errors import AuthError
    app = _live_cap_app(app_factory)

    _place_600k_failing_with(app, fake_client, AuthError("token-revoked", "", http_status=401))

    assert _fresh_600k_fits(app) is True


def test_modify_refusal_after_an_unknown_outcome_keeps_reservation(app_factory, fake_client):
    # the first modify may have applied (+10,000) before the order filled; "already-filled"
    # on the retry does not undo it
    from datetime import date
    from pytossinvest.errors import ConflictError
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    attempts = iter([RuntimeError("connection reset"),
                     ConflictError("already-filled", "", http_status=409)])

    def fail(order_id, **kwargs):
        raise next(attempts)
    fake_client.modify_order = fail

    pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")
    with pytest.raises(RuntimeError):
        T.modify_order(app, confirmation_token=pv["confirmationToken"])
    with pytest.raises(ConflictError):
        T.modify_order(app, confirmation_token=pv["confirmationToken"])

    assert app.safety.spend_store.current(date(2026, 6, 17).isoformat(), "KRW") == Decimal("10000")


def test_downsizing_an_order_never_counted_here_frees_no_budget(app_factory, fake_client):
    # An order placed in the app was never counted by this server. If shrinking it through
    # the MCP lowered today's total, new orders could go out past the cap.
    app = _live_cap_app(app_factory)  # daily cap 1,000,000
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="6", price="100000")
    T.place_order(app, confirmation_token=pv["confirmationToken"])  # counted: 600,000

    # the app order: 70000 x 10 = 700,000 -> 10000 x 10 = 100,000
    pm = T.preview_modify(app, "app-order", order_type="LIMIT", price="10000")
    T.modify_order(app, confirmation_token=pm["confirmationToken"])

    assert _fresh_600k_fits(app) is False  # 600,000 + 600,000 > 1,000,000


def test_unreadable_success_response_keeps_reservation(app_factory, fake_client):
    # the SDK raises for a 200 it cannot read, but a 200 means the broker took the order
    from pytossinvest.errors import TossInvestError
    app = _live_cap_app(app_factory)

    _place_600k_failing_with(
        app, fake_client, TossInvestError("missing-result", "", http_status=200))

    assert _fresh_600k_fits(app) is False


def _audit_failing_on(app, decision):
    """Make the audit log fail for one kind of event, as a full disk or a redis blip would."""
    record = app.audit.record

    def failing(event):
        if event.get("decision") == decision:
            raise OSError("No space left on device")
        record(event)
    app.audit.record = failing


def _preview_600k(app):
    return T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                           quantity="6", price="100000")["confirmationToken"]


def test_order_is_not_sent_when_its_reservation_cannot_be_logged(app_factory, fake_client):
    # the log line written before sending is what a restart restores the reservation from
    app = _live_cap_app(app_factory)
    token = _preview_600k(app)
    _audit_failing_on(app, "reserved")

    with pytest.raises(GuardrailError, match="state-unavailable"):
        T.place_order(app, confirmation_token=token)

    assert fake_client.place_payloads == []
    assert _fresh_600k_fits(app) is True  # nothing was sent, so nothing stays counted


def test_a_placed_order_is_returned_even_if_recording_it_fails(app_factory, fake_client):
    # raising here would tell the caller the order failed; its natural answer is a new
    # preview and a second real order
    app = _live_cap_app(app_factory)
    token = _preview_600k(app)
    _audit_failing_on(app, "placed")

    result = T.place_order(app, confirmation_token=token)

    assert result["orderId"] == "real-1"
    assert "No space left on device" in result["warning"]
    assert _fresh_600k_fits(app) is False  # still counted


def test_a_placed_order_is_returned_even_if_the_token_cannot_be_cleared(app_factory, fake_client):
    app = _live_cap_app(app_factory)
    token = _preview_600k(app)

    def unreachable(token):
        raise ConnectionError("store is down")
    app.safety.token_store.delete = unreachable

    result = T.place_order(app, confirmation_token=token)

    assert result["orderId"] == "real-1"
    assert "warning" in result
    assert len(fake_client.place_payloads) == 1


def test_a_modified_order_is_returned_even_if_recording_it_fails(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")
    _audit_failing_on(app, "modified")

    result = T.modify_order(app, confirmation_token=pv["confirmationToken"])

    assert result["orderId"] == "real-2"
    assert "warning" in result


def test_the_broker_error_is_what_surfaces_when_logging_it_fails(app_factory, fake_client):
    from pytossinvest.errors import BusinessRuleError
    app = _live_cap_app(app_factory)
    token = _preview_600k(app)
    _audit_failing_on(app, "error")

    def reject(**kwargs):
        raise BusinessRuleError("insufficient-buying-power", "", http_status=422)
    fake_client.place_order = reject

    with pytest.raises(BusinessRuleError):
        T.place_order(app, confirmation_token=token)


class _ProcessDied(BaseException):
    """Stands in for the server being killed while a call is in flight."""


@pytest.mark.parametrize("outcome", ["unknown", "died"])
def test_a_restart_restores_a_reservation_that_never_settled(app_factory, fake_client, outcome):
    from datetime import datetime, timezone
    from pytossinvest.errors import ServerError
    from pytossinvest_mcp.audit import AuditLog

    def app_on_the_same_audit_log():
        app = _live_cap_app(app_factory)
        app.audit = AuditLog(app.config.audit_log_path,
                             now=lambda: datetime(2026, 6, 17, 1, 0, tzinfo=timezone.utc))
        return app

    app = app_on_the_same_audit_log()
    token = _preview_600k(app)

    def fail(**kwargs):
        if outcome == "died":
            raise _ProcessDied()
        raise ServerError("internal-error", "", http_status=503)  # may have filled
    fake_client.place_order = fail
    with pytest.raises((ServerError, _ProcessDied)):
        T.place_order(app, confirmation_token=token)

    restarted = app_on_the_same_audit_log()  # memory stores start empty
    restarted.safety.restore_spend(restarted.audit.read_events())

    assert _fresh_600k_fits(restarted) is False


def test_paper_retry_that_fails_keeps_the_reservation_of_a_fill_that_happened(app_factory, fake_client):
    # the fill went through but the token could not be cleared, so the same token is retried;
    # a failure of that retry says nothing about the fill
    app = app_factory(mode="paper", daily_order_limit="1000000")
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="MARKET", quantity="6")
    delete = app.safety.token_store.delete

    def unreachable(token):
        raise ConnectionError("store is down")
    app.safety.token_store.delete = unreachable
    first = T.place_order(app, confirmation_token=pv["confirmationToken"])
    assert first["status"] == "FILLED" and "warning" in first
    app.safety.token_store.delete = delete

    fake_client.get_prices = lambda symbols: []  # no reference price for the MARKET retry
    with pytest.raises(PaperError):
        T.place_order(app, confirmation_token=pv["confirmationToken"])

    from datetime import date
    assert app.safety.spend_store.current(date(2026, 6, 17).isoformat(), "KRW") == Decimal("420000")


def test_paper_fill_interrupted_by_a_store_failure_keeps_its_reservation(app_factory):
    # with the paper state in redis the fill may have been saved before the failure
    app = app_factory(mode="paper", daily_order_limit="1000000")
    pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                         quantity="6", price="100000")

    def saved_then_lost_connection(**kwargs):
        raise ConnectionError("redis went away after the write")
    app.paper.place = saved_then_lost_connection

    with pytest.raises(ConnectionError):
        T.place_order(app, confirmation_token=pv["confirmationToken"])

    assert _fresh_600k_fits(app) is False


def test_the_broker_error_surfaces_when_the_reservation_cannot_be_released(app_factory, fake_client):
    from pytossinvest.errors import BusinessRuleError
    app = _live_cap_app(app_factory)
    token = _preview_600k(app)

    def reject(**kwargs):
        raise BusinessRuleError("insufficient-buying-power", "", http_status=422)
    fake_client.place_order = reject

    def unreachable(*args, **kwargs):
        raise ConnectionError("store is down")
    app.safety.spend_store.release = unreachable

    with pytest.raises(BusinessRuleError):
        T.place_order(app, confirmation_token=token)

    last = _audit_entries(app)[-1]
    assert (last["decision"], last["reservation"]) == ("error", "kept")


def test_retry_whose_reservation_cannot_be_logged_keeps_the_earlier_reservation(
        app_factory, fake_client):
    # the first attempt may have filled; failing to log the retry must not release it
    from pytossinvest.errors import ServerError
    app = _live_cap_app(app_factory)
    token = _preview_600k(app)

    def unknown(**kwargs):
        raise ServerError("internal-error", "", http_status=503)
    fake_client.place_order = unknown
    with pytest.raises(ServerError):
        T.place_order(app, confirmation_token=token)

    _audit_failing_on(app, "reserved")
    with pytest.raises(GuardrailError, match="state-unavailable"):
        T.place_order(app, confirmation_token=token)

    assert _fresh_600k_fits(app) is False


# --- send deadline: every attempt of a token re-uses one clientOrderId, which the broker
# --- deduplicates for 10 minutes only

def test_order_is_sent_with_the_time_left_before_the_broker_forgets_its_key(app_factory, fake_client):
    app = _live_cap_app(app_factory)  # the test clock stands at 1000.0
    token = _preview_600k(app)
    app.safety._now = lambda: 1100.0  # 100s after the preview

    T.place_order(app, confirmation_token=token)

    # 600s window - 30s margin - 100s already gone
    assert fake_client.place_payloads[-1]["send_within"] == 470.0


def _out_of_time(**kwargs):
    from pytossinvest.errors import SendDeadlineError
    raise SendDeadlineError("send-deadline-exceeded", "")


def test_first_attempt_that_ran_out_of_time_before_sending_releases(app_factory, fake_client):
    # the SDK gave up before sending, and whatever it sent earlier in that call was refused
    app = _live_cap_app(app_factory)
    token = _preview_600k(app)
    fake_client.place_order = _out_of_time

    with pytest.raises(GuardrailError, match="send-deadline-exceeded"):
        T.place_order(app, confirmation_token=token)

    assert _fresh_600k_fits(app) is True


def test_retry_that_ran_out_of_time_keeps_the_earlier_reservation(app_factory, fake_client):
    from pytossinvest.errors import ServerError
    app = _live_cap_app(app_factory)
    token = _preview_600k(app)

    def unknown(**kwargs):
        raise ServerError("internal-error", "", http_status=503)  # may have filled
    fake_client.place_order = unknown
    with pytest.raises(ServerError):
        T.place_order(app, confirmation_token=token)

    fake_client.place_order = _out_of_time
    with pytest.raises(GuardrailError, match="send-deadline-exceeded") as refused:
        T.place_order(app, confirmation_token=token)

    assert _fresh_600k_fits(app) is False
    # the caller's reflex is a fresh preview, which would be a second order if the first
    # attempt filled: it is told to look first
    assert "list_orders" in str(refused.value)


def test_readiness_uses_quote_currency_when_omitted(app_factory, fake_client, monkeypatch):
    from pytossinvest.models import Price

    def usd_prices(symbols):
        return [Price(symbol=s, last_price="10", currency="USD") for s in symbols]

    monkeypatch.setattr(fake_client, "get_prices", usd_prices)
    app = app_factory(mode="paper", client_id="test", client_secret="test")
    assert T.get_order_readiness(app, "005930")["buyingPower"] == "1000000"
    assert T.get_order_readiness(app, "AAPL", currency="KRW")["buyingPower"] == "10000000"

    monkeypatch.setattr(fake_client, "get_prices", lambda symbols: [])
    live = app_factory(mode="live", allow_live=True)
    assert T.get_order_readiness(live, "BRK.B")["buyingPower"]["currency"] == "USD"


def test_readiness_paper_without_keys_stays_offline(app_factory, fake_client):
    app = app_factory(mode="paper", client_id="", client_secret="")
    out = T.get_order_readiness(app, "AAPL")
    assert not fake_client.calls
    assert (out["currency"], out["buyingPower"]) == ("USD", "1000000")


@pytest.mark.parametrize("operation", ["place", "modify"])
def test_hours_checked_again_at_confirmation(app_factory, fake_client, operation):
    app = app_factory(mode="live", allow_live=True)
    if operation == "place":
        pv = T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT",
                             quantity="1", price="71000")
        execute = T.place_order
    else:
        pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")
        execute = T.modify_order
    closing = app.now_kst().replace(hour=15, minute=30)
    app.now_kst = lambda: closing
    with pytest.raises(GuardrailError, match="market-closed"):
        execute(app, confirmation_token=pv["confirmationToken"])
    assert not fake_client.place_payloads
    assert not any(c[0] == "modify_order" for c in fake_client.calls)
    assert [e["decision"] for e in app.audit.read_events()] == [
        "previewed" if operation == "place" else "modify_previewed"
    ]


def test_us_modify_uses_original_quantity_for_cap_only(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    fake_client.get_order = lambda oid: dict(orderId=oid, symbol="AAPL", side="BUY",
                                             price="100", quantity="3", currency="USD")
    fake_client.get_prices = lambda symbols: []
    preview = T.preview_modify(app, "us", order_type="LIMIT", price="105")
    assert preview["estimatedNotional"] == "315"
    T.modify_order(app, confirmation_token=preview["confirmationToken"])
    assert fake_client.calls[-1][2].get("quantity") is None
    assert app.safety.spend_store.current("2026-06-17", "USD") == Decimal("15")
    with pytest.raises(GuardrailError, match="invalid-order-params"):
        T.preview_modify(app, "us", order_type="LIMIT", quantity="2", price="101")


def test_market_modify_uses_quote_instead_of_old_limit_price(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False)
    fake_client.get_order = lambda oid: dict(orderId=oid, symbol="005930", side="BUY",
                                             price="62000", quantity="3")
    preview = T.preview_modify(app, "kr", order_type="MARKET")
    assert preview["estimatedNotional"] == "210000"
    T.modify_order(app, confirmation_token=preview["confirmationToken"])
    assert fake_client.calls[-1][2].get("price") is None
    assert fake_client.calls[-1][2]["quantity"] == "3"
    assert app.safety.spend_store.current("2026-06-17", "KRW") == Decimal("24000")


@pytest.mark.parametrize("params", [
    dict(order_type="MARKET", price="1", quantity="1"),
    dict(order_type="LIMIT", order_amount="10"),
    dict(order_type="MARKET", order_amount="10"),  # KRW
])
def test_preview_rejects_inconsistent_order_fields(app_factory, params):
    app = app_factory()
    with pytest.raises(GuardrailError, match="invalid-order-params"):
        T.preview_order(app, symbol="005930", side="BUY", **params)
    assert not app.audit.read_events()


@pytest.mark.parametrize("last", ["0", "-1"])
def test_market_preview_requires_positive_quote(app_factory, fake_client, last):
    from pytossinvest.models import Price
    fake_client.get_prices = lambda symbols: [Price(symbol="005930", last_price=last, currency="KRW")]
    with pytest.raises(GuardrailError, match="invalid-order-value"):
        T.preview_order(app_factory(), symbol="005930", side="BUY", order_type="MARKET", quantity="1")


def test_preview_maps_unavailable_daily_counter_to_guardrail(app_factory):
    app = app_factory()

    def disconnected(*args):
        raise ConnectionError("connection lost")

    app.safety.spend_store.current = disconnected
    with pytest.raises(GuardrailError, match="state-unavailable"):
        T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT", quantity="1", price="1")


@pytest.mark.parametrize("symbol, currency", [("AAPL", "KRW"), ("005930", "USD")])
def test_market_confirmation_requires_same_symbol_and_currency(app_factory, fake_client, symbol, currency):
    from pytossinvest.models import Price
    app = _live_cap_app(app_factory)
    token = T.preview_order(app, symbol="005930", side="BUY", order_type="MARKET",
                            quantity="1")["confirmationToken"]
    fake_client.get_prices = lambda symbols: [Price(symbol=symbol, currency=currency, last_price="9")]
    with pytest.raises(GuardrailError, match="quote-mismatch"):
        T.place_order(app, confirmation_token=token)
    assert not fake_client.place_payloads


@pytest.mark.parametrize("conditional", [False, True])
def test_read_only_direct_cancellation_never_reaches_broker(app_factory, fake_client, conditional):
    from pytossinvest_mcp import conditional as co
    app = app_factory(mode="read_only")
    cancel = co.cancel_conditional_order if conditional else T.cancel_order
    with pytest.raises(GuardrailError, match="read-only"):
        cancel(app, "some-id")
    assert not fake_client.calls


def test_read_only_direct_preview_has_no_side_effects(app_factory, fake_client):
    app = app_factory(mode="read_only")
    with pytest.raises(GuardrailError, match="read-only"):
        T.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT", quantity="1", price="1")
    assert not fake_client.calls and not app.audit.read_events()


@pytest.mark.parametrize("conditional", [False, True])
def test_cancel_success_with_unavailable_audit_returns_warning(app_factory, conditional):
    from pytossinvest_mcp import conditional as co
    app = _live_cap_app(app_factory)
    _audit_failing_on(app, "canceled")
    cancel = co.cancel_conditional_order if conditional else T.cancel_order
    result = cancel(app, "id")
    assert result.get("canceled") if conditional else result["orderId"] == "real-3"
    assert "warning" in result


def test_preview_logging_failure_discards_the_unused_token(app_factory):
    app = _live_cap_app(app_factory)
    _audit_failing_on(app, "previewed")
    with pytest.raises(GuardrailError, match="state-unavailable"):
        _preview_600k(app)
    assert not app.safety.token_store._d


def test_modify_rechecks_daily_counter_before_execution(app_factory, fake_client):
    app = _live_cap_app(app_factory)
    pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")

    def unavailable(*args):
        raise ConnectionError("counter unavailable")

    app.safety.spend_store.current = unavailable
    with pytest.raises(GuardrailError, match="state-unavailable"):
        T.modify_order(app, confirmation_token=pv["confirmationToken"])
    assert not any(c[0] == "modify_order" for c in fake_client.calls)


def test_modify_retry_at_daily_limit_counts_the_held_delta_once(app_factory, fake_client):
    app = app_factory(mode="live", allow_live=True, enforce_market_hours=False, daily_order_limit="10000")
    pv = T.preview_modify(app, "real-1", order_type="LIMIT", price="71000")
    saved = fake_client.modify_order

    def unknown(*args, **kwargs):
        raise TimeoutError

    fake_client.modify_order = unknown
    with pytest.raises(TimeoutError):
        T.modify_order(app, confirmation_token=pv["confirmationToken"])
    fake_client.modify_order = saved
    T.modify_order(app, confirmation_token=pv["confirmationToken"])
    assert app.safety.spend_store.current("2026-06-17", "KRW") == Decimal("10000")


def test_internal_quote_errors_do_not_silently_change_the_order_currency(app_factory, fake_client):
    def broken_feed(symbols):
        raise AttributeError("malformed feed adapter")

    fake_client.get_prices = broken_feed
    app = _live_cap_app(app_factory)
    with pytest.raises(AttributeError):
        _preview_600k(app)
    assert not app.audit.read_events()


def test_failed_reservation_sync_is_released_on_restart(app_factory, fake_client, monkeypatch):
    import os

    app = _live_cap_app(app_factory)
    token = _preview_600k(app)

    def fail_sync(fd):
        raise OSError("fsync failed after append")

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(GuardrailError, match="state-unavailable"):
        T.place_order(app, confirmation_token=token)
    assert not fake_client.place_payloads
    assert app.safety.spend_store.current("2026-06-17", "KRW") == 0
    restarted = _live_cap_app(app_factory)
    restarted.safety.restore_spend(restarted.audit.iter_events())
    assert restarted.safety.spend_store.current("2026-06-17", "KRW") == 0


def test_lost_response_does_not_encourage_duplicate_preview(app_factory, fake_client):
    app = _live_cap_app(app_factory)
    token = _preview_600k(app)
    T.place_order(app, confirmation_token=token)  # response lost en route to the caller
    with pytest.raises(GuardrailError, match="list_orders") as stopped:
        T.place_order(app, confirmation_token=token)
    assert stopped.value.code == "invalid-confirmation"
    assert len(fake_client.place_payloads) == 1


@pytest.mark.parametrize("operation", ["place", "modify"])
def test_failed_final_token_read_does_not_charge_unsent_order(
        operation, app_factory, fake_client, monkeypatch):
    app = _live_cap_app(app_factory)
    if operation == "place":
        token = _preview_600k(app)
        submit = T.place_order
    else:
        token = T.preview_modify(app, "orig", order_type="LIMIT", price="71000")["confirmationToken"]
        submit = T.modify_order

    def unavailable(token):
        raise ConnectionError("cannot read confirmation")

    record = app.audit.record

    def disconnect_after_reserving(event):
        record(event)
        if event["decision"] == "reserved":
            monkeypatch.setattr(app.safety.token_store, "get", unavailable)

    monkeypatch.setattr(app.audit, "record", disconnect_after_reserving)
    with pytest.raises(GuardrailError, match="state-unavailable"):
        submit(app, confirmation_token=token)
    assert not fake_client.place_payloads and not any(c[0] == "modify_order" for c in fake_client.calls)
    assert app.safety.spend_store.current("2026-06-17", "KRW") == 0
    assert app.audit.read_events()[-1]["reservation"] == "released"


def test_missing_modify_receipt_keeps_token_and_delta_without_reporting_success(
        app_factory, fake_client, monkeypatch):
    import httpx
    from pytossinvest import TossInvestClient, TossInvestError

    app = _live_cap_app(app_factory)
    preview = T.preview_modify(app, "o1", order_type="LIMIT", price="71000")
    token = preview["confirmationToken"]
    with TossInvestClient("cid", "secret", account_seq=1) as client:
        monkeypatch.setattr(client._token, "get_token", lambda: "tok")
        monkeypatch.setattr(client._http, "request", lambda *a, **kw: httpx.Response(200, json={"result": {}}))
        fake_client.modify_order = client.modify_order
        with pytest.raises(TossInvestError, match="list_orders"):
            T.modify_order(app, confirmation_token=token)
    assert app.safety.consume(token).modify_order_id == "o1"
    assert app.safety.spend_store.current("2026-06-17", "KRW") == Decimal("10000")
    events = app.audit.read_events()
    assert events[-1]["reservation"] == "kept"
    assert not any(e["decision"] == "modified" for e in events)


@pytest.mark.parametrize("prior_timeout,expected", [(False, "0"), (True, "600000")])
def test_missing_credentials_only_release_a_first_unsent_attempt(
        app_factory, fake_client, monkeypatch, prior_timeout, expected):
    from pytossinvest import OAuthError, TossInvestClient

    app = _live_cap_app(app_factory)
    token = _preview_600k(app)
    if prior_timeout:
        def timeout(**kwargs):
            raise TimeoutError

        fake_client.place_order = timeout
        with pytest.raises(TimeoutError):
            T.place_order(app, confirmation_token=token)

    with TossInvestClient("", "", account_seq=1, base_url="https://broker.example.test") as client:
        monkeypatch.setattr(client._http, "send", lambda *a, **kw: pytest.fail("unexpected request"))
        fake_client.place_order = client.place_order
        with pytest.raises(OAuthError, match="missing-credentials"):
            T.place_order(app, confirmation_token=token)
    assert app.safety.spend_store.current("2026-06-17", "KRW") == Decimal(expected)
