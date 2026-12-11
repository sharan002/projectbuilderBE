"""Persists a run's activity log to MongoDB so the UI can stream it (and replay it after a reload)."""

from __future__ import annotations

import time
from datetime import datetime, timezone


class EventEmitter:
    FLUSH_SECONDS = 0.35
    FLUSH_CHARS = 1200

    def __init__(self, db, run_id: str):
        self.db = db
        self.run_id = run_id
        self.seq = 0
        self._buf_kind: str | None = None
        self._buf = ""
        self._last_flush = time.monotonic()

    async def _insert(self, kind: str, data: dict) -> None:
        self.seq += 1
        await self.db.run_events.insert_one(
            {"run_id": self.run_id, "seq": self.seq, "kind": kind, "data": data, "at": datetime.now(timezone.utc)}
        )

    async def flush(self) -> None:
        if self._buf and self._buf_kind:
            text, kind = self._buf, self._buf_kind
            self._buf = ""
            await self._insert(kind, {"text": text})
        self._last_flush = time.monotonic()

    async def stream_text(self, kind: str, text: str) -> None:
        """Buffered streaming for 'text' and 'thinking' deltas."""
        if not text:
            return
        if self._buf_kind != kind:
            await self.flush()
            self._buf_kind = kind
        self._buf += text
        if len(self._buf) >= self.FLUSH_CHARS or time.monotonic() - self._last_flush >= self.FLUSH_SECONDS:
            await self.flush()

    async def end_block(self) -> None:
        await self.flush()
        self._buf_kind = None

    async def emit(self, kind: str, **data) -> None:
        await self.flush()
        self._buf_kind = None
        await self._insert(kind, data)
