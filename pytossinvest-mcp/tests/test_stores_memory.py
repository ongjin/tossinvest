from decimal import Decimal

from pytossinvest_mcp.stores import MemoryTokenStore, MemorySpendStore


def test_token_put_get_delete():
    s = MemoryTokenStore()
    s.put("t1", "SPEC", expires_at=100.0, issued_at=50.0)
    assert s.get("t1") == ("SPEC", 100.0, 50.0)
    s.delete("t1")
    assert s.get("t1") is None
    assert s.get("missing") is None


def test_spend_reserve_under_cap():
    s = MemorySpendStore()
    assert s.reserve("2026-06-18", "KRW", Decimal("100"), Decimal("1000"), "c1") is True
    assert s.current("2026-06-18", "KRW") == Decimal("100")


def test_spend_reserve_over_cap_rejects_without_counting():
    s = MemorySpendStore()
    assert s.reserve("d", "KRW", Decimal("900"), Decimal("1000"), "c1") is True
    assert s.reserve("d", "KRW", Decimal("200"), Decimal("1000"), "c2") is False
    assert s.current("d", "KRW") == Decimal("900")  # rejected one not counted


def test_spend_reserve_is_idempotent_by_dedup():
    s = MemorySpendStore()
    assert s.reserve("d", "KRW", Decimal("100"), Decimal("1000"), "c1") is True
    assert s.reserve("d", "KRW", Decimal("100"), Decimal("1000"), "c1") is True  # same key
    assert s.current("d", "KRW") == Decimal("100")  # counted once


def test_spend_release_rolls_back_existing_only():
    s = MemorySpendStore()
    s.reserve("d", "KRW", Decimal("100"), Decimal("1000"), "c1")
    s.release("d", "KRW", Decimal("100"), "c1")
    assert s.current("d", "KRW") == Decimal("0")
    s.release("d", "KRW", Decimal("100"), "c1")  # idempotent, no underflow
    assert s.current("d", "KRW") == Decimal("0")
    # re-reserve after release works (fresh attempt)
    assert s.reserve("d", "KRW", Decimal("100"), Decimal("1000"), "c1") is True


def test_spend_negative_delta_downsize_and_release():
    s = MemorySpendStore()
    s.reserve("d", "KRW", Decimal("500"), Decimal("1000"), "base")
    # modify downsize: delta = -200
    assert s.reserve("d", "KRW", Decimal("-200"), Decimal("1000"), "m1") is True
    assert s.current("d", "KRW") == Decimal("300")
    s.release("d", "KRW", Decimal("-200"), "m1")  # rollback adds back
    assert s.current("d", "KRW") == Decimal("500")


def test_spend_seed_is_floored():
    s = MemorySpendStore()
    s.seed("d", "KRW", Decimal("100"))
    s.seed("d", "KRW", Decimal("50"))
    assert s.current("d", "KRW") == Decimal("150")
    s.seed("d", "KRW", Decimal("-1000"))  # floored at 0
    assert s.current("d", "KRW") == Decimal("0")


def test_spend_negative_delta_floors_at_zero():
    s = MemorySpendStore()
    # modify-downsize of an order this server never counted (e.g. placed in the Toss app)
    assert s.reserve("d", "KRW", Decimal("-500"), Decimal("1000"), "m1") is True
    assert s.current("d", "KRW") == Decimal("0")
    # the credit must not widen today's cap
    assert s.reserve("d", "KRW", Decimal("1200"), Decimal("1000"), "c1") is False


def test_token_claim_is_exclusive_until_unclaimed():
    s = MemoryTokenStore()
    assert s.claim("t1") is True
    assert s.claim("t1") is False  # someone is executing it
    assert s.claim("t2") is True   # other tokens are unaffected
    s.unclaim("t1")
    assert s.claim("t1") is True


def test_spend_reserved_reports_a_held_reservation():
    s = MemorySpendStore()
    assert s.reserved("d", "c1") is False
    s.reserve("d", "KRW", Decimal("100"), Decimal("1000"), "c1")
    assert s.reserved("d", "c1") is True
    assert s.reserved("other-day", "c1") is False
    s.release("d", "KRW", Decimal("100"), "c1")
    assert s.reserved("d", "c1") is False


def test_new_previews_reap_expired_tokens_without_evicting_live_ones():
    store = MemoryTokenStore()
    store.put("long", "keep", expires_at=200, issued_at=0)
    store.put("short", "old", expires_at=10, issued_at=1)
    store.put("new", "fresh", expires_at=20, issued_at=10)
    assert store.get("short") is None
    assert store.get("long")[0] == "keep"
    assert store.get("new")[0] == "fresh"


def test_day_rollover_bounds_spend_history_and_keeps_yesterday_for_inflight_calls():
    store = MemorySpendStore()
    for day in ("2026-06-18", "2026-06-19", "2026-06-20"):
        assert store.reserve(day, "KRW", Decimal("500"), Decimal("900"), day)
    assert not store.reserved("2026-06-18", "2026-06-18")
    assert store.current("2026-06-18", "KRW") == 0
    assert store.reserved("2026-06-19", "2026-06-19")
    assert store.current("2026-06-20", "KRW") == Decimal("500")
