from decimal import Decimal

import pytest

fakeredis = pytest.importorskip("fakeredis")

from pytossinvest_mcp.paper import PaperBroker, Position, PaperError
from pytossinvest_mcp.redis_stores import (
    RedisPaperStore, _paper_state_to_dict, _paper_state_from_dict,
)


@pytest.fixture
def r():
    return fakeredis.FakeStrictRedis(decode_responses=True)


def _broker(r, cash="1000000"):
    return PaperBroker(RedisPaperStore(r, starting_cash=cash))


def test_buy_then_holdings_decimal_exact(r):
    b = _broker(r, cash="1000")
    b.place(symbol="AAPL", side="BUY", order_type="LIMIT",
            fill_price="0.1", quantity="3", currency="KRW", client_order_id="c1")
    h = b.holdings()
    assert h["cash"]["KRW"] == "999.7"                # 1000 - 0.3, exact (not 999.6999...)
    assert h["items"][0]["averagePurchasePrice"] == "0.1"
    assert h["items"][0]["quantity"] == "3"


def test_sell_realizes_pnl(r):
    b = _broker(r, cash="1000000")
    b.place(symbol="005930", side="BUY", order_type="LIMIT",
            fill_price="70000", quantity="2", currency="KRW", client_order_id="c1")
    b.place(symbol="005930", side="SELL", order_type="LIMIT",
            fill_price="80000", quantity="1", currency="KRW", client_order_id="c2")
    h = b.holdings()
    assert h["realizedPnl"]["KRW"] == "10000"         # (80000-70000)*1
    assert h["items"][0]["quantity"] == "1"


def test_insufficient_cash_raises(r):
    b = _broker(r, cash="100")
    with pytest.raises(PaperError, match="insufficient KRW cash"):
        b.place(symbol="005930", side="BUY", order_type="LIMIT",
                fill_price="70000", quantity="1", currency="KRW", client_order_id="c1")


def test_usd_bucket_isolated_over_redis(r):
    b = PaperBroker(RedisPaperStore(r, starting_cash={"KRW": "10000000", "USD": "7000"}))
    b.place(symbol="SOXX", side="BUY", order_type="MARKET",
            fill_price="614.87", quantity="1", currency="USD", client_order_id="c1")
    h = b.holdings()
    assert h["cash"]["KRW"] == "10000000"
    assert h["cash"]["USD"] == "6385.13"
    assert h["items"][0]["currency"] == "USD"


def test_place_idempotent_by_client_order_id(r):
    b = _broker(r, cash="1000000")
    o1 = b.place(symbol="005930", side="BUY", order_type="LIMIT",
                 fill_price="70000", quantity="1", currency="KRW", client_order_id="dup")
    o2 = b.place(symbol="005930", side="BUY", order_type="LIMIT",
                 fill_price="70000", quantity="1", currency="KRW", client_order_id="dup")
    assert o2.order_id == o1.order_id
    assert len(b.list_orders()) == 1


def test_two_brokers_share_state(r):
    a = _broker(r, cash="1000000")
    b = PaperBroker(RedisPaperStore(r, starting_cash="1000000"))  # same fakeredis
    a.place(symbol="005930", side="BUY", order_type="LIMIT",
            fill_price="70000", quantity="1", currency="KRW", client_order_id="c1")
    # instance b sees instance a's fill
    assert b.sellable_quantity("005930") == Decimal("1")
    assert b.holdings()["items"][0]["quantity"] == "1"


def test_concurrent_same_coid_single_fill(r):
    a = _broker(r, cash="1000000")
    b = PaperBroker(RedisPaperStore(r, starting_cash="1000000"))
    o1 = a.place(symbol="005930", side="BUY", order_type="LIMIT",
                 fill_price="70000", quantity="1", currency="KRW", client_order_id="same")
    o2 = b.place(symbol="005930", side="BUY", order_type="LIMIT",
                 fill_price="70000", quantity="1", currency="KRW", client_order_id="same")
    assert o1.order_id == o2.order_id           # dedup across instances
    assert len(a.list_orders()) == 1            # one fill total


