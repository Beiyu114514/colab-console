import asyncio
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any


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
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for q in list(self._global_subscribers):
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                stale.append(q)
        for q in stale:
            self._global_subscribers.discard(q)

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
