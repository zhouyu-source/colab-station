# -*- coding: utf-8 -*-
"""基于 Windows 原生 OpenSSH + `colab ssh --proxy-mode` 的本地端口转发管理器（无需 WSL）。"""

from __future__ import annotations

import shutil
import socket
import subprocess
import threading
import time
import webbrowser
from dataclasses import dataclass
from typing import Any

from .colab_bridge import sync_session_files
from .settings import build_subprocess_env, resolve_colab_exe

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.6):
            return True
    except OSError:
        return False


@dataclass
class ForwardRecord:
    session_name: str
    remote_port: int
    local_port: int
    proc: subprocess.Popen
    started_at: float
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        alive = self.proc.poll() is None
        return {
            "session_name": self.session_name,
            "remote_port": self.remote_port,
            "local_port": self.local_port,
            "local_url": f"http://127.0.0.1:{self.local_port}",
            "alive": alive,
            "listening": alive and _port_open(self.local_port),
            "pid": self.proc.pid,
            "uptime_sec": int(time.time() - self.started_at),
            "last_error": self.last_error,
        }


class TunnelManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._forwards: dict[int, ForwardRecord] = {}

    def start_forward(
        self,
        session_name: str,
        remote_port: int = 8188,
        local_port: int = 18188,
    ) -> dict[str, Any]:
        ssh_exe = shutil.which("ssh")
        if not ssh_exe:
            raise RuntimeError("未找到系统 OpenSSH (ssh.exe)，请先启用 Windows OpenSSH 客户端。")
        colab_exe = resolve_colab_exe()
        if not colab_exe:
            raise RuntimeError("未找到 colab.exe，请先安装 google-colab-cli。")

        if _port_open(local_port):
            raise RuntimeError(f"本机端口 {local_port} 已被其他程序占用，请换一个本机端口（如 18188 / 18189）。")

        sync_session_files(session_name)
        proxy_cmd = f'"{colab_exe}" ssh --proxy-mode -s {session_name}'
        cmd = [
            ssh_exe,
            "-N",
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=NUL",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "ExitOnForwardFailure=yes",
            "-o", f"ProxyCommand={proxy_cmd}",
            "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
            "root@colab",
        ]
        env = build_subprocess_env()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )

        # 短暂等待确认未立即失败（如 SSH 429 互斥或密钥问题）
        deadline = time.time() + 6.0
        while time.time() < deadline:
            if proc.poll() is not None:
                err = (proc.stderr.read() if proc.stderr else "").strip()
                raise RuntimeError(f"SSH 端口转发启动失败: {err or f'exit={proc.returncode}'}")
            if _port_open(local_port):
                break
            time.sleep(0.3)

        rec = ForwardRecord(
            session_name=session_name,
            remote_port=remote_port,
            local_port=local_port,
            proc=proc,
            started_at=time.time(),
        )
        with self._lock:
            self._forwards[local_port] = rec
        return rec.to_dict()

    def stop_forward(self, local_port: int) -> dict[str, Any]:
        with self._lock:
            rec = self._forwards.pop(local_port, None)
        if not rec:
            return {"stopped": False, "local_port": local_port}
        try:
            rec.proc.terminate()
            rec.proc.wait(timeout=4)
        except Exception:
            try:
                rec.proc.kill()
            except Exception:
                pass
        return {"stopped": True, "local_port": local_port}

    def stop_all(self) -> None:
        with self._lock:
            ports = list(self._forwards.keys())
        for p in ports:
            self.stop_forward(p)

    def list_forwards(self) -> list[dict[str, Any]]:
        with self._lock:
            items = []
            for rec in list(self._forwards.values()):
                if rec.proc.poll() is not None and rec.last_error is None:
                    try:
                        rec.last_error = (rec.proc.stderr.read() if rec.proc.stderr else "").strip() or f"exit={rec.proc.returncode}"
                    except Exception:
                        pass
                items.append(rec.to_dict())
            return items

    def open_forward_url(self, local_port: int) -> dict[str, Any]:
        url = f"http://127.0.0.1:{local_port}"
        webbrowser.open(url)
        return {"opened": True, "url": url}


tunnel_manager = TunnelManager()
