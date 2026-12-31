from decimal import Decimal

import pytest

fakeredis = pytest.importorskip("fakeredis")

from pytossinvest_mcp.config import Settings
from pytossinvest_mcp.safety import SafetyManager
from pytossinvest_mcp.redis_stores import RedisTokenStore, RedisSpendStore
from pytossinvest_mcp.stores import MemoryTokenStore, MemorySpendStore


@pytest.fixture
def r():
    return fakeredis.FakeStrictRedis(decode_responses=True)


def _spec():
    from datetime import date
    mgr = SafetyManager(Settings(_env_file=None), now=lambda: 0.0, today=lambda: date(2026, 6, 18),
                        token_store=MemoryTokenStore(), spend_store=MemorySpendStore())
    return mgr.build_spec(symbol="005930", side="BUY", order_type="LIMIT",
                          quantity="2", price="70000.5")  # decimal price


def test_token_roundtrip_preserves_decimal(r):
    s = RedisTokenStore(r)
    spec = _spec()
    s.put("t1", spec, expires_at=100.0, issued_at=50.0)
    got_spec, exp, iss = s.get("t1")
    assert (exp, iss) == (100.0, 50.0)
    assert got_spec.notional == spec.notional      # Decimal preserved exactly
    assert got_spec.price == "70000.5"
    assert got_spec.client_order_id == spec.client_order_id
    s.delete("t1")
    assert s.get("t1") is None


def test_spend_reserve_decimal_precise(r):
    s = RedisSpendStore(r)
    assert s.reserve("d", "USD", Decimal("0.1"), Decimal("1"), "c1") is True
    assert s.reserve("d", "USD", Decimal("0.2"), Decimal("1"), "c2") is True
    assert s.current("d", "USD") == Decimal("0.3")  # not 0.30000000000000004


def test_spend_reserve_idempotent_and_cap(r):
    s = RedisSpendStore(r)
    assert s.reserve("d", "KRW", Decimal("900"), Decimal("1000"), "c1") is True
    assert s.reserve("d", "KRW", Decimal("900"), Decimal("1000"), "c1") is True  # idempotent
    assert s.current("d", "KRW") == Decimal("900")
    assert s.reserve("d", "KRW", Decimal("200"), Decimal("1000"), "c2") is False


def test_spend_release_idempotent_floor(r):
    s = RedisSpendStore(r)
    s.reserve("d", "KRW", Decimal("100"), Decimal("1000"), "c1")
    s.release("d", "KRW", Decimal("100"), "c1")
    s.release("d", "KRW", Decimal("100"), "c1")  # idempotent
    assert s.current("d", "KRW") == Decimal("0")


def test_two_managers_share_token(r):
    from datetime import date
    cfg = Settings(_env_file=None)
    mk = lambda: SafetyManager(cfg, now=lambda: 0.0, today=lambda: date(2026, 6, 18),
                               gen_id=lambda: "fixed-token",
                               token_store=RedisTokenStore(r), spend_store=RedisSpendStore(r))
    a, b = mk(), mk()
    spec = a.build_spec(symbol="005930", side="BUY", order_type="LIMIT", quantity="1", price="100")
    token = a.issue_token(spec)
    # instance B can consume the token instance A issued
    got = b.consume(token)
    assert got.client_order_id == spec.client_order_id


def test_spend_negative_delta_floors_at_zero(r):
    s = RedisSpendStore(r)
    # modify-downsize of an order this server never counted (e.g. placed in the Toss app)
    assert s.reserve("d", "KRW", Decimal("-500"), Decimal("1000"), "m1") is True
    assert s.current("d", "KRW") == Decimal("0")
    # the credit must not widen today's cap
    assert s.reserve("d", "KRW", Decimal("1200"), Decimal("1000"), "c1") is False


def _conditional_spec():
    from datetime import date
    from pytossinvest_mcp.conditional import build_request, request_notional
    mgr = SafetyManager(Settings(_env_file=None), now=lambda: 0.0, today=lambda: date(2026, 6, 18),
                        token_store=MemoryTokenStore(), spend_store=MemorySpendStore())
    request = build_request(type="SINGLE", quantity="10", order_type="LIMIT",
                            expire_date="2026-07-31", first_side="SELL",
                            first_trigger_price="65000", first_order_price="64900")
    return mgr.build_conditional_spec(symbol="005930", request=request,
                                      notional=request_notional(request),
                                      confirm_high_value_order=False, currency=None)


def test_conditional_token_roundtrip(r):
    s = RedisTokenStore(r)
    spec = _conditional_spec()
    s.put("t2", spec, expires_at=100.0, issued_at=50.0)
    got, _, _ = s.get("t2")
    assert got.kind == "conditional"
    assert got.conditional == spec.conditional
    assert (got.currency, got.notional, got.side) == ("KRW", Decimal("649000"), "SELL")


