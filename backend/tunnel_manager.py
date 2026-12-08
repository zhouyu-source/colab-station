# -*- coding: utf-8 -*-
"""基于 Windows 原生 OpenSSH + `colab ssh --proxy-mode` 的本地端口转发管理器（无需 WSL）。"""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
import webbrowser
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .async_ssh_tunnel import AsyncSSHTunnelEngine, is_async_ssh_available
from .colab_bridge import sync_session_files
from .settings import (
    build_subprocess_env,
    resolve_colab_exe,
    resolve_colab_uv_python,
    resolve_ssh_proxy_bridge,
    validate_session_name,
)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.6):
            return True
    except OSError:
        return False


def _alloc_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _terminate_proc_tree(proc: Any) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=1.5)
    except Exception:
        pass
    pid = getattr(proc, "pid", None)
    if proc.poll() is None and os.name == "nt" and isinstance(pid, int) and pid > 0:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=5,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.kill()
            proc.wait(timeout=1.5)
        except Exception:
            pass


def _start_stderr_drain(proc: Any, max_lines: int = 80) -> deque[str]:
    """后台持续排空子进程 stderr 管道并保留最近日志，防止 Windows 管道缓冲区写满导致 SSH 僵死。"""
    buf: deque[str] = deque(maxlen=max_lines)
    stream = getattr(proc, "stderr", None)
    if stream is None:
        return buf

    def _drain() -> None:
        try:
            for line in iter(stream.readline, ""):
                s = str(line).rstrip()
                if s:
                    buf.append(s)
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    threading.Thread(target=_drain, daemon=True, name=f"ssh-stderr-{getattr(proc, 'pid', 'x')}").start()
    return buf


def _read_stderr_tail(proc: Any, buf: deque[str] | None = None) -> str:
    """只从后台排空缓冲读取 stderr 尾部，避免与排空线程竞争同一管道。"""
    if buf:
        return "\n".join(buf).strip()
    return ""


@dataclass
class _MuxRecord:
    session_name: str
    mux_port: int
    proc: subprocess.Popen
    started_at: float
    stderr_buf: deque[str] = field(default_factory=lambda: deque(maxlen=80))


@dataclass
class ForwardRecord:
    session_name: str
    remote_port: int
    local_port: int
    proc: subprocess.Popen
    started_at: float
    last_error: str | None = None
    stderr_buf: deque[str] = field(default_factory=lambda: deque(maxlen=80))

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


def build_ssh_proxy_command(session_name: str, colab_exe: str | None = None) -> str:
    """构造 OpenSSH ProxyCommand，优先经由 ssh_proxy_bridge 消除 403 Origin 握手问题。"""
    clean_sn = validate_session_name(session_name)
    uv_py = resolve_colab_uv_python()
    bridge = resolve_ssh_proxy_bridge()
    if uv_py and bridge is not None:
        return subprocess.list2cmdline(
            [uv_py, str(bridge), "ssh", "--proxy-mode", "-s", clean_sn]
        )
    exe = colab_exe or resolve_colab_exe()
    if not exe:
        raise RuntimeError("未找到 colab.exe，请先安装 google-colab-cli。")
    return subprocess.list2cmdline([exe, "ssh", "--proxy-mode", "-s", clean_sn])


