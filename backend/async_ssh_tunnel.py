# -*- coding: utf-8 -*-
"""单层异步 WebSocket + AsyncSSH 多路复用通道引擎（消除 SSH-over-SSH 双重嵌套与子进程管道瓶颈）。"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import safe_exec

_log = logging.getLogger(__name__)

_SSH_PATH = "/colab/ssh"
_PUBKEY_HEADER = "X-Colab-Ssh-Pubkey"
_KEY_CANDIDATES = ("id_ed25519", "id_ecdsa")
_SOCK_BUF_BYTES = 1024 * 1024
_CHUNK_BYTES = 65536


def is_async_ssh_available() -> bool:
    """检测运行环境是否同时具备 asyncssh 与 websockets.asyncio。"""
    try:
        import asyncssh  # noqa: F401
        import websockets.asyncio.client  # noqa: F401

        return True
    except Exception:
        return False


def build_colab_ssh_ws_url(base_url: str, token: str, mode: str = "proxy") -> str:
    """构造 Colab `/colab/ssh` WebSocket 直连地址。"""
    parsed = urlparse(str(base_url).rstrip("/"))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return (
        f"{scheme}://{parsed.netloc}{_SSH_PATH}"
        f"?colab-runtime-proxy-token={token}"
        f"&colab-client-agent=colab-cli"
        f"&colab-client-agent=ssh-mode-{mode}"
    )


def load_or_generate_ssh_key() -> tuple[Any, str]:
    """
    优先加载 ~/.ssh/id_ed25519 或 id_ecdsa（与 colab-cli 保持一致，便于终端复用）；
    若本机无无密码私钥，则在内存中生成临时 Ed25519 密钥对，零门槛完成直连。
    返回: (asyncssh.SSHKey, openssh_pubkey_line)
    """
    import asyncssh

    ssh_dir = Path.home() / ".ssh"
    for name in _KEY_CANDIDATES:
        priv_path = ssh_dir / name
        if not priv_path.is_file():
            continue
        try:
            key = asyncssh.read_private_key(str(priv_path))
            pub_path = priv_path.with_suffix(".pub")
            if pub_path.is_file():
                pub_txt = pub_path.read_text(encoding="utf-8", errors="replace").strip()
                if pub_txt:
                    return key, pub_txt
            return key, key.export_public_key("openssh").decode("ascii").strip()
        except Exception as exc:
            _log.debug("跳过无法免密加载的 SSH 私钥 %s: %s", priv_path, exc)
            continue

    key = asyncssh.generate_private_key("ssh-ed25519", comment="colab-station")
    pubkey = key.export_public_key("openssh").decode("ascii").strip()
    return key, pubkey


def _tune_socket(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    for opt in (socket.SO_SNDBUF, socket.SO_RCVBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, _SOCK_BUF_BYTES)
        except OSError:
            pass


def _explain_ws_status(status_code: int | None, body: str = "") -> str:
    snippet = body.strip()[:200]
    if status_code == 401:
        return "SSH 鉴权失败 (HTTP 401)：代理令牌已过期，请刷新运行时状态后重试"
    if status_code == 403:
        return f"SSH 连接被拒绝 (HTTP 403)：当前令牌无权限{f' ({snippet})' if snippet else ''}"
    if status_code == 404:
        return "该运行时未开放 /colab/ssh 端点 (HTTP 404)，请新建运行时后重试"
    if status_code == 429:
        return (
            "SSH 会话数已达上限 (HTTP 429)：已有外部 colab ssh 或 IDE 占用该运行时，"
            f"请先关闭外部终端连接后重试{f' ({snippet})' if snippet else ''}"
        )
    if status_code == 502:
        return "远端容器 sshd 不可达 (HTTP 502)，请检查运行时健康状态"
    if status_code:
        return f"Colab SSH WebSocket 握手被拒绝 (HTTP {status_code}): {snippet}"
    return f"Colab SSH WebSocket 连接失败: {snippet or '网络异常'}"


_ZOMBIE_SSHD_CLEANUP_SCRIPT = """
import os, signal, time

