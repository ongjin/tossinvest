from datetime import date
from decimal import Decimal

import pytest

from pytossinvest_mcp.config import Settings
from pytossinvest_mcp.safety import SafetyManager, GuardrailError
from pytossinvest_mcp.stores import MemoryTokenStore, MemorySpendStore


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt


def _mgr(clock, **overrides):
    s = Settings(_env_file=None, confirmation_ttl_sec=120, **overrides)
    return SafetyManager(
        s, now=clock, today=lambda: date(2026, 6, 17),
        token_store=MemoryTokenStore(), spend_store=MemorySpendStore(),
    )


def _spec(m):
    return m.build_spec(symbol="005930", side="BUY", order_type="LIMIT",
                        quantity="10", price="70000")


def test_issue_then_consume_returns_spec():
    clock = Clock()
    m = _mgr(clock)
    spec = _spec(m)
    token = m.issue_token(spec)
    got = m.consume(token)
    assert got.client_order_id == spec.client_order_id


def test_unknown_token_rejected():
    m = _mgr(Clock())
    with pytest.raises(GuardrailError) as e:
        m.consume("does-not-exist")
    assert e.value.code == "invalid-confirmation"


def test_expired_token_rejected():
    clock = Clock()
    m = _mgr(clock)
    token = m.issue_token(_spec(m))
    clock.advance(121)  # ttl is 120
    with pytest.raises(GuardrailError) as e:
        m.consume(token)
    assert e.value.code == "expired-confirmation"


def test_finalize_consumes_token_and_records_spend():
    clock = Clock()
    m = _mgr(clock, daily_order_limit="999999999")
    spec = _spec(m)
    token = m.issue_token(spec)
    m.consume(token)
    # reserve (before execute) + commit (after success) replaces finalize
    assert m.reserve(spec) is True
    m.commit(token)
    # second consume fails: token gone (no double-fire)
    with pytest.raises(GuardrailError) as e:
        m.consume(token)
    assert e.value.code == "invalid-confirmation"
    # spend was recorded toward the daily cap
    day = date(2026, 6, 17).isoformat()
    assert m.spend_store.current(day, "KRW") == Decimal("700000")


def test_failed_place_leaves_token_for_idempotent_retry():
    clock = Clock()
    m = _mgr(clock)
    spec = _spec(m)
    token = m.issue_token(spec)
    # simulate place attempt that consumes (validates) but does NOT commit (failed)
    first = m.consume(token)
    # retry: same token still valid, same clientOrderId reused
    second = m.consume(token)
    assert first.client_order_id == second.client_order_id


def _live_mgr(clock, **overrides):
    s = Settings(_env_file=None, mode="live", allow_live=True,
                 confirmation_ttl_sec=120, **overrides)
    return SafetyManager(
        s, now=clock, today=lambda: date(2026, 6, 17),
        token_store=MemoryTokenStore(), spend_store=MemorySpendStore(),
    )


def test_live_min_delay_blocks_immediate_consume_then_allows():
    clock = Clock()
    m = _live_mgr(clock, live_confirm_min_delay_sec=5)
    token = m.issue_token(_spec(m))
    with pytest.raises(GuardrailError) as e:
        m.consume(token)  # 0s since issue, < 5
    assert e.value.code == "confirm-too-soon"
    clock.advance(5)
    assert m.consume(token).client_order_id  # now allowed


def test_min_delay_off_by_default_even_in_live():
    clock = Clock()
    m = _live_mgr(clock)  # live_confirm_min_delay_sec defaults 0
    token = m.issue_token(_spec(m))
    assert m.consume(token).client_order_id  # immediate consume OK


def test_record_spend_floors_at_zero():
    clock = Clock()
    m = _mgr(clock, daily_order_limit="999999999")
    day = date(2026, 6, 17).isoformat()
    m.spend_store.seed(day, "KRW", Decimal("100000"))
    m.spend_store.seed(day, "KRW", Decimal("-300000"))  # over-credit (modify downsize)
    assert m.spend_store.current(day, "KRW") == Decimal("0")  # floored, never negative