def test_legacy_scalar_state_migrates_on_load(r):
    # an old redis paper key (single scalar cash, no per-position currency) must load, not crash
    legacy = {
        "cash": "500000",
        "realized_pnl": "0",
        "counter": 1,
        "positions": {"005930": {"quantity": "2", "avg_price": "70000"}},
        "orders": [],
    }
    import json
    r.set("paper", json.dumps(legacy))
    state = _paper_state_from_dict(json.loads(r.get("paper")))
    assert state.cash == {"KRW": Decimal("500000")}
    assert state.realized_pnl == {"KRW": Decimal("0")}
    assert state.positions["005930"].currency == "KRW"  # numeric symbol -> KRW


def test_round_trip_serialization(r):
    state = _make_two_currency_state()
    d = _paper_state_to_dict(state)
    back = _paper_state_from_dict(d)
    assert back.cash == {"KRW": Decimal("100"), "USD": Decimal("50")}
    assert back.positions["SOXX"].currency == "USD"


def _make_two_currency_state():
    from pytossinvest_mcp.paper import PaperState
    return PaperState(
        cash={"KRW": Decimal("100"), "USD": Decimal("50")},
        positions={"SOXX": Position(quantity=Decimal("1"), avg_price=Decimal("10"), currency="USD")},
        orders=[],
        realized_pnl={"KRW": Decimal("0"), "USD": Decimal("0")},
        counter=0,
    )


def test_stale_paper_write_cannot_overwrite_a_competing_fill(r):
    other = _broker(r, cash="100")
    buy = dict(symbol="005930", side="BUY", order_type="LIMIT", fill_price="70",
               quantity="1", currency="KRW")

    def delayed_id():
        # The process resumed after its former lease would have expired.
        r.delete("lock:paper")
        other.place(**buy, client_order_id="accepted")
        return "delayed"

    broker = PaperBroker(RedisPaperStore(r, starting_cash="100"), next_id=delayed_id)
    with pytest.raises(PaperError, match="insufficient"):
        broker.place(**buy, client_order_id="delayed")
    assert [o.client_order_id for o in other.list_orders()] == ["accepted"]
    assert broker.buying_power("KRW") == Decimal("30")


def test_paper_account_queries_use_one_snapshot_each(r, monkeypatch, app_factory):
    from pytossinvest_mcp import tools
    app = app_factory()
    app.paper = _broker(r, cash={"KRW": "500", "USD": "30"})
    reads = []
    execute_command = r.execute_command

    def count_reads(command, key, *args, **kwargs):
        reads.append(key)
        return execute_command(command, key, *args, **kwargs)

    # Count every Redis command, including both string and hash reads.
    monkeypatch.setattr(r, "execute_command", count_reads)
    result = tools.get_buying_power(app)
    assert [item["cashBuyingPower"] for item in result["buyingPower"]] == ["500", "30"]
    assert tools.get_order_readiness(app, "005930")["buyingPower"] == "500"
    assert reads == ["paper", "paper"]


def test_legacy_position_currency_uses_the_same_symbol_rule_as_new_orders():
    item = {"quantity": "2", "avg_price": "100"}
    state = _paper_state_from_dict(dict(cash="20", counter=2, orders=[],
                                        positions={"BRK.B": item, "0101N0": item}))
    assert state.positions["BRK.B"].currency == "USD"
    assert state.positions["0101N0"].currency == "KRW"


def _fill(broker, client_id):
    return broker.place(symbol="005930", side="BUY", order_type="LIMIT", quantity="1",
                        fill_price="100", currency="KRW", client_order_id=client_id)


def test_append_and_single_lookups_do_not_decode_unrelated_orders(r, monkeypatch):
    import pytossinvest_mcp.redis_stores as stores
    broker = _broker(r)
    first = _fill(broker, "first")
    for i in range(50):
        _fill(broker, str(i))

    decoded = []
    loads = stores.json.loads

    def observe(raw, *args, **kwargs):
        decoded.append(len(raw))
        return loads(raw, *args, **kwargs)

    monkeypatch.setattr(stores.json, "loads", observe)
    assert broker.buying_power("KRW") == Decimal("994900")
    assert broker.get_order(first.order_id) == first
    assert _fill(broker, "first") == first
    assert _fill(broker, "last").order_id == "paper-52"
    assert max(decoded) < 1000  # even one whole-history read here is over 8 KB