killed = []
for entry in os.listdir("/proc"):
    if not entry.isdigit():
        continue
    pid = int(entry)
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            cmd = f.read().replace(b"\\x00", b" ").decode("utf-8", errors="replace").strip()
    except Exception:
        continue
    low = cmd.lower()
    # 仅清理 sshd 会话/半开僵尸子进程（如 sshd: [accepted]、sshd: [net]、sshd: root@notty），
    # 绝对保留主监听守护进程（含 /usr/sbin/sshd 或 [listener]）。
    if low.startswith("sshd:") and ("/usr/sbin/sshd" not in low) and ("[listener]" not in low):
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append((pid, cmd))
        except Exception:
            pass
if killed:
    time.sleep(0.3)
print(f"KILLED_SSHD={len(killed)}")
""".strip()


def cleanup_remote_zombie_sshd(session_name: str) -> int:
    """通过 Jupyter 通道精准清理远端卡死的 sshd 僵尸子进程（不伤 /usr/sbin/sshd 主进程）。"""
    try:
        res = safe_exec.exec_safe(
            session_name,
            _ZOMBIE_SSHD_CLEANUP_SCRIPT,
            language="python",
            timeout=10,
            retries=0,
            channel="metrics",
        )
        stdout = str(res.get("stdout") or "")
        for line in stdout.splitlines():
            s = line.strip()
            if s.startswith("KILLED_SSHD="):
                return int(s.split("=", 1)[1].strip() or 0)
    except Exception as exc:
        _log.debug("清理远端僵尸 sshd 会话失败 (%s): %s", session_name, exc)
    return 0


class _WsSocketBridge:
    """在内存 loopback socketpair 与异步 WebSocket 之间进行全双工零子进程二进制流转发。"""

    def __init__(self, ws: Any, sock_ws: socket.socket) -> None:
        self._ws = ws
        self._sock_ws = sock_ws
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._closed = False
        self.last_error: str | None = None

    @property
    def closed(self) -> bool:
        return self._closed

    async def start(self) -> None:
        self._reader, self._writer = await asyncio.open_connection(sock=self._sock_ws)
        t1 = asyncio.create_task(self._pump_sock_to_ws(), name="ws-ssh-up")
        t2 = asyncio.create_task(self._pump_ws_to_sock(), name="ws-ssh-down")
        self._tasks = [t1, t2]

    async def _pump_sock_to_ws(self) -> None:
        assert self._reader is not None
        try:
            while not self._closed:
                data = await self._reader.read(_CHUNK_BYTES)
                if not data:
                    break
                await self._ws.send(data)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = str(exc)
        finally:
            await self.close()

    async def _pump_ws_to_sock(self) -> None:
        assert self._writer is not None
        try:
            async for msg in self._ws:
                if self._closed:
                    break
                if isinstance(msg, str):
                    data = msg.encode("utf-8")
                else:
                    data = bytes(msg)
                if not data:
                    continue
                self._writer.write(data)
                await self._writer.drain()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.last_error = str(exc)
        finally:
            await self.close()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        cur = asyncio.current_task()
        for t in self._tasks:
            if t is not cur and not t.done():
                t.cancel()
        try:
            await asyncio.wait_for(self._ws.close(), timeout=2.0)
        except Exception:
            pass
        # 强制切断底层 TCP transport，防止半开连接滞留进程内持续占用 Colab 唯一 /colab/ssh 名额
        transport = getattr(self._ws, "transport", None)
        if transport is not None:
            try:
                transport.close()
            except Exception:
                pass
        if self._writer is not None:
            try:
                self._writer.close()
            except Exception:
                pass
        try:
            self._sock_ws.close()
        except Exception:
            pass


@dataclass
class _SessionTunnel:
    session_name: str
    conn: Any
    bridge: _WsSocketBridge
    started_at: float = field(default_factory=time.time)
    mux_port: int | None = None
    mux_listener: Any = None
    forwards: dict[int, tuple[int, Any]] = field(default_factory=dict)  # local_port -> (remote_port, listener)

    def is_alive(self) -> bool:
        try:
            return (not self.bridge.closed) and (not self.conn.is_closed())
        except Exception:
            return False


class AsyncSSHTunnelEngine:
    """
    进程内异步单层 SSH 多路复用引擎：
    - 每个会话仅建立 1 条 WebSocket (/colab/ssh) + 1 层 AsyncSSH 连接；
    - 全部端口转发与交互终端 mux 端口原生复用该单层连接，零 SSH-over-SSH 嵌套、零子进程管道。
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._sessions: dict[str, _SessionTunnel] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._guard:
            if self._loop is not None and self._loop.is_running():
                return self._loop
            ready = threading.Event()
            box: dict[str, asyncio.AbstractEventLoop] = {}

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                box["loop"] = loop
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    pending = asyncio.all_tasks(loop)
                    for t in pending:
                        t.cancel()
                    if pending:
                        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                    loop.close()

            t = threading.Thread(target=_runner, daemon=True, name="async-ssh-tunnel-loop")
            t.start()
            ready.wait(timeout=5.0)
            self._loop = box["loop"]
            self._thread = t
            return self._loop

    def _run(self, coro: Any, timeout: float = 25.0) -> Any:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return fut.result(timeout=timeout)
        except BaseException:
            fut.cancel()
            raise

    def _get_session_lock(self, session_name: str) -> asyncio.Lock:
        lk = self._session_locks.get(session_name)
        if lk is None:
            lk = asyncio.Lock()
            self._session_locks[session_name] = lk
        return lk

    async def _open_ws(self, session_name: str, pubkey: str) -> Any:
        from websockets.asyncio.client import connect as ws_connect
        from websockets.exceptions import InvalidStatus

        proxy_url = safe_exec._effective_proxy_url()
        last_exc: Exception | None = None
        retry_429_delays = (1.2, 2.0)
        attempt_429 = 0
        zombie_cleaned = False
        auth_refreshed = False

        while True:
            rec = await asyncio.to_thread(
                safe_exec.kernel_pool._ensure_fresh_session,
                session_name,
                auth_refreshed,
            )
            ws_url = build_colab_ssh_ws_url(str(rec["url"]), str(rec["token"]))
            headers = {
                _PUBKEY_HEADER: pubkey,
                "X-Colab-Client-Agent": "colab-cli",
            }
            try:
                return await ws_connect(
                    ws_url,
                    additional_headers=headers,
                    origin=None,
                    proxy=proxy_url if proxy_url else True,
                    open_timeout=15,
                    ping_interval=None,
                    ping_timeout=None,
                    close_timeout=3,
                    max_size=16 * 1024 * 1024,
                )
            except InvalidStatus as exc:
                resp = getattr(exc, "response", None)
                code = getattr(resp, "status_code", None)
                raw_body = getattr(resp, "body", b"") or b""
                body = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, (bytes, bytearray)) else str(raw_body)
                if code in (401, 403) and not auth_refreshed:
                    auth_refreshed = True
                    last_exc = RuntimeError(_explain_ws_status(code, body))
                    continue
                if code == 429 and attempt_429 < len(retry_429_delays):
                    # 首次遭遇 429 时通过 Jupyter 通道主动清理远端卡死的 sshd: [accepted] / sshd: root 僵尸子进程
                    if not zombie_cleaned:
                        zombie_cleaned = True
                        killed_cnt = await asyncio.to_thread(cleanup_remote_zombie_sshd, session_name)
                        if killed_cnt > 0:
                            _log.info("已清理远端 %d 个僵尸 sshd 子进程 (%s)，等待代理释放名额后重连", killed_cnt, session_name)
                    delay = retry_429_delays[attempt_429]
                    attempt_429 += 1
                    _log.info("Colab /colab/ssh 返回 429，等待 %.1fs 后进行第 %d 次重试", delay, attempt_429)
                    await asyncio.sleep(delay)
                    continue
                raise RuntimeError(_explain_ws_status(code, body)) from exc
            except Exception as exc:
                last_exc = exc
                if not auth_refreshed and any(k in str(exc).lower() for k in ("401", "403")):
                    auth_refreshed = True
                    continue
                raise RuntimeError(f"连接 Colab SSH WebSocket 失败: {exc}") from exc
        raise last_exc or RuntimeError("连接 Colab SSH WebSocket 失败")

    async def _connect_session(self, session_name: str) -> _SessionTunnel:
        import asyncssh

        key, pubkey = await asyncio.to_thread(load_or_generate_ssh_key)
        ws = await self._open_ws(session_name, pubkey)
        s_ssh, s_ws = socket.socketpair()
        _tune_socket(s_ssh)
        _tune_socket(s_ws)
        s_ssh.setblocking(False)
        s_ws.setblocking(False)

        bridge = _WsSocketBridge(ws, s_ws)
        try:
            await bridge.start()
            conn = await asyncssh.connect(
                host="colab-runtime",
                sock=s_ssh,
                username="root",
                client_keys=[key],
                known_hosts=None,
                compression_algs=["zlib@openssh.com", "zlib", "none"],
                encryption_algs=[
                    "chacha20-poly1305@openssh.com",
                    "aes128-gcm@openssh.com",
                    "aes256-gcm@openssh.com",
                    "aes128-ctr",
                    "aes256-ctr",
                ],
                keepalive_interval=20,
                keepalive_count_max=4,
                window=8 * 1024 * 1024,
                max_pktsize=65536,
                login_timeout=18,
            )
        except BaseException as exc:
            await bridge.close()
            try:
                s_ssh.close()
            except OSError:
                pass
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise RuntimeError(f"单层 AsyncSSH 握手失败: {exc}") from exc

        return _SessionTunnel(session_name=session_name, conn=conn, bridge=bridge)

    async def _close_tunnel(self, tun: _SessionTunnel) -> None:
        for _lp, (_rp, listener) in list(tun.forwards.items()):
            try:
                listener.close()
            except Exception:
                pass
        tun.forwards.clear()
        if tun.mux_listener is not None:
            try:
                tun.mux_listener.close()
            except Exception:
                pass
            tun.mux_listener = None
            tun.mux_port = None
        try:
            tun.conn.close()
            wait_closed = getattr(tun.conn, "wait_closed", None)
            if callable(wait_closed):
                await asyncio.wait_for(wait_closed(), timeout=1.0)
        except Exception:
            pass
        await tun.bridge.close()

    async def _ensure_session_locked(self, session_name: str, *, force_reconnect: bool = False) -> _SessionTunnel:
        existing = self._sessions.get(session_name)
        if existing is not None and (not force_reconnect) and existing.is_alive():
            return existing
        if existing is not None:
            self._sessions.pop(session_name, None)
            await self._close_tunnel(existing)
            # 给 Google Colab 代理端短暂窗口回收旧 /colab/ssh 会话，避免紧接着重连触发 HTTP 429
            await asyncio.sleep(1.0)
        tun = await self._connect_session(session_name)
        self._sessions[session_name] = tun
        return tun

    async def _start_forward_async(
        self,
        session_name: str,
        remote_port: int,
        local_port: int,
    ) -> dict[str, Any]:
        async with self._get_session_lock(session_name):
            reused = self.has_session(session_name)
            tun = await self._ensure_session_locked(session_name)
            old = tun.forwards.pop(local_port, None)
            if old is not None:
                try:
                    old[1].close()
                except Exception:
                    pass
            try:
                listener = await tun.conn.forward_local_port(
                    "127.0.0.1",
                    local_port,
                    "127.0.0.1",
                    remote_port,
                )
            except OSError as exc:
                raise RuntimeError(f"建立本地端口转发 127.0.0.1:{local_port} -> :{remote_port} 失败: {exc}") from exc
            except Exception as exc:
                if not reused:
                    raise RuntimeError(f"建立本地端口转发 127.0.0.1:{local_port} -> :{remote_port} 失败: {exc}") from exc
                # 复用的底层连接可能处于半死状态，强制关闭并重建一次后再重试
                tun = await self._ensure_session_locked(session_name, force_reconnect=True)
                try:
                    listener = await tun.conn.forward_local_port(
                        "127.0.0.1",
                        local_port,
                        "127.0.0.1",
                        remote_port,
                    )
                except Exception as retry_exc:
                    raise RuntimeError(
                        f"建立本地端口转发 127.0.0.1:{local_port} -> :{remote_port} 失败: {retry_exc}"
                    ) from retry_exc
            actual_port = int(listener.get_port() or local_port)
            tun.forwards[actual_port] = (remote_port, listener)
            return {
                "session_name": session_name,
                "remote_port": remote_port,
                "local_port": actual_port,
                "local_url": f"http://127.0.0.1:{actual_port}",
                "alive": True,
                "listening": True,
                "pid": os.getpid(),
                "uptime_sec": 0,
                "last_error": None,
                "transport": "asyncssh",
            }

    async def _ensure_mux_async(self, session_name: str) -> int:
        async with self._get_session_lock(session_name):
            reused = self.has_session(session_name)
            tun = await self._ensure_session_locked(session_name)
            if tun.mux_listener is not None and tun.mux_port:
                return tun.mux_port
            try:
                listener = await tun.conn.forward_local_port("127.0.0.1", 0, "127.0.0.1", 2222)
            except Exception:
                if not reused:
                    raise
                tun = await self._ensure_session_locked(session_name, force_reconnect=True)
                listener = await tun.conn.forward_local_port("127.0.0.1", 0, "127.0.0.1", 2222)
            port = int(listener.get_port())
            tun.mux_listener = listener
            tun.mux_port = port
            return port

    async def _stop_forward_async(self, local_port: int) -> bool:
        for sn, tun in list(self._sessions.items()):
            if local_port in tun.forwards:
                async with self._get_session_lock(sn):
                    entry = tun.forwards.pop(local_port, None)
                    if entry is not None:
                        try:
                            entry[1].close()
                        except Exception:
                            pass
                        # 该会话已无活跃端口转发且未开启交互终端 mux 端口时，主动关闭底层连接释放 /colab/ssh 名额
                        if not tun.forwards and tun.mux_listener is None:
                            self._sessions.pop(sn, None)
                            await self._close_tunnel(tun)
                        return True
        return False

    async def _stop_session_async(self, session_name: str) -> list[int]:
        async with self._get_session_lock(session_name):
            tun = self._sessions.pop(session_name, None)
            if tun is None:
                return []
            closed_ports = list(tun.forwards.keys())
            await self._close_tunnel(tun)
            return closed_ports

    async def _stop_all_async(self) -> None:
        for sn in list(self._sessions.keys()):
            await self._stop_session_async(sn)

    async def _list_forwards_async(self) -> list[dict[str, Any]]:
        now = time.time()
        items: list[dict[str, Any]] = []
        for sn, tun in list(self._sessions.items()):
            alive = tun.is_alive()
            err = tun.bridge.last_error if not alive else None
            for lp, (rp, _listener) in list(tun.forwards.items()):
                items.append(
                    {
                        "session_name": sn,
                        "remote_port": rp,
                        "local_port": lp,
                        "local_url": f"http://127.0.0.1:{lp}",
                        "alive": alive,
                        "listening": alive,
                        "pid": os.getpid(),
                        "uptime_sec": int(max(0.0, now - tun.started_at)),
                        "last_error": err,
                        "transport": "asyncssh",
                    }
                )
        return items

    async def _prune_stale_async(self, active_sessions: set[str]) -> list[int]:
        closed: list[int] = []
        for sn in list(self._sessions.keys()):
            if sn not in active_sessions:
                closed.extend(await self._stop_session_async(sn))
        return closed

    # ---------------- 同步对外接口 ----------------

    def get_mux_port(self, session_name: str) -> int | None:
        tun = self._sessions.get(session_name)
        if tun is not None and tun.is_alive() and tun.mux_port:
            return tun.mux_port
        return None

    def has_session(self, session_name: str) -> bool:
        tun = self._sessions.get(session_name)
        return tun is not None and tun.is_alive()

    def ensure_mux(self, session_name: str) -> int:
        return int(self._run(self._ensure_mux_async(session_name), timeout=35.0))

    def start_forward(self, session_name: str, remote_port: int, local_port: int) -> dict[str, Any]:
        return self._run(self._start_forward_async(session_name, remote_port, local_port), timeout=35.0)

    def stop_forward(self, local_port: int) -> bool:
        if self._loop is None or not self._loop.is_running():
            return False
        return bool(self._run(self._stop_forward_async(local_port), timeout=10.0))

    def stop_session(self, session_name: str) -> list[int]:
        if self._loop is None or not self._loop.is_running():
            return []
        return list(self._run(self._stop_session_async(session_name), timeout=10.0))

    def stop_all(self) -> None:
        if self._loop is None or not self._loop.is_running():
            return
        try:
            self._run(self._stop_all_async(), timeout=10.0)
        except Exception:
            pass

    def list_forwards(self) -> list[dict[str, Any]]:
        if self._loop is None or not self._loop.is_running():
            return []
        return list(self._run(self._list_forwards_async(), timeout=10.0))

    def prune_stale(self, active_sessions: set[str]) -> list[int]:
        if self._loop is None or not self._loop.is_running():
            return []
        return list(self._run(self._prune_stale_async(active_sessions), timeout=10.0))