def test_restore_spend_sums_todays_placed_by_currency():
    s = Settings(_env_file=None)
    m = SafetyManager(
        s, now=lambda: 1000.0, today=lambda: date(2026, 6, 17),
        token_store=MemoryTokenStore(), spend_store=MemorySpendStore(),
    )
    events = [
        {"ts": "2026-06-17T01:00:00+00:00", "decision": "placed", "notional": "700000", "currency": "KRW"},
        {"ts": "2026-06-16T20:00:00+00:00", "decision": "placed", "notional": "300000", "currency": "KRW"},  # UTC yday -> KST 05:00 06-17 = today
        {"ts": "2026-06-16T10:00:00+00:00", "decision": "placed", "notional": "999999", "currency": "KRW"},  # KST 19:00 06-16 = yesterday -> skip
        {"ts": "2026-06-17T02:00:00+00:00", "decision": "placed", "notional": "100", "currency": "USD"},
        {"ts": "2026-06-17T03:00:00+00:00", "decision": "previewed", "notional": "50000", "currency": "KRW"},  # not placed -> skip
    ]
    m.restore_spend(events)
    day = date(2026, 6, 17).isoformat()
    assert m.spend_store.current(day, "KRW") == Decimal("1000000")  # 700,000 + 300,000
    assert m.spend_store.current(day, "USD") == Decimal("100")


def test_restore_spend_skips_malformed_events_without_crashing():
    s = Settings(_env_file=None)
    m = SafetyManager(
        s, now=lambda: 1000.0, today=lambda: date(2026, 6, 17),
        token_store=MemoryTokenStore(), spend_store=MemorySpendStore(),
    )
    events = [
        {"ts": "2026-06-17T01:00:00+00:00", "decision": "placed", "notional": "700000", "currency": "KRW"},
        {"ts": "2026-06-17T02:00:00+00:00", "decision": "placed", "notional": "abc", "currency": "KRW"},  # bad value
        [1, 2, 3],  # non-dict line
        {"ts": "2026-06-17T03:00:00+00:00", "decision": "placed", "notional": "300000", "currency": "KRW"},
    ]
    m.restore_spend(events)  # must not raise
    day = date(2026, 6, 17).isoformat()
    assert m.spend_store.current(day, "KRW") == Decimal("1000000")  # 700,000 + 300,000; bad ones skipped


def test_restore_spend_includes_modify_deltas():
    s = Settings(_env_file=None)
    m = SafetyManager(
        s, now=lambda: 1000.0, today=lambda: date(2026, 6, 17),
        token_store=MemoryTokenStore(), spend_store=MemorySpendStore(),
    )
    events = [
        {"ts": "2026-06-17T01:00:00+00:00", "decision": "placed", "notional": "700000", "currency": "KRW"},
        {"ts": "2026-06-17T02:00:00+00:00", "decision": "modified", "notional": "10000", "currency": "KRW"},
    ]
    m.restore_spend(events)
    day = date(2026, 6, 17).isoformat()
    assert m.spend_store.current(day, "KRW") == Decimal("710000")  # placed + modify delta


def test_restore_spend_floors_negative_modify_deltas():
    s = Settings(_env_file=None)
    m = SafetyManager(
        s, now=lambda: 1000.0, today=lambda: date(2026, 6, 17),
        token_store=MemoryTokenStore(), spend_store=MemorySpendStore(),
    )
    events = [
        {"ts": "2026-06-17T01:00:00+00:00", "decision": "placed", "notional": "100000", "currency": "KRW"},
        {"ts": "2026-06-17T02:00:00+00:00", "decision": "modified", "notional": "-300000", "currency": "KRW"},
    ]
    m.restore_spend(events)
    day = date(2026, 6, 17).isoformat()
    assert m.spend_store.current(day, "KRW") == Decimal("0")  # floored, not negative