def test_token_saved_before_conditional_support_still_loads(r):
    import json
    s = RedisTokenStore(r)
    s.put("t3", _spec(), expires_at=100.0, issued_at=50.0)
    d = json.loads(r.get("tok:t3"))
    del d["spec"]["kind"], d["spec"]["conditional"]   # the pre-upgrade shape
    r.set("tok:t3", json.dumps(d))
    got, _, _ = s.get("t3")
    assert got.kind == "order" and got.conditional is None


def test_conditional_tokens_live_outside_the_ordinary_key_space(r):
    # a pre-upgrade build sharing this redis reads "tok:" only; it must not see a conditional
    # token as an ordinary (possibly MARKET, immediately filled) order
    s = RedisTokenStore(r)
    s.put("t4", _conditional_spec(), expires_at=100.0, issued_at=50.0)
    assert r.get("tok:t4") is None
    assert s.get("t4")[0].kind == "conditional"
    s.delete("t4")
    assert s.get("t4") is None


def test_token_claim_is_shared_between_instances_and_expires(r):
    a, b = RedisTokenStore(r), RedisTokenStore(r)
    assert a.claim("t1") is True
    assert b.claim("t1") is False  # another instance is executing it
    assert r.ttl("claim:t1") > 0   # a crashed instance cannot pin the token forever
    a.unclaim("t1")
    assert b.claim("t1") is True


def test_spend_reserved_reports_a_held_reservation(r):
    s = RedisSpendStore(r)
    assert s.reserved("d", "c1") is False
    s.reserve("d", "KRW", Decimal("100"), Decimal("1000"), "c1")
    assert s.reserved("d", "c1") is True
    s.release("d", "KRW", Decimal("100"), "c1")
    assert s.reserved("d", "c1") is False


@pytest.mark.parametrize("error", ["ConnectionError", "TimeoutError"])
def test_redis_py_errors_become_state_unavailable(error):
    # redis-py's exceptions do not derive from the builtin ConnectionError / TimeoutError
    import redis
    from pytossinvest_mcp.safety import GuardrailError, _guard_store

    def unreachable():
        raise getattr(redis.exceptions, error)("redis is down")

    with pytest.raises(GuardrailError, match="state-unavailable"):
        _guard_store(unreachable)


def _interleave_once(monkeypatch, competing_call):
    """Run competing_call between the next spend read and its write, as happens when the
    reading instance stalls (its lock, if it relied on one, has expired by then)."""
    import pytossinvest_mcp.redis_stores as redis_stores
    parse = redis_stores.to_decimal
    state = {"ran": False}

    def read_then_compete(value):
        if not state["ran"]:
            state["ran"] = True
            competing_call()
        return parse(value)

    monkeypatch.setattr(redis_stores, "to_decimal", read_then_compete)


def test_reserve_does_not_lose_a_reservation_made_between_its_read_and_write(r, monkeypatch):
    ours, theirs = RedisSpendStore(r), RedisSpendStore(r)

    def competing_reserve():
        r.delete("lock:spend:d")  # a lock held across the stall would have expired
        assert theirs.reserve("d", "KRW", Decimal("600"), Decimal("1000"), "theirs") is True

    _interleave_once(monkeypatch, competing_reserve)

    assert ours.reserve("d", "KRW", Decimal("600"), Decimal("1000"), "ours") is False
    assert ours.current("d", "KRW") == Decimal("600")


def test_release_does_not_lose_a_reservation_made_between_its_read_and_write(r, monkeypatch):
    ours, theirs = RedisSpendStore(r), RedisSpendStore(r)
    ours.reserve("d", "KRW", Decimal("300"), Decimal("1000"), "ours")

    def competing_reserve():
        r.delete("lock:spend:d")
        assert theirs.reserve("d", "KRW", Decimal("600"), Decimal("1000"), "theirs") is True

    _interleave_once(monkeypatch, competing_reserve)

    ours.release("d", "KRW", Decimal("300"), "ours")

    assert ours.current("d", "KRW") == Decimal("600")  # theirs stands, ours is gone


def test_unused_confirmation_is_collected_by_end_of_idempotency_window(r):
    from pytossinvest_mcp.config import IDEMPOTENCY_WINDOW_SEC
    store = RedisTokenStore(r)
    store.put("unused", _spec(), expires_at=1120.0, issued_at=1000.0)
    assert 120 <= r.ttl("tok:unused") <= IDEMPOTENCY_WINDOW_SEC
