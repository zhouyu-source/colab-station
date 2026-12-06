# -*- coding: utf-8 -*-
"""进程内轻量事件总线：用于向前端 SSE (/api/events) 毫秒级广播 CLI 与后台状态变化。"""

from __future__ import annotations

import json
import queue
import threading
import time
from typing import Any


class EventBroker:
    """线程安全的多订阅者事件广播器（支持同步线程 publish、异步 SSE 消费）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[dict[str, Any]]] = set()
        self._seq = 0

    def subscribe(self) -> queue.Queue[dict[str, Any]]:
        q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=128)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[dict[str, Any]]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(
        self,
        event_type: str,
        data: dict[str, Any] | None = None,
        *,
        source: str = "cli",
    ) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            msg = {
                "seq": self._seq,
                "type": event_type,
                "source": source,
                "ts": time.time(),
                "data": data or {},
            }
            targets = list(self._subscribers)

        for q in targets:
            try:
                q.put_nowait(msg)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(
                        {
                            "seq": msg["seq"],
                            "type": "state_changed",
                            "source": "server",
                            "ts": msg["ts"],
                            "data": {"action": "overflow_resync", "overflow": True},
                        }
                    )
                except queue.Full:
                    pass
        return msg

    @staticmethod
    def format_sse(msg: dict[str, Any]) -> str:
        payload = json.dumps(msg, ensure_ascii=False)
        return f"event: {msg['type']}\ndata: {payload}\n\n"


event_broker = EventBroker()
