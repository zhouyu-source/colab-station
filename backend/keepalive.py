# -*- coding: utf-8 -*-
"""多会话独立后台防休眠心跳引擎。"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any

from .safe_exec import exec_safe
from .settings import load_config


class KeepaliveWorker:
    """单个会话的后台保活线程。"""

    def __init__(self, session_name: str, interval_sec: int) -> None:
        self.session_name = session_name
        self.interval_sec = max(60, int(interval_sec))
        self._stop = threading.Event()
        self.running = False
        self.ok_count = 0
        self.fail_count = 0
        self.last_ping_at: str | None = None
        self.last_status: str = "等待首次心跳"
        self._thread: threading.Thread | None = None

    def is_alive(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())

    def start(self) -> None:
        if self.running and self.is_alive():
            return
        self._stop.clear()
        self.running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name=f"keepalive-{self.session_name}")
        self._thread.start()

    def stop(self, join_timeout: float = 0.0) -> None:
        self._stop.set()
        self.running = False
        if join_timeout > 0 and self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=join_timeout)

    def ping_once(self) -> dict[str, Any]:
        try:
            res = exec_safe(
                self.session_name,
                "import time; print('COLAB_STATION_PING_OK', int(time.time()))",
                language="python",
                timeout=25,
                retries=2,
                channel="metrics",
            )
            self.last_ping_at = datetime.now().strftime("%H:%M:%S")
            if res.get("ok") and "COLAB_STATION_PING_OK" in res.get("stdout", ""):
                self.ok_count += 1
                self.last_status = "正常"
            else:
                self.fail_count += 1
                err_lines = (res.get("stderr") or "心跳无响应").splitlines()
                err = (err_lines[-1] if err_lines else "心跳无响应")[:120]
                self.last_status = f"异常: {err}"
        except Exception as exc:
            self.last_ping_at = datetime.now().strftime("%H:%M:%S")
            self.fail_count += 1
            self.last_status = f"异常: {str(exc)[:120]}"
        return self.to_dict()

    def _loop(self) -> None:
        try:
            self.ping_once()
            while not self._stop.wait(self.interval_sec):
                self.ping_once()
        finally:
            self.running = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_name": self.session_name,
            "running": self.running,
            "interval_sec": self.interval_sec,
            "ok_count": self.ok_count,
            "fail_count": self.fail_count,
            "last_ping_at": self.last_ping_at,
            "last_status": self.last_status,
        }


class KeepaliveManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workers: dict[str, KeepaliveWorker] = {}

    def start(self, session_name: str, interval_sec: int | None = None) -> dict[str, Any]:
        if interval_sec is None:
            interval_sec = int(load_config().get("keepalive_interval_sec") or 600)
        with self._lock:
            old = self._workers.get(session_name)
            if old and old.running and old.is_alive():
                return old.to_dict()
            w = KeepaliveWorker(session_name, interval_sec)
            self._workers[session_name] = w
            w.start()
            return w.to_dict()

    def stop(self, session_name: str) -> dict[str, Any]:
        with self._lock:
            w = self._workers.get(session_name)
            if w:
                w.stop()
                return w.to_dict()
            return {"session_name": session_name, "running": False}

    def stop_all(self) -> None:
        with self._lock:
            for w in self._workers.values():
                w.stop()

    def status_all(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: w.to_dict() for k, w in self._workers.items()}


keepalive_manager = KeepaliveManager()
