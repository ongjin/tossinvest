import json
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from pytossinvest_mcp.audit import AuditLog, RedisAuditSink


def _fixed_clock():
    return datetime(2026, 6, 17, 1, 2, 3, tzinfo=timezone.utc)


def test_record_appends_jsonl_with_timestamp(tmp_path):
    path = tmp_path / "audit.log"
    log = AuditLog(path, now=_fixed_clock)
    log.record({"tool": "place_order", "decision": "placed"})
    log.record({"tool": "preview_order", "decision": "previewed"})

    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["tool"] == "place_order"
    assert first["decision"] == "placed"
    assert first["ts"] == "2026-06-17T01:02:03+00:00"


def test_record_serializes_decimal(tmp_path):
    path = tmp_path / "audit.log"
    log = AuditLog(path, now=_fixed_clock)
    log.record({"tool": "place_order", "notional": Decimal("70000")})
    entry = json.loads(path.read_text(encoding="utf-8").strip())
    assert entry["notional"] == "70000"


def test_creates_parent_dir(tmp_path):
    path = tmp_path / "nested" / "dir" / "audit.log"
    AuditLog(path, now=_fixed_clock).record({"tool": "x"})
    assert path.exists()


def test_read_events_parses_and_skips_blank(tmp_path):
    path = tmp_path / "audit.log"
    log = AuditLog(path, now=_fixed_clock)
    log.record({"tool": "place_order", "decision": "placed",
                "notional": Decimal("70000"), "currency": "KRW"})
    log.record({"tool": "preview_order", "decision": "previewed"})
    events = log.read_events()
    assert [e["decision"] for e in events] == ["placed", "previewed"]
    assert events[0]["notional"] == "70000"  # serialized as string


def test_read_events_missing_file_is_empty(tmp_path):
    assert AuditLog(tmp_path / "nope.log").read_events() == []


def test_redis_audit_record_and_read():
    fakeredis = pytest.importorskip("fakeredis")

    r = fakeredis.FakeStrictRedis(decode_responses=True)
    sink = RedisAuditSink(
        r,
        now=lambda: datetime(2026, 6, 18, tzinfo=timezone.utc),
    )
    sink.record({"tool": "place_order", "decision": "placed", "notional": "100"})
    events = sink.read_events()
    assert len(events) == 1
    assert events[0]["decision"] == "placed"
    assert events[0]["notional"] == "100"
    assert events[0]["ts"].startswith("2026-06-18")


def test_torn_tail_cannot_swallow_the_next_reservation(tmp_path):
    path = tmp_path / "audit.log"
    path.write_bytes(b'{"ts":"bad","text":"\xed\x95')
    log = AuditLog(path)
    log.record({"decision": "reserved", "clientOrderId": "a", "notional": "100"})
    assert [e["clientOrderId"] for e in log.read_events()] == ["a"]
    assert path.read_bytes().startswith(b'{"ts":"bad","text":"\xed\x95\n')


def test_audit_file_is_private_even_with_permissive_umask(tmp_path):
    import os
    if os.name != "posix":
        pytest.skip("POSIX mode bits")
    path = tmp_path / "audit.log"
    previous = os.umask(0o022)
    try:
        AuditLog(path).record({"tool": "preview_order"})
    finally:
        os.umask(previous)
    assert path.stat().st_mode & 0o077 == 0


def test_audit_ignores_damaged_lines_but_keeps_the_following_events(tmp_path):
    path = tmp_path / "audit.log"
    path.write_bytes(b"[" * 2000 + b"]" * 2000 + b'\nnull\n{"decision":"placed"}\n')
    assert AuditLog(path).read_events() == [{"decision": "placed"}]


def test_live_preview_audit_never_contains_confirmation_tokens(app_factory):
    from pytossinvest_mcp import tools, conditional
    app = app_factory(mode="live", allow_live=True)
    args = dict(type="SINGLE", quantity="1", order_type="LIMIT", expire_date="2027-06-01",
                first_side="SELL", first_trigger_price="66000", first_order_price="65900")
    results = [
        tools.preview_order(app, symbol="005930", side="BUY", order_type="LIMIT", quantity="1", price="1"),
        tools.preview_modify(app, "o1", order_type="LIMIT", price="1"),
        conditional.preview_conditional_order(app, symbol="005930", **args),
        conditional.preview_conditional_modify(app, "c1", **args),
    ]
    events = app.audit.read_events()
    assert len(events) == 4
    assert all(event["clientOrderId"] for event in events)
    assert all(r["confirmationToken"] not in json.dumps(events) for r in results)
