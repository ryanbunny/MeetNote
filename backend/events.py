from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator


class EventBus:
    """In-memory async pub/sub bus driving GET /api/events SSE stream."""

    def __init__(self, max_queue_size: int = 256) -> None:
        self._subscribers: set[asyncio.Queue[tuple[str, str]]] = set()
        self._max_queue_size = max_queue_size
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def _enqueue(self, event: str, payload_json: str) -> None:
        dead: list[asyncio.Queue[tuple[str, str]]] = []
        for q in list(self._subscribers):
            if q.full():
                # Drop oldest transient meter events first; keep stream non-blocking
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait((event, payload_json))
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    def publish(self, event: str, data: Any) -> None:
        """Thread-safe fire-and-forget event publication."""
        payload_json = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        try:
            running = asyncio.get_running_loop()
            self._loop = running
            self._enqueue(event, payload_json)
            return
        except RuntimeError:
            pass

        if self._loop and not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(self._enqueue, event, payload_json)
            except Exception:
                pass

    async def subscribe(
        self,
        heartbeat_sec: float = 25.0,
        initial_events: list[tuple[str, Any]] | None = None,
    ) -> AsyncIterator[str]:
        q: asyncio.Queue[tuple[str, str]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(q)
        try:
            yield "retry: 2000\n\n"
            if initial_events:
                for ev, data in initial_events:
                    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                    yield f"event: {ev}\ndata: {payload}\n\n"
            while True:
                try:
                    ev, payload = await asyncio.wait_for(q.get(), timeout=heartbeat_sec)
                    yield f"event: {ev}\ndata: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            self._subscribers.discard(q)

    def close_all(self) -> None:
        self._subscribers.clear()


event_bus = EventBus()