def test_restore_spend_counts_reservations_that_never_settled():
    # 'reserved' is logged before a call is sent. Unless a later event says the reservation
    # was released, it still stands: the call may have executed (unknown outcome), or the
    # process died before it could log anything else.
    s = Settings(_env_file=None)
    m = SafetyManager(
        s, now=lambda: 1000.0, today=lambda: date(2026, 6, 17),
        token_store=MemoryTokenStore(), spend_store=MemorySpendStore(),
    )
    ts = "2026-06-17T01:00:00+00:00"
    events = [
        {"ts": ts, "decision": "reserved", "clientOrderId": "died-mid-call", "notional": "600000", "currency": "KRW"},
        {"ts": ts, "decision": "reserved", "clientOrderId": "unknown-outcome", "notional": "100000", "currency": "KRW"},
        {"ts": ts, "decision": "error", "clientOrderId": "unknown-outcome", "reservation": "kept"},
        {"ts": ts, "decision": "reserved", "clientOrderId": "refused", "notional": "50000", "currency": "KRW"},
        {"ts": ts, "decision": "error", "clientOrderId": "refused", "reservation": "released"},
        {"ts": ts, "decision": "reserved", "clientOrderId": "went-through", "notional": "70000", "currency": "KRW"},
        {"ts": ts, "decision": "placed", "clientOrderId": "went-through", "notional": "70000", "currency": "KRW"},
    ]

    m.restore_spend(events)

    # 600,000 + 100,000 + 70,000 (counted once); the refused 50,000 is gone
    assert m.spend_store.current(date(2026, 6, 17).isoformat(), "KRW") == Decimal("770000")


def test_restore_spend_survives_a_damaged_client_order_id():
    s = Settings(_env_file=None)
    m = SafetyManager(
        s, now=lambda: 1000.0, today=lambda: date(2026, 6, 17),
        token_store=MemoryTokenStore(), spend_store=MemorySpendStore(),
    )
    ts = "2026-06-17T01:00:00+00:00"
    events = [
        {"ts": ts, "decision": "placed", "clientOrderId": {}, "notional": "100", "currency": "KRW"},
        {"ts": ts, "decision": "error", "clientOrderId": ["x"], "reservation": "released"},
        {"ts": ts, "decision": "placed", "clientOrderId": "ok", "notional": "200", "currency": "KRW"},
    ]

    m.restore_spend(events)  # must not raise: a damaged line never blocks boot

    assert m.spend_store.current(date(2026, 6, 17).isoformat(), "KRW") == Decimal("300")


def test_confirmation_expires_at_ttl_boundary():
    clock = Clock()
    m = _mgr(clock)
    token = m.issue_token(_spec(m))
    clock.advance(120)
    with pytest.raises(GuardrailError, match="expired-confirmation"):
        m.consume(token)


def test_bad_currency_or_timestamp_cannot_break_restoration():
    m = _mgr(Clock())
    event = dict(ts="2026-06-17T01:00:00+00:00", decision="reserved", notional="42")
    m.restore_spend([dict(event, currency=[]), dict(event, ts="9999-12-31T23:30:00Z"), event])
    assert m.spend_store.current("2026-06-17", "KRW") == Decimal("42")


def test_restore_charges_the_reservation_day_when_results_arrive_after_midnight():
    m = _mgr(Clock())
    reservation = dict(decision="reserved", clientOrderId="before", notional="10",
                       spendDay="2026-06-17", ts="2026-06-17T15:00:01Z")
    yesterday = dict(reservation, spendDay="2026-06-16", clientOrderId="another",
                     decision="placed", ts="2026-06-16T15:00:02Z", notional="90")
    m.restore_spend([reservation, yesterday])
    assert m.spend_store.current("2026-06-17", "KRW") == Decimal("10")