def test_legacy_history_roundtrip_can_be_rolled_back_without_losing_fills(r):
    import json
    from pytossinvest_mcp.paper import MemoryPaperStore
    old = MemoryPaperStore(starting_cash="1000")
    first = _fill(PaperBroker(old), "before")
    legacy = json.dumps(_paper_state_to_dict(old.load()))
    r.set("paper", legacy)
    broker = _broker(r)
    assert broker.get_order("paper-1") == first
    assert _fill(broker, "before") == first
    assert r.get("paper") == legacy  # a lookup or replay never migrates a key
    second = _fill(broker, "after")
    assert r.type("paper") == "hash"
    assert _fill(_broker(r), "before") == first
    assert broker.list_orders() == [first, second]
    assert broker.buying_power("KRW") == Decimal("800")
    store = RedisPaperStore(r, starting_cash="0")
    store.restore_legacy_format()
    saved = _paper_state_from_dict(json.loads(r.get("paper")))
    assert saved.orders == [first, second] and saved.counter == 2
    assert saved.cash["KRW"] == Decimal("800")
    assert _fill(_broker(r), "third").order_id == "paper-3"
    assert [o.client_order_id for o in broker.list_orders()] == ["before", "after", "third"]


def test_failed_or_interleaved_migration_never_replaces_a_newer_fill(r):
    import json
    empty = _paper_state_to_dict(RedisPaperStore(r, starting_cash="100").load())
    r.set("paper", json.dumps(empty))
    other = _broker(r)

    def delayed_id():
        _fill(other, "winner")
        return "lost"

    slow = PaperBroker(RedisPaperStore(r, starting_cash="100"), next_id=delayed_id)
    with pytest.raises(PaperError, match="insufficient"):
        _fill(slow, "loser")
    assert [o.client_order_id for o in other.list_orders()] == ["winner"]
    assert other.buying_power("KRW") == 0
    assert r.keys("*") == ["paper"]


def test_redis_preserves_insertion_order_for_custom_ids_and_unkeyed_fills(r):
    ids = iter(["zeta", "alpha", "a:2", "1", "beta"])
    broker = PaperBroker(RedisPaperStore(r, starting_cash="500"), next_id=lambda: next(ids))
    orders = [_fill(broker, key) for key in ["a", None, "b", None, "last"]]
    assert _broker(r).list_orders() == orders
    assert _broker(r).get_order("a:2") == orders[2]
    assert _fill(_broker(r), "last") == orders[-1]


def test_same_candidate_id_from_competing_snapshot_recalculates_on_latest_state(r):
    broker = _broker(r, cash="300")
    other = _broker(r, cash="300")
    original = broker._make_id

    def finish_second(state):
        broker._make_id = original
        _fill(other, "first")
        return original(state)

    broker._make_id = finish_second
    assert _fill(broker, "second").order_id == "paper-2"
    assert broker.buying_power("KRW") == Decimal("100")
    assert [o.client_order_id for o in broker.list_orders()] == ["first", "second"]


def test_redis_missing_balance_does_not_reinitialize_an_existing_account(r):
    broker = _broker(r, cash="300")
    _fill(broker, "first")
    r.hdel("paper", "state")
    broker = PaperBroker(RedisPaperStore(r, starting_cash="1000"), next_id=lambda: "new-id")
    with pytest.raises(PaperError, match="account state"):
        _fill(broker, "second")
    assert broker.get_order("paper-1").client_order_id == "first"


def test_redis_rejected_legacy_order_leaves_snapshot_intact(r):
    import json
    raw = json.dumps(_paper_state_to_dict(RedisPaperStore(r, starting_cash="10").load()))
    r.set("paper", raw)
    with pytest.raises(PaperError):
        _fill(_broker(r), "rejected")
    assert r.get("paper") == raw
