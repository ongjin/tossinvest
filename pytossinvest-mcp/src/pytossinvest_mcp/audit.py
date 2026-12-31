from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)


class AuditLog:
    """Append-only JSONL record of every write-tool decision. Trust/debug/blog evidence."""

    def __init__(
        self,
        path: "str | Path",
        *,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._path = Path(path)
        self._now = now
        self._lock = threading.Lock()

    def record(self, event: dict) -> None:
        entry = {"ts": self._now().isoformat(), **event}
        line = json.dumps(entry, ensure_ascii=False, default=str).encode("utf-8", "backslashreplace")
        self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._lock, open(self._path, "a+b", opener=_private_file) as f:
            # An interrupted append may have left a partial last line. Preserve the
            # bytes, but separate them so they cannot swallow the next reservation.
            if f.seek(0, os.SEEK_END):
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    f.write(b"\n")
            f.write(line + b"\n")
            if event.get("decision") == "reserved":
                f.flush()
                os.fsync(f.fileno())

    def iter_events(self) -> Iterator[dict]:
        """Read one record at a time, isolating torn UTF-8 and malformed JSON to their line."""
        try:
            with open(self._path, "rb", opener=_private_file) as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line.decode("utf-8"))
                    except (ValueError, RecursionError):
                        continue
                    if isinstance(event, dict):
                        yield event
        except FileNotFoundError:
            return

    def read_events(self) -> list[dict]:
        """Parse the JSONL audit file into events (missing file -> [], bad lines skipped)."""
        return list(self.iter_events())


class RedisAuditSink:
    """Append-only audit via a Redis stream. Same surface as AuditLog."""

    def __init__(
        self,
        client,
        *,
        stream: str = "audit",
        maxlen: int = 100_000,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        self._r = client
        self._stream = stream
        self._maxlen = maxlen
        self._now = now

    def record(self, event: dict) -> None:
        entry = {"ts": self._now().isoformat(), **event}
        flat = {
            k: json.dumps(v, ensure_ascii=False, default=str)
            for k, v in entry.items()
        }
        self._r.xadd(self._stream, flat, maxlen=self._maxlen, approximate=True)

    def read_events(self) -> list[dict]:
        out = []
        for _id, fields in self._r.xrange(self._stream):
            ev = {}
            for k, v in fields.items():
                try:
                    ev[k] = json.loads(v)
                except (ValueError, TypeError):
                    ev[k] = v
            out.append(ev)
        return out