class TunnelManager:
    def __init__(self, prefer_async: bool | None = None) -> None:
        self._lock = threading.Lock()
        self._forwards: dict[int, ForwardRecord] = {}
        self._muxes: dict[str, _MuxRecord] = {}
        self._mux_locks: dict[str, threading.Lock] = {}
        self._prefer_async = prefer_async
        self._async_engine = AsyncSSHTunnelEngine()

    def _use_async_engine(self) -> bool:
        if self._prefer_async is False:
            return False
        if self._prefer_async is None and os.environ.get("COLAB_STATION_LEGACY_SSH") == "1":
            return False
        return is_async_ssh_available()

    def _mux_lock(self, session_name: str) -> threading.Lock:
        with self._lock:
            lk = self._mux_locks.get(session_name)
            if lk is None:
                lk = threading.Lock()
                self._mux_locks[session_name] = lk
            return lk

    def get_mux_port(self, session_name: str) -> int | None:
        async_port = self._async_engine.get_mux_port(session_name)
        if async_port is not None:
            return async_port
        with self._lock:
            rec = self._muxes.get(session_name)
        if rec and rec.proc.poll() is None and _port_open(rec.mux_port):
            return rec.mux_port
        return None

    def stop_mux(self, session_name: str) -> bool:
        stopped_async = bool(self._async_engine.stop_session(session_name))
        with self._lock:
            rec = self._muxes.pop(session_name, None)
        if not rec:
            return stopped_async
        _terminate_proc_tree(rec.proc)
        return True

    def ensure_mux(self, session_name: str) -> int:
        """为指定会话建立或复用唯一一条经 /colab/ssh 的本地回环 SSH 多路复用网关端口。"""
        session_name = validate_session_name(session_name)
        if self._use_async_engine():
            return self._async_engine.ensure_mux(session_name)

        ssh_exe = shutil.which("ssh")
        if not ssh_exe:
            raise RuntimeError("未找到系统 OpenSSH (ssh.exe)，请先启用 Windows OpenSSH 客户端。")
        colab_exe = resolve_colab_exe()
        if not colab_exe:
            raise RuntimeError("未找到 colab.exe，请先安装 google-colab-cli。")

        with self._mux_lock(session_name):
            existing = self.get_mux_port(session_name)
            if existing is not None:
                return existing

            self.stop_mux(session_name)
            sync_session_files(session_name)
            mux_port = _alloc_free_port()
            proxy_cmd = build_ssh_proxy_command(session_name, colab_exe=colab_exe)
            cmd = [
                ssh_exe,
                "-N",
                "-C",
                "-o", "StrictHostKeyChecking=no",
                "-o", "UserKnownHostsFile=NUL",
                "-o", "ServerAliveInterval=30",
                "-o", "ServerAliveCountMax=3",
                "-o", "ExitOnForwardFailure=yes",
                "-o", f"ProxyCommand={proxy_cmd}",
                "-L", f"127.0.0.1:{mux_port}:127.0.0.1:2222",
                "root@colab",
            ]
            env = build_subprocess_env()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=CREATE_NO_WINDOW,
            )
            stderr_buf = _start_stderr_drain(proc)
            deadline = time.monotonic() + 12.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    time.sleep(0.05)
                    err = _read_stderr_tail(proc, stderr_buf)
                    if "429" in err or "Already-active SSH session" in err:
                        raise RuntimeError(
                            f"建立共享 SSH 网关失败（已有外部 colab ssh 占用会话）: {err}。"
                            "请先关闭外部终端或旧工具进程残留的 SSH 会话后重试。"
                        )
                    raise RuntimeError(f"SSH 共享网关启动失败: {err or f'exit={proc.returncode}'}")
                if _port_open(mux_port):
                    break
                time.sleep(0.25)

            if proc.poll() is not None:
                time.sleep(0.05)
                err = _read_stderr_tail(proc, stderr_buf)
                raise RuntimeError(f"SSH 共享网关启动失败: {err or f'exit={proc.returncode}'}")
            if not _port_open(mux_port):
                _terminate_proc_tree(proc)
                raise RuntimeError("SSH 共享网关连接超时，请稍后重试。")

            with self._lock:
                self._muxes[session_name] = _MuxRecord(
                    session_name=session_name,
                    mux_port=mux_port,
                    proc=proc,
                    started_at=time.time(),
                    stderr_buf=stderr_buf,
                )
            return mux_port

    def start_forward(
        self,
        session_name: str,
        remote_port: int = 8188,
        local_port: int | None = 18188,
    ) -> dict[str, Any]:
        session_name = validate_session_name(session_name)
        if local_port is None:
            local_port = _alloc_free_port()
        elif _port_open(local_port):
            raise RuntimeError(f"本机端口 {local_port} 已被其他程序占用，请换一个本机端口（如 18188 / 18189）。")

        if self._use_async_engine():
            return self._async_engine.start_forward(session_name, int(remote_port), int(local_port))

        ssh_exe = shutil.which("ssh")
        if not ssh_exe:
            raise RuntimeError("未找到系统 OpenSSH (ssh.exe)，请先启用 Windows OpenSSH 客户端。")

        had_mux = self.get_mux_port(session_name) is not None
        mux_port = self.ensure_mux(session_name)

        cmd = [
            ssh_exe,
            "-N",
            "-p", str(mux_port),
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=NUL",
            "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "LogLevel=ERROR",
            "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
            "root@127.0.0.1",
        ]
        env = build_subprocess_env()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
        stderr_buf = _start_stderr_drain(proc)

        # 通过已建立的本地 mux 隧道发起端口转发通常 <1s 就绪
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                time.sleep(0.05)
                err = _read_stderr_tail(proc, stderr_buf)
                if not had_mux and not self._has_session_forwards(session_name):
                    self.stop_mux(session_name)
                raise RuntimeError(f"SSH 端口转发启动失败: {err or f'exit={proc.returncode}'}")
            if _port_open(local_port):
                break
            time.sleep(0.2)

        if proc.poll() is not None:
            time.sleep(0.05)
            err = _read_stderr_tail(proc, stderr_buf)
            if not had_mux and not self._has_session_forwards(session_name):
                self.stop_mux(session_name)
            raise RuntimeError(f"SSH 端口转发启动失败: {err or f'exit={proc.returncode}'}")

        if not _port_open(local_port):
            _terminate_proc_tree(proc)
            if not had_mux and not self._has_session_forwards(session_name):
                self.stop_mux(session_name)
            err = _read_stderr_tail(proc, stderr_buf)
            raise RuntimeError(f"SSH 端口转发连接超时（本机端口 {local_port} 未就绪）{f': {err}' if err else ''}")

        rec = ForwardRecord(
            session_name=session_name,
            remote_port=remote_port,
            local_port=local_port,
            proc=proc,
            started_at=time.time(),
            stderr_buf=stderr_buf,
        )
        replaced_old: ForwardRecord | None = None
        with self._lock:
            replaced_old = self._forwards.get(local_port)
            self._forwards[local_port] = rec
        if replaced_old is not None and replaced_old.proc is not proc:
            _terminate_proc_tree(replaced_old.proc)
        return rec.to_dict()

    def _has_session_forwards(self, session_name: str) -> bool:
        with self._lock:
            return any(rec.session_name == session_name for rec in self._forwards.values())

    def stop_forward(self, local_port: int) -> dict[str, Any]:
        if self._async_engine.stop_forward(local_port):
            return {"stopped": True, "local_port": local_port}
        with self._lock:
            rec = self._forwards.pop(local_port, None)
        if not rec:
            return {"stopped": False, "local_port": local_port}
        _terminate_proc_tree(rec.proc)
        return {"stopped": True, "local_port": local_port}

    def stop_session_forwards(self, session_name: str) -> list[int]:
        """关闭绑定到指定运行时的全部本地端口转发及共享 SSH 网关，返回已关闭的本机端口列表。"""
        target = str(session_name or "").strip()
        if not target:
            return []
        closed: list[int] = list(self._async_engine.stop_session(target))
        with self._lock:
            ports = [p for p, rec in self._forwards.items() if rec.session_name == target]
        for p in ports:
            res = self.stop_forward(p)
            if res.get("stopped") and p not in closed:
                closed.append(p)
        self.stop_mux(target)
        with self._lock:
            self._mux_locks.pop(target, None)
        return closed

    def prune_stale_forwards(self, active_sessions: set[str]) -> list[int]:
        """当外部或网页端已卸载实例时，自动关闭不再存在的运行时关联的本地端口转发及共享网关。"""
        closed: list[int] = list(self._async_engine.prune_stale(active_sessions))
        with self._lock:
            ports = [p for p, rec in self._forwards.items() if rec.session_name not in active_sessions]
            stale_muxes = [sn for sn in self._muxes.keys() if sn not in active_sessions]
        for p in ports:
            res = self.stop_forward(p)
            if res.get("stopped") and p not in closed:
                closed.append(p)
        for sn in stale_muxes:
            self.stop_mux(sn)
        return closed

    def stop_all(self) -> None:
        self._async_engine.stop_all()
        with self._lock:
            ports = list(self._forwards.keys())
            mux_sessions = list(self._muxes.keys())
        for p in ports:
            self.stop_forward(p)
        for sn in mux_sessions:
            self.stop_mux(sn)

    def list_forwards(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = list(self._async_engine.list_forwards())
        with self._lock:
            records = list(self._forwards.values())
        for rec in records:
            if rec.proc.poll() is not None and rec.last_error is None:
                try:
                    rec.last_error = _read_stderr_tail(rec.proc, rec.stderr_buf) or f"exit={rec.proc.returncode}"
                except Exception:
                    pass
            items.append(rec.to_dict())
        return items

    def open_forward_url(self, local_port: int) -> dict[str, Any]:
        url = f"http://127.0.0.1:{local_port}"
        webbrowser.open(url)
        return {"opened": True, "url": url}


tunnel_manager = TunnelManager()
