from __future__ import annotations

from datetime import datetime, time


def _session_contains(session: dict, now: datetime, *, allow_time_only: bool) -> bool:
    start, end = session.get("startTime"), session.get("endTime")
    if not isinstance(start, str) or not isinstance(end, str):
        return False
    try:
        # Older fixtures supply only local clock times. Never project an undated
        # previous session onto today (in particular on a US holiday).
        if allow_time_only and len(start) == len(end) == 5 and start[2] == end[2] == ":":
            opening, closing = time.fromisoformat(start), time.fromisoformat(end)
            if opening > closing:
                return now.time() >= opening or now.time() < closing
            return opening <= now.time() < closing

        opening_at, closing_at = datetime.fromisoformat(start), datetime.fromisoformat(end)
        if not (opening_at.tzinfo and closing_at.tzinfo and now.tzinfo):
            return False
        return opening_at <= now < closing_at
    except ValueError:
        return False


def is_market_open(calendar: dict | None, now_kst: datetime, country: str) -> bool:
    """Regular sessions include their start and exclude their end. The US session
    that is open just after midnight KST can be on the preceding business day."""
    if not isinstance(calendar, dict) or country.upper() not in ("KR", "US"):
        return False
    domestic = country.upper() == "KR"
    for key in (("today",) if domestic else ("today", "previousBusinessDay")):
        day = calendar.get(key)
        if domestic and isinstance(day, dict):
            day = day.get("integrated")
        session = day.get("regularMarket") if isinstance(day, dict) else None
        if isinstance(session, dict) and _session_contains(
            session, now_kst, allow_time_only=key == "today"
        ):
            return True
    return False
