import asyncio
from collections import defaultdict
from collections.abc import Coroutine
from datetime import datetime, timezone
import logging
from typing import Any

logger = logging.getLogger(__name__)

_background_tasks: set[asyncio.Task[Any]] = set()


def spawn_background_task(coro: Coroutine[Any, Any, Any], *, name: str = "") -> asyncio.Task[Any]:
    """Creates a strongly-referenced background asyncio Task with exception logging."""
    task = asyncio.create_task(coro, name=name or None)
    _background_tasks.add(task)

    def _on_done(t: asyncio.Task[Any]) -> None:
        _background_tasks.discard(t)
        if t.cancelled():
            return
        exc = t.exception()
        if exc is not None:
            logger.error("Background task %s failed: %s", t.get_name(), exc, exc_info=exc)

    task.add_done_callback(_on_done)
    return task


async def shutdown_background_tasks() -> None:
    """Cancels and awaits all tracked background tasks cleanly before closing HTTP pools."""
    tasks = list(_background_tasks)
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    _background_tasks.clear()


class EventBus:
    """In-process async pub/sub bus for global SSE updates and per-deployment log streams."""

    def __init__(self) -> None:
        self._global_subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._log_subscribers: dict[str, set[asyncio.Queue[str]]] = defaultdict(set)

    def subscribe_global(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        self._global_subscribers.add(q)
        return q

    def unsubscribe_global(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._global_subscribers.discard(q)

    async def publish_global(self, event_type: str, payload: dict[str, Any]) -> None:
        msg = {
            "type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": payload,
        }
        for q in list(self._global_subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                pass

    def subscribe_logs(self, deployment_id: str) -> asyncio.Queue[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=512)
        self._log_subscribers[deployment_id].add(q)
        return q

    def unsubscribe_logs(self, deployment_id: str, q: asyncio.Queue[str]) -> None:
        subs = self._log_subscribers.get(deployment_id)
        if subs:
            subs.discard(q)
            if not subs:
                self._log_subscribers.pop(deployment_id, None)

    def has_log_subscribers(self, deployment_id: str) -> bool:
        return bool(self._log_subscribers.get(deployment_id))

    async def publish_log_line(self, deployment_id: str, line: str) -> None:
        subs = self._log_subscribers.get(deployment_id)
        if not subs:
            return
        for q in list(subs):
            try:
                q.put_nowait(line)
            except asyncio.QueueFull:
                pass


event_bus = EventBus()
