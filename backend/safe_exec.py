# -*- coding: utf-8 -*-
"""高性能持久 WebSocket 远程执行引擎、内核池复用与后台任务追踪。"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from . import colab_bridge
from .colab_bridge import COLAB_CONFIG_ROOT, _SYNC_LOCK, adopt_runtime, sync_session_files
from .settings import build_subprocess_env, load_config, resolve_colab_exe

_log = logging.getLogger(__name__)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_BASH_RC_RE = re.compile(r"(?:^|\n)__COLAB_RC__:(-?\d+)\s*$")
_TOKEN_REFRESH_MARGIN_SEC = 300.0
_ORPHAN_KERNEL_IDLE_AGE_SEC = 900.0


def _format_remote_error(raw: str, max_len: int = 220) -> str:
    """清洗 Rich 终端框线与冗长 Python Traceback，提取可读的简明错误信息。"""
    text = str(raw or "").strip()
    if not text:
        return "远端执行失败"
    cleaned_lines: list[str] = []
    for line in text.splitlines():
        s = re.sub(r"[╭╮╰╯│┃─━┌┐└┘├┤┬┴┼]+", " ", line)
        s = re.sub(r"\s+", " ", s).strip()
        if s:
            cleaned_lines.append(s)
    if not cleaned_lines:
        return "远端执行失败"
    joined = " ".join(cleaned_lines)
    exc_match = re.findall(
        r"([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|Timeout)\s*:.*?)(?=(?:\s+[A-Za-z_]+Error:|\s*$))",
        joined,
    )
    if exc_match:
        summary = exc_match[-1].strip()
    else:
        summary = cleaned_lines[-1] if "Traceback" in joined else joined
    if len(summary) > max_len:
        summary = summary[: max_len - 3].rstrip() + "..."
    return summary


def _kill_proc_tree(proc: subprocess.Popen) -> None:
    try:
        proc.kill()
    except Exception as exc:
        _log.warning("软重置会话 %s 的远端进程清理步骤失败，将继续执行内核销毁: %s", clean, exc)
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass


def _parse_expires_ts(raw: Any) -> float:
    if not raw:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return 0.0


def _read_session_record(session_name: str) -> dict[str, Any] | None:
    """从双端 sessions.json 毫秒级读取会话连接信息（避免每次拉起 CLI 子进程）。"""
    sync_session_files(session_name)
    acc = colab_bridge._active_account_name()
    candidates = [
        COLAB_CONFIG_ROOT / "accounts" / acc / "sessions.json",
        COLAB_CONFIG_ROOT / "sessions.json",
    ]
    with _SYNC_LOCK:
        for path in candidates:
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get(session_name), dict):
                    return dict(data[session_name])
            except Exception:
                continue
    return None


def _save_session_kernel_state(
    session_name: str,
    kernel_id: str | None,
    session_id: str | None = None,
) -> None:
    """原地将已复用的 kernel_id 写回双端 sessions.json，消除下次冷查询开销。"""
    acc = colab_bridge._active_account_name()
    targets = [
        COLAB_CONFIG_ROOT / "sessions.json",
        COLAB_CONFIG_ROOT / "accounts" / acc / "sessions.json",
    ]
    with _SYNC_LOCK:
        for path in targets:
            if not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    continue
                rec = data.get(session_name)
                if not isinstance(rec, dict):
                    continue
                if rec.get("kernel_id") == kernel_id and rec.get("session_id") == session_id:
                    continue
                rec["kernel_id"] = kernel_id
                rec["session_id"] = session_id
                colab_bridge._atomic_write_text(path, json.dumps(data, indent=2))
            except Exception:
                continue


def _effective_proxy_url() -> str | None:
    try:
        cfg = load_config()
        p = str(cfg.get("proxy_url") or "").strip()
        if p:
            return p
    except Exception as exc:
        _log.warning("软重置会话 %s 的远端进程清理步骤失败，将继续执行内核销毁: %s", clean, exc)
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        v = str(os.environ.get(k) or "").strip()
        if v:
            return v
    return None


def _wrap_cwd_init_code(py_code: str) -> str:
    """首次在内核执行时切换工作目录至 /content；若含 from __future__ 导入则使用 compile+exec 避免 SyntaxError。"""
    prefix = (
        "import os as _cs_os\n"
        "_cs_os.makedirs('/content', exist_ok=True)\n"
        "_cs_os.chdir('/content')\n"
    )
    if re.search(r"^\s*from\s+__future__\s+import\b", py_code, re.M):
        return f"{prefix}exec(compile({py_code!r}, '<colab_station>', 'exec'), globals())\n"
    return f"{prefix}{py_code}"


@dataclass
class _KernelChannelEntry:
    session_name: str
    channel: str = "default"
    lock: threading.Lock = field(default_factory=threading.Lock)
    closing: threading.Event = field(default_factory=threading.Event)
    url: str = ""
    token: str = ""
    endpoint: str = ""
    token_expires_at: float = 0.0
    kernel_id: str | None = None
    ws_session_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    ws: Any = None
    cwd_inited: bool = False

    def close_ws(self) -> None:
        ws = self.ws
        self.ws = None
        self.cwd_inited = False
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass


class _PersistentKernelPool:
    """进程内持久 Jupyter WebSocket 内核连接池：将 bash / 监控执行从 10~35s 压缩到 <1s 且零泄漏。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[tuple[str, str], _KernelChannelEntry] = {}
        self._http_clients: dict[str, Any] = {}

    def _entry(self, session_name: str, channel: str = "default") -> _KernelChannelEntry:
        key = (session_name, channel or "default")
        with self._guard:
            ent = self._entries.get(key)
            if ent is None:
                ent = _KernelChannelEntry(session_name=session_name, channel=key[1])
                self._entries[key] = ent
            return ent

    def _other_channel_kernel_ids(self, session_name: str, channel: str) -> set[str]:
        with self._guard:
            return {
                str(ent.kernel_id)
                for (sn, ch), ent in self._entries.items()
                if sn == session_name and ch != channel and ent.kernel_id
            }

    def invalidate(self, session_name: str) -> None:
        with self._guard:
            matched = [(k, ent) for k, ent in self._entries.items() if k[0] == session_name]
        for key, ent in matched:
            ent.closing.set()
            if ent.lock.acquire(blocking=False):
                try:
                    ent.close_ws()
                    ent.kernel_id = None
                    with self._guard:
                        if self._entries.get(key) is ent:
                            self._entries.pop(key, None)
                finally:
                    ent.lock.release()
            else:
                # 若流式任务正持有 ent.lock，立即发内核中断信号并交由循环检测 closing 退出，绝不阻塞
                try:
                    self.interrupt(session_name, channel=ent.channel)
                except Exception:
                    pass

    def prewarm(self, session_name: str, channel: str = "default") -> None:
        """在后台线程静默预热持久 WS 连接，避免首次点击执行时的冷连接延迟。"""
        clean = str(session_name or "").strip()
        if not clean:
            return
        ent = self._entry(clean, channel=channel)
        if ent.ws is not None:
            return

        def _worker() -> None:
            if not ent.lock.acquire(blocking=False):
                return
            try:
                if ent.ws is None:
                    self._connect_ws(ent, force_refresh=False, clear_kernel=False)
            except Exception:
                pass
            finally:
                ent.lock.release()

        threading.Thread(target=_worker, daemon=True, name=f"prewarm-{clean}-{channel}").start()

    def close_all(self) -> None:
        with self._guard:
            entries = list(self._entries.values())
            clients = list(self._http_clients.values())
            self._http_clients.clear()
        for ent in entries:
            with ent.lock:
                ent.close_ws()
        for hc in clients:
            try:
                hc.close()
            except Exception:
                pass

    def _get_http_client(self, proxy_url: str | None):
        import httpx

        key = proxy_url or "__direct__"
        with self._guard:
            hc = self._http_clients.get(key)
            if hc is None or hc.is_closed:
                hc = httpx.Client(
                    proxy=proxy_url if proxy_url else None,
                    timeout=httpx.Timeout(20.0, connect=10.0),
                    trust_env=not bool(proxy_url),
                )
                self._http_clients[key] = hc
            return hc

    def _reset_http_client(self, proxy_url: str | None) -> None:
        key = proxy_url or "__direct__"
        with self._guard:
            old = self._http_clients.pop(key, None)
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

    def _ensure_fresh_session(self, session_name: str, force_refresh: bool = False) -> dict[str, Any]:
        rec = None if force_refresh else _read_session_record(session_name)
        now = time.time()
        exp = _parse_expires_ts(rec.get("token_expires_at")) if rec else 0.0
        needs_refresh = (
            force_refresh
            or not rec
            or not rec.get("url")
            or not rec.get("token")
            or (exp > 0 and exp - now <= _TOKEN_REFRESH_MARGIN_SEC)
        )
        if needs_refresh:
            ep = rec.get("endpoint") if rec else None
            adopt_runtime(session_name=session_name, endpoint=ep)
            rec = _read_session_record(session_name)
        if not rec or not rec.get("url") or not rec.get("token"):
            raise RuntimeError(f"未找到会话 [{session_name}] 的有效代理令牌信息")
        return rec

    def _cleanup_orphan_kernels_bg(
        self,
        base_url: str,
        headers: dict[str, str],
        orphan_ids: list[str],
        proxy_url: str | None,
    ) -> None:
        if not orphan_ids:
            return

        def _worker() -> None:
            import httpx

            try:
                with httpx.Client(
                    proxy=proxy_url if proxy_url else None,
                    timeout=6.0,
                    trust_env=not bool(proxy_url),
                ) as hc:
                    # 温和顺序清理，避免高并发把单进程 jupyter-server 打挂
                    for kid in orphan_ids[:25]:
                        try:
                            hc.delete(f"{base_url}/api/kernels/{kid}", headers=headers)
                        except Exception:
                            pass
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _select_or_start_kernel(
        self,
        ent: _KernelChannelEntry,
        rec: dict[str, Any],
        proxy_url: str | None,
        clear_kernel: bool = False,
    ) -> str:
        base_url = str(rec["url"]).rstrip("/")
        token = str(rec["token"])
        headers = {
            "X-Colab-Runtime-Proxy-Token": token,
            "X-Colab-Client-Agent": "colab-cli",
        }
        hc = self._get_http_client(proxy_url)

        r_k = hc.get(f"{base_url}/api/kernels", headers=headers)
        if r_k.status_code in (401, 403):
            raise PermissionError(f"HTTP {r_k.status_code}")
        r_k.raise_for_status()
        parsed_kernels = r_k.json()
        kernels = parsed_kernels if isinstance(parsed_kernels, list) else []

        by_id = {str(k.get("id")): k for k in kernels if k.get("id")}
        sibling_kids = self._other_channel_kernel_ids(ent.session_name, ent.channel)
        bad_kid = str(ent.kernel_id or (rec.get("kernel_id") if ent.channel == "default" else "") or "") if clear_kernel else ""
        preferred = None if clear_kernel else (ent.kernel_id or (rec.get("kernel_id") if ent.channel == "default" else None))
        chosen_kid: str | None = None
        if preferred and str(preferred) in by_id and str(preferred) not in sibling_kids:
            # 仅复用明确处于 idle 的内核，绝不连回 busy / starting 的卡死内核
            if by_id[str(preferred)].get("execution_state") == "idle":
                chosen_kid = str(preferred)

        if not chosen_kid and kernels:
            any_idle = [
                k for k in kernels
                if str(k.get("id")) not in sibling_kids
                and k.get("execution_state") == "idle"
                and str(k.get("id")) != bad_kid
            ]
            if any_idle:
                any_idle.sort(key=lambda x: str(x.get("last_activity") or ""), reverse=True)
                chosen_kid = str(any_idle[0]["id"])

        if not chosen_kid:
            r_new = hc.post(f"{base_url}/api/kernels", headers=headers, json={"name": "python3"})
            r_new.raise_for_status()
            new_info = r_new.json()
            chosen_kid = str(new_info["id"])

        protected_kids = sibling_kids | {chosen_kid}
        now_ts = time.time()

        def _is_stale_idle(k_item: dict[str, Any]) -> bool:
            if k_item.get("execution_state") != "idle":
                return False
            act_ts = _parse_expires_ts(k_item.get("last_activity"))
            # 仅清理无活动时间戳或连续空闲超过 15 分钟的孤立内核，避免误杀其他工具/网页刚建好的空闲内核
            return act_ts <= 0 or (now_ts - act_ts) >= _ORPHAN_KERNEL_IDLE_AGE_SEC

        orphans = [
            str(k["id"])
            for k in kernels
            if k.get("id")
            and str(k["id"]) not in protected_kids
            and _is_stale_idle(k)
        ]
        if len(orphans) > 2:
            self._cleanup_orphan_kernels_bg(base_url, headers, orphans, proxy_url)

        ent.kernel_id = chosen_kid
        if ent.channel == "default" and rec.get("kernel_id") != chosen_kid:
            _save_session_kernel_state(ent.session_name, chosen_kid, None)
        return chosen_kid

    def _connect_ws(
        self,
        ent: _KernelChannelEntry,
        force_refresh: bool = False,
        clear_kernel: bool = False,
    ) -> None:
        from websockets.sync.client import connect

        now = time.time()
        if (
            not force_refresh
            and not clear_kernel
            and ent.ws is not None
            and ent.token
            and ent.url
            and (ent.token_expires_at <= 0 or ent.token_expires_at - now > _TOKEN_REFRESH_MARGIN_SEC)
        ):
            return

        proxy_url = _effective_proxy_url()
        rec = self._ensure_fresh_session(ent.session_name, force_refresh=force_refresh)
        base_url = str(rec["url"]).rstrip("/")
        token = str(rec["token"])
        endpoint = str(rec.get("endpoint") or "")
        exp_ts = _parse_expires_ts(rec.get("token_expires_at"))

        if (
            not force_refresh
            and not clear_kernel
            and ent.ws is not None
            and ent.url == base_url
            and ent.token == token
            and ent.endpoint == endpoint
        ):
            ent.token_expires_at = exp_ts
            return

        ent.close_ws()
        try:
            kid = self._select_or_start_kernel(ent, rec, proxy_url, clear_kernel=clear_kernel)
        except PermissionError:
            rec = self._ensure_fresh_session(ent.session_name, force_refresh=True)
            base_url = str(rec["url"]).rstrip("/")
            token = str(rec["token"])
            endpoint = str(rec.get("endpoint") or "")
            exp_ts = _parse_expires_ts(rec.get("token_expires_at"))
            kid = self._select_or_start_kernel(ent, rec, proxy_url, clear_kernel=clear_kernel)

        parsed = urlparse(base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        ws_sid = str(uuid.uuid4())
        qs = urlencode({
            "session_id": ws_sid,
            "token": token,
            "colab-runtime-proxy-token": token,
        })
        ws_url = f"{scheme}://{parsed.netloc}/api/kernels/{kid}/channels?{qs}"
        headers = {
            "X-Colab-Runtime-Proxy-Token": token,
            "X-Colab-Client-Agent": "colab-cli",
        }
        ws = connect(
            ws_url,
            additional_headers=headers,
            proxy=proxy_url if proxy_url else True,
            open_timeout=15,
            ping_interval=None,
            ping_timeout=None,
            close_timeout=3,
            max_size=16 * 1024 * 1024,
        )
        ent.url = base_url
        ent.token = token
        ent.endpoint = endpoint
        ent.token_expires_at = exp_ts
        ent.kernel_id = kid
        ent.ws_session_id = ws_sid
        ent.ws = ws
        ent.cwd_inited = False

    def interrupt(self, session_name: str, channel: str = "default") -> bool:
        """向指定会话通道当前运行的内核发送 interrupt 信号（等价 Ctrl+C）。"""
        ent = self._entry(session_name, channel=channel)
        kid = ent.kernel_id
        base_url = ent.url
        token = ent.token
        if not kid or not base_url or not token:
            rec = _read_session_record(session_name)
            if not rec:
                return False
            kid = kid or rec.get("kernel_id")
            base_url = base_url or str(rec.get("url") or "").rstrip("/")
            token = token or str(rec.get("token") or "")
        if not kid or not base_url or not token:
            return False
        try:
            proxy_url = _effective_proxy_url()
            hc = self._get_http_client(proxy_url)
            headers = {
                "X-Colab-Runtime-Proxy-Token": token,
                "X-Colab-Client-Agent": "colab-cli",
            }
            resp = hc.post(f"{base_url}/api/kernels/{kid}/interrupt", headers=headers)
            return resp.status_code < 400
        except Exception:
            return False

    def _reattach_same_kernel(self, ent: _KernelChannelEntry) -> str:
        """
        流式执行中途遇到 WS 意外断连（如 Colab 代理 60s 切连接）时，
        保持相同 kernel_id 与 ws_session_id 无损重连继续接收后续 IOPub 日志。
        返回: 'reattached' | 'idle' | 'dead'
        """
        from websockets.sync.client import connect

        kid = ent.kernel_id
        if not kid:
            return "dead"
        proxy_url = _effective_proxy_url()
        rec = self._ensure_fresh_session(ent.session_name, force_refresh=False)
        hc = self._get_http_client(proxy_url)

        def _check_state(r_rec: dict[str, Any]) -> str:
            b_url = str(r_rec["url"]).rstrip("/")
            tok = str(r_rec["token"])
            hdr = {
                "X-Colab-Runtime-Proxy-Token": tok,
                "X-Colab-Client-Agent": "colab-cli",
            }
            resp = hc.get(f"{b_url}/api/kernels/{kid}", headers=hdr)
            if resp.status_code in (401, 403):
                raise PermissionError(f"HTTP {resp.status_code}")
            if resp.status_code == 404:
                return "dead"
            resp.raise_for_status()
            info = resp.json() if isinstance(resp.json(), dict) else {}
            return str(info.get("execution_state") or "busy")

        try:
            k_state = _check_state(rec)
        except PermissionError:
            rec = self._ensure_fresh_session(ent.session_name, force_refresh=True)
            k_state = _check_state(rec)

        if k_state == "dead":
            ent.close_ws()
            ent.kernel_id = None
            return "dead"

        base_url = str(rec["url"]).rstrip("/")
        token = str(rec["token"])
        parsed = urlparse(base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        qs = urlencode({
            "session_id": ent.ws_session_id,
            "token": token,
            "colab-runtime-proxy-token": token,
        })
        ws_url = f"{scheme}://{parsed.netloc}/api/kernels/{kid}/channels?{qs}"
        headers = {
            "X-Colab-Runtime-Proxy-Token": token,
            "X-Colab-Client-Agent": "colab-cli",
        }
        ent.close_ws()
        ent.ws = connect(
            ws_url,
            additional_headers=headers,
            proxy=proxy_url if proxy_url else True,
            open_timeout=15,
            ping_interval=None,
            ping_timeout=None,
            close_timeout=3,
            max_size=16 * 1024 * 1024,
        )
        ent.url = base_url
        ent.token = token
        ent.token_expires_at = _parse_expires_ts(rec.get("token_expires_at"))
        ent.cwd_inited = True
        return "idle" if k_state == "idle" else "reattached"

    def execute_stream(
        self,
        session_name: str,
        py_code: str,
        idle_timeout: int = 600,
        channel: str = "default",
        cancel_event: threading.Event | None = None,
    ):
        """流式执行 Python 代码并实时逐块产出事件（chunk / done / error），含 20s 轻量保活与断线无损重连。"""
        ent = self._entry(session_name, channel=channel)
        t0 = time.time()
        stream_completed = False
        sent_execute = False
        with ent.lock:
            ent.closing.clear()
            last_err = ""
            force_refresh = False
            clear_kernel = False

            try:
                for attempt in range(1, 3):
                    emitted_any = False
                    try:
                        self._connect_ws(ent, force_refresh=force_refresh, clear_kernel=clear_kernel)
                        force_refresh = False
                        clear_kernel = False

                        code_to_run = py_code if ent.cwd_inited else _wrap_cwd_init_code(py_code)

                        msg_id = str(uuid.uuid4())
                        req = {
                            "header": {
                                "msg_id": msg_id,
                                "username": "colab",
                                "session": ent.ws_session_id,
                                "msg_type": "execute_request",
                                "version": "5.3",
                            },
                            "parent_header": {},
                            "metadata": {},
                            "content": {
                                "code": code_to_run,
                                "silent": False,
                                "store_history": False,
                                "user_expressions": {},
                                "allow_stdin": False,
                                "stop_on_error": True,
                            },
                            "buffers": [],
                            "channel": "shell",
                        }
                        ent.ws.send(json.dumps(req))
                        sent_execute = True

                        rc = 0
                        got_idle = False
                        got_reply = False
                        idle_limit = max(30.0, float(idle_timeout))
                        idle_deadline = time.monotonic() + idle_limit
                        drain_deadline: float | None = None
                        last_ping_at = time.monotonic()
                        reconnects = 0
                        last_err_text = ""
                        finished_during_disconnect = False

                        while not (got_idle and got_reply):
                            if (cancel_event is not None and cancel_event.is_set()) or ent.closing.is_set():
                                self.interrupt(session_name, channel=channel)
                                ent.close_ws()
                                stream_completed = True
                                yield {
                                    "type": "done",
                                    "ok": False,
                                    "returncode": -2,
                                    "cancelled": True,
                                    "elapsed_sec": round(time.time() - t0, 2),
                                    "message": "会话已重置或被手动停止",
                                }
                                return

                            now_m = time.monotonic()
                            # 每 20 秒发送一次非阻塞轻量 WS Ping 维持上行活跃，防止 Colab 代理 60s 静默断开
                            if not got_reply and now_m - last_ping_at >= 20.0:
                                last_ping_at = now_m
                                try:
                                    if ent.ws is not None and hasattr(ent.ws, "ping"):
                                        ent.ws.ping()
                                except Exception:
                                    pass

                            if got_reply:
                                if drain_deadline is None:
                                    drain_deadline = now_m + 0.5
                                left = drain_deadline - now_m
                                if left <= 0:
                                    break
                                recv_t = min(left, 0.5)
                            else:
                                left = idle_deadline - now_m
                                if left <= 0:
                                    raise TimeoutError(f"远端连续 {int(idle_limit)}s 无新输出超时")
                                recv_t = min(left, 0.5)

                            try:
                                raw = ent.ws.recv(timeout=recv_t)
                            except TimeoutError:
                                if got_reply:
                                    break
                                continue
                            except Exception as recv_exc:
                                if got_reply:
                                    break
                                if reconnects < 6 and ent.kernel_id:
                                    reconnects += 1
                                    time.sleep(min(2.0, 0.4 * reconnects))
                                    try:
                                        re_state = self._reattach_same_kernel(ent)
                                        last_ping_at = time.monotonic()
                                        if re_state == "idle":
                                            finished_during_disconnect = True
                                            emitted_any = True
                                            yield {
                                                "type": "chunk",
                                                "stream": "stderr",
                                                "text": "\n[连接保活] 代理切换期间远端任务已结束，尾部日志或退出码可能缺失，请核验远端状态。\n",
                                            }
                                            break
                                        if re_state == "reattached":
                                            emitted_any = True
                                            yield {
                                                "type": "chunk",
                                                "stream": "stdout",
                                                "text": "\n[连接保活] 检测到代理切换，已自动无损重连并继续接收日志...\n",
                                            }
                                            continue
                                    except Exception:
                                        pass
                                raise recv_exc

                            msg = json.loads(raw)
                            if msg.get("parent_header", {}).get("msg_id") != msg_id:
                                continue
                            idle_deadline = time.monotonic() + idle_limit
                            mtype = msg.get("msg_type") or msg.get("header", {}).get("msg_type")
                            content = msg.get("content") or {}

                            if mtype == "stream":
                                name = content.get("name") or "stdout"
                                txt = content.get("text") or ""
                                if txt:
                                    emitted_any = True
                                    yield {"type": "chunk", "stream": name, "text": txt}
                            elif mtype == "error":
                                ename = str(content.get("ename") or "Error")
                                evalue = str(content.get("evalue") or "")
                                if ename == "SystemExit":
                                    try:
                                        rc = int(evalue) if str(evalue).strip("-").isdigit() else 1
                                    except Exception:
                                        rc = 1
                                else:
                                    rc = 1
                                    err_line = f"{ename}: {evalue}".strip(": ")
                                    last_err_text = err_line
                                    emitted_any = True
                                    yield {"type": "chunk", "stream": "stderr", "text": err_line + "\n"}
                            elif mtype == "status" and content.get("execution_state") == "idle":
                                got_idle = True
                            elif mtype == "execute_reply":
                                got_reply = True
                                if content.get("status") == "error" and rc == 0:
                                    ename = str(content.get("ename") or "Error")
                                    evalue = str(content.get("evalue") or "")
                                    if ename == "SystemExit":
                                        try:
                                            rc = int(evalue) if str(evalue).strip("-").isdigit() else 1
                                        except Exception:
                                            rc = 1
                                    else:
                                        rc = 1
                                        if not last_err_text:
                                            err_line = f"{ename}: {evalue}".strip(": ")
                                            last_err_text = err_line
                                            emitted_any = True
                                            yield {"type": "chunk", "stream": "stderr", "text": err_line + "\n"}

                        ent.cwd_inited = True
                        stream_completed = True
                        yield {
                            "type": "done",
                            "ok": (rc == 0) and (not finished_during_disconnect),
                            "returncode": -3 if finished_during_disconnect else rc,
                            "cancelled": False,
                            "disconnected_while_finishing": finished_during_disconnect,
                            "elapsed_sec": round(time.time() - t0, 2),
                            "error": (
                                "代理切换期间远端任务已结束，无法确认真实退出码"
                                if finished_during_disconnect
                                else (last_err_text if rc != 0 else "")
                            ),
                        }
                        return

                    except Exception as exc:
                        ent.close_ws()
                        msg = _format_remote_error(str(exc))
                        last_err = msg
                        low = msg.lower()
                        is_timeout = isinstance(exc, TimeoutError) or ("超时" in msg) or ("timeout" in low)
                        if any(k in low for k in ("401", "403", "forbidden", "unauthorized")):
                            force_refresh = True
                        if is_timeout or any(k in low for k in ("404", "not found", "500", "dead", "closed", "1011", "broken")):
                            clear_kernel = True
                        # 只有尚未输出任何内容且首次连接失败时才自动重试，避免重复跑启动脚本
                        if not emitted_any and attempt < 2:
                            sent_execute = False
                            time.sleep(0.35)
                            continue
                        ent.kernel_id = None
                        stream_completed = True
                        yield {
                            "type": "error",
                            "ok": False,
                            "returncode": -1,
                            "elapsed_sec": round(time.time() - t0, 2),
                            "error": last_err or "远端执行失败",
                        }
                        return
            finally:
                # 消费者提前弃用生成器（如 GeneratorExit）时主动中断远端内核并关闭 WS，防止残留任务持续占锁
                if not stream_completed and sent_execute:
                    try:
                        self.interrupt(session_name, channel=channel)
                    except Exception:
                        pass
                    ent.close_ws()

    def execute(
        self,
        session_name: str,
        py_code: str,
        timeout: int = 35,
        retries: int = 2,
        channel: str = "default",
    ) -> tuple[str, str, int, int]:
        """在持久 WebSocket 内核连接上执行 Python 代码，返回 (stdout, stderr, rc, attempts)。"""
        ent = self._entry(session_name, channel=channel)
        with ent.lock:
            ent.closing.clear()
            last_err = ""
            force_refresh = False
            clear_kernel = False
            max_attempts = max(1, int(retries))

            for attempt in range(1, max_attempts + 1):
                had_output = False
                try:
                    self._connect_ws(ent, force_refresh=force_refresh, clear_kernel=clear_kernel)
                    force_refresh = False
                    clear_kernel = False

                    code_to_run = py_code if ent.cwd_inited else _wrap_cwd_init_code(py_code)

                    msg_id = str(uuid.uuid4())
                    req = {
                        "header": {
                            "msg_id": msg_id,
                            "username": "colab",
                            "session": ent.ws_session_id,
                            "msg_type": "execute_request",
                            "version": "5.3",
                        },
                        "parent_header": {},
                        "metadata": {},
                        "content": {
                            "code": code_to_run,
                            "silent": False,
                            "store_history": False,
                            "user_expressions": {},
                            "allow_stdin": False,
                            "stop_on_error": True,
                        },
                        "buffers": [],
                        "channel": "shell",
                    }
                    ent.ws.send(json.dumps(req))

                    stdout_parts: list[str] = []
                    stderr_parts: list[str] = []
                    rc = 0
                    got_idle = False
                    got_reply = False
                    deadline = time.monotonic() + max(1.0, float(timeout))
                    drain_deadline: float | None = None

                    while not (got_idle and got_reply):
                        now_m = time.monotonic()
                        if got_reply:
                            if drain_deadline is None:
                                drain_deadline = min(deadline, now_m + 0.5)
                            left = drain_deadline - now_m
                            if left <= 0:
                                break
                        else:
                            left = deadline - now_m
                            if left <= 0:
                                raise TimeoutError(f"远端执行超过 {timeout}s 超时")
                        try:
                            raw = ent.ws.recv(timeout=min(left, 5.0 if got_idle else left))
                        except TimeoutError:
                            if got_reply:
                                break
                            continue
                        msg = json.loads(raw)
                        if msg.get("parent_header", {}).get("msg_id") != msg_id:
                            continue
                        mtype = msg.get("msg_type") or msg.get("header", {}).get("msg_type")
                        content = msg.get("content") or {}
                        if mtype == "stream":
                            name = content.get("name")
                            txt = content.get("text") or ""
                            if txt:
                                had_output = True
                            if name == "stderr":
                                stderr_parts.append(txt)
                            else:
                                stdout_parts.append(txt)
                        elif mtype == "error":
                            ename = str(content.get("ename") or "Error")
                            evalue = str(content.get("evalue") or "")
                            if ename == "SystemExit":
                                try:
                                    rc = int(evalue) if str(evalue).strip("-").isdigit() else 1
                                except Exception:
                                    rc = 1
                            else:
                                rc = 1
                                had_output = True
                                stderr_parts.append(f"{ename}: {evalue}".strip(": "))
                        elif mtype == "status" and content.get("execution_state") == "idle":
                            got_idle = True
                        elif mtype == "execute_reply":
                            got_reply = True
                            if content.get("status") == "error" and rc == 0:
                                ename = str(content.get("ename") or "Error")
                                evalue = str(content.get("evalue") or "")
                                if ename == "SystemExit":
                                    try:
                                        rc = int(evalue) if str(evalue).strip("-").isdigit() else 1
                                    except Exception:
                                        rc = 1
                                else:
                                    rc = 1
                                    if not stderr_parts:
                                        stderr_parts.append(f"{ename}: {evalue}".strip(": "))

                    ent.cwd_inited = True
                    return "".join(stdout_parts), "".join(stderr_parts), rc, attempt

                except Exception as exc:
                    ent.close_ws()
                    msg = _format_remote_error(str(exc))
                    last_err = msg
                    low = msg.lower()
                    is_timeout = isinstance(exc, TimeoutError) or ("超时" in msg) or ("timeout" in low)
                    if any(k in low for k in ("401", "403", "forbidden", "unauthorized")):
                        force_refresh = True
                    if is_timeout or any(k in low for k in ("404", "not found", "500", "dead", "closed", "1011", "broken")):
                        clear_kernel = True
                        if attempt >= max_attempts:
                            ent.kernel_id = None
                    # 若远端已经产生输出则绝不盲目重跑（避免带副作用命令被重复执行）
                    if had_output:
                        break
                    if attempt < max_attempts:
                        time.sleep(0.35)

            raise RuntimeError(last_err or "远端执行失败")


kernel_pool = _PersistentKernelPool()


def invalidate_session(session_name: str) -> None:
    """丢弃指定会话的持久内核缓存（销毁或重置运行时时调用）。"""
    kernel_pool.invalidate(session_name)


def prewarm_session(session_name: str) -> None:
    """后台静默预热指定会话的控制台持久 WS 连接。"""
    kernel_pool.prewarm(session_name, channel="default")


def close_all_kernels() -> None:
    """关闭所有本地持久内核 WebSocket/HTTP 连接（服务退出时调用）。"""
    kernel_pool.close_all()


def _exec_via_colab_cli(
    session_name: str,
    py_payload: str,
    timeout: int = 35,
    retries: int = 2,
) -> dict[str, Any]:
    """兜底回退路径：当本地直连依赖不可用时经由 `colab exec` 子进程执行。"""
    colab_exe = resolve_colab_exe()
    if not colab_exe:
        raise RuntimeError("尚未安装 google-colab-cli (colab.exe)")

    sync_session_files(session_name)
    with tempfile.NamedTemporaryFile("w", suffix=".py", encoding="utf-8", delete=False) as tf:
        tf.write(py_payload)
        tmp_path = tf.name

    env = build_subprocess_env()
    last_err = ""
    t0 = time.time()
    try:
        for attempt in range(1, max(1, retries) + 1):
            proc = subprocess.Popen(
                [colab_exe, "exec", "-s", session_name, "-f", tmp_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=CREATE_NO_WINDOW,
            )
            try:
                out, err = proc.communicate(timeout=timeout)
                rc = proc.returncode
                if rc == 0:
                    urls = _TUNNEL_URL_RE.findall(out + "\n" + err)
                    return {
                        "ok": True,
                        "returncode": 0,
                        "stdout": out,
                        "stderr": err,
                        "elapsed_sec": round(time.time() - t0, 2),
                        "attempts": attempt,
                        "detected_tunnel_url": urls[-1] if urls else None,
                    }
                last_err = _format_remote_error(err or out or f"rc={rc}")
                if attempt < retries and any(k in last_err for k in ("401", "Connection was lost", "SSL", "EOF")):
                    try:
                        adopt_runtime(session_name=session_name)
                    except Exception:
                        pass
            except subprocess.TimeoutExpired:
                _kill_proc_tree(proc)
                last_err = f"执行超过 {timeout}s 已强杀（防 CLI 假死）"
            if attempt < retries:
                time.sleep(1.0)

        return {
            "ok": False,
            "returncode": -1,
            "stdout": "",
            "stderr": last_err,
            "elapsed_sec": round(time.time() - t0, 2),
            "attempts": retries,
            "detected_tunnel_url": None,
        }
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass


def interrupt_exec(session_name: str, channel: str = "default") -> bool:
    """中断指定会话当前正在执行的控制台命令。"""
    return kernel_pool.interrupt(session_name, channel=channel)


def _build_bash_stream_payload(code: str) -> str:
    return (
        "import os, subprocess, sys\n"
        "env = os.environ.copy()\n"
        "env['PYTHONUNBUFFERED'] = '1'\n"
        f"cmd = {code!r}\n"
        "p = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, errors='replace', env=env)\n"
        "try:\n"
        "    for line in iter(p.stdout.readline, ''):\n"
        "        sys.stdout.write(line)\n"
        "        sys.stdout.flush()\n"
        "finally:\n"
        "    if p.stdout:\n"
        "        p.stdout.close()\n"
        "rc = p.wait()\n"
        "print(f'\\n__COLAB_RC__:{rc}', flush=True)\n"
    )


_BASH_RC_MARKER = "__COLAB_RC__:"
_BASH_RC_COMPLETE_RE = re.compile(r"(?:^|\n)__COLAB_RC__:(-?\d+)\r?\n\s*$")


def _split_partial_rc_tail(text: str) -> tuple[str, str]:
    """将可能被跨 chunk 截断的 `\\n__COLAB_RC__:<digits>` 尾部暂存，其余部分立即流式输出。"""
    if not text:
        return "", ""
    # 检查末尾是否已出现完整标记前缀但尚未收全退出码及结尾换行
    idx = text.rfind(_BASH_RC_MARKER)
    if idx != -1:
        tail = text[idx:]
        if re.fullmatch(r"__COLAB_RC__:-?\d*", tail):
            cut = idx - 1 if idx > 0 and text[idx - 1] == "\n" else idx
            return text[:cut], text[cut:]
    # 检查末尾是否命中 `\n__COLAB_RC__:` 的任意真前缀（最多 14 个字符）
    max_probe = min(len(text), len(_BASH_RC_MARKER) + 1)
    for k in range(max_probe, 0, -1):
        suffix = text[-k:]
        if ("\n" + _BASH_RC_MARKER).startswith(suffix) or _BASH_RC_MARKER.startswith(suffix):
            return text[:-k], suffix
    return text, ""


def _stream_kernel_with_rc_and_tunnel(
    session_name: str,
    py_payload: str,
    *,
    parse_rc: bool,
    idle_timeout: int = 600,
    cancel_event: threading.Event | None = None,
):
    """流式消费持久内核执行输出，统一处理跨 chunk 的 __COLAB_RC__ 剥离与隧道 URL 探测。"""
    detected_tunnel: str | None = None
    bash_rc: int | None = None
    pending_stdout = ""

    for ev in kernel_pool.execute_stream(
        session_name=session_name,
        py_code=py_payload,
        idle_timeout=idle_timeout,
        channel="default",
        cancel_event=cancel_event,
    ):
        if ev.get("type") == "chunk":
            txt = str(ev.get("text") or "")
            stream_name = ev.get("stream") or "stdout"
            if parse_rc and stream_name == "stdout":
                combined = pending_stdout + txt
                pending_stdout = ""
                m = _BASH_RC_COMPLETE_RE.search(combined)
                if m:
                    bash_rc = int(m.group(1))
                    txt = combined[: m.start()]
                else:
                    txt, pending_stdout = _split_partial_rc_tail(combined)
            urls = _TUNNEL_URL_RE.findall(txt)
            if urls:
                detected_tunnel = urls[-1]
                ev["detected_tunnel_url"] = detected_tunnel
            ev["text"] = txt
            if txt or ev.get("detected_tunnel_url"):
                yield ev
            continue

        if parse_rc and pending_stdout:
            m = _BASH_RC_RE.search(pending_stdout)
            if m:
                bash_rc = int(m.group(1))
                leftover = pending_stdout[: m.start()]
            else:
                leftover = pending_stdout
            pending_stdout = ""
            if leftover:
                flush_ev: dict[str, Any] = {"type": "chunk", "stream": "stdout", "text": leftover}
                urls = _TUNNEL_URL_RE.findall(leftover)
                if urls:
                    detected_tunnel = urls[-1]
                    flush_ev["detected_tunnel_url"] = detected_tunnel
                yield flush_ev

        if ev.get("type") == "done":
            if parse_rc and bash_rc is not None:
                ev["returncode"] = bash_rc
                ev["ok"] = bash_rc == 0
                if ev.get("disconnected_while_finishing"):
                    ev["disconnected_while_finishing"] = False
                    ev["error"] = "" if bash_rc == 0 else ev.get("error", "")
            if detected_tunnel:
                ev["detected_tunnel_url"] = detected_tunnel
        yield ev


def exec_stream(
    session_name: str,
    code: str,
    language: str = "bash",
    idle_timeout: int = 600,
    cancel_event: threading.Event | None = None,
):
    """流式执行远端 Bash / Python 代码，逐块产出实时日志与隧道地址探测事件。"""
    is_bash = str(language).lower() == "bash"
    py_payload = _build_bash_stream_payload(code) if is_bash else code
    yield from _stream_kernel_with_rc_and_tunnel(
        session_name,
        py_payload,
        parse_rc=is_bash,
        idle_timeout=idle_timeout,
        cancel_event=cancel_event,
    )


def exec_local_script_stream(
    session_name: str,
    local_script_path: str,
    companion_py_path: str | None = None,
    script_args: dict[str, Any] | None = None,
    extra_args: str = "",
    override_command: str = "",
    idle_timeout: int = 600,
    cancel_event: threading.Event | None = None,
):
    """将本地脚本及其配套 .py 同步至远端临时目录并流式执行。"""
    from .local_scripts import build_local_script_exec_payload

    built = build_local_script_exec_payload(
        local_script_path=local_script_path,
        companion_py_path=companion_py_path,
        script_args=script_args,
        extra_args=extra_args,
        override_command=override_command,
    )
    yield from _stream_kernel_with_rc_and_tunnel(
        session_name,
        built["py_payload"],
        parse_rc=True,
        idle_timeout=idle_timeout,
        cancel_event=cancel_event,
    )


def exec_local_script_safe(
    session_name: str,
    local_script_path: str,
    companion_py_path: str | None = None,
    script_args: dict[str, Any] | None = None,
    extra_args: str = "",
    override_command: str = "",
    timeout: int = 35,
    retries: int = 3,
) -> dict[str, Any]:
    """同步方式将本地脚本与配套 .py 上传至远端并执行（供 /api/exec 兼容调用）。"""
    from .local_scripts import build_local_script_exec_payload

    built = build_local_script_exec_payload(
        local_script_path=local_script_path,
        companion_py_path=companion_py_path,
        script_args=script_args,
        extra_args=extra_args,
        override_command=override_command,
    )
    t0 = time.time()
    out, err, rc, attempts = kernel_pool.execute(
        session_name=session_name,
        py_code=built["py_payload"],
        timeout=timeout,
        retries=min(max(1, retries), 3),
        channel="default",
    )
    m = _BASH_RC_RE.search(out)
    if m:
        rc = int(m.group(1))
        out = out[: m.start()]
    urls = _TUNNEL_URL_RE.findall(out + "\n" + err)
    return {
        "ok": rc == 0,
        "returncode": rc,
        "stdout": out,
        "stderr": err.strip() if rc != 0 else err,
        "elapsed_sec": round(time.time() - t0, 2),
        "attempts": attempts,
        "detected_tunnel_url": urls[-1] if urls else None,
    }


def exec_safe(
    session_name: str,
    code: str,
    language: str = "python",
    timeout: int = 35,
    retries: int = 3,
    channel: str = "default",
) -> dict[str, Any]:
    """
    通过进程内持久 WebSocket 内核连接池快速执行远程 Python / Bash 代码；
    极速免冷启动、自动复用单一内核并清洗异常输出。
    """
    is_bash = str(language).lower() == "bash"
    if is_bash:
        py_payload = (
            "import subprocess, sys\n"
            f"cmd = {code!r}\n"
            "p = subprocess.run(cmd, shell=True, text=True, capture_output=True)\n"
            "if p.stdout:\n"
            "    print(p.stdout, end='')\n"
            "if p.stderr:\n"
            "    print(p.stderr, end='', file=sys.stderr)\n"
            "print(f'\\n__COLAB_RC__:{p.returncode}', flush=True)\n"
        )
    else:
        py_payload = code

    t0 = time.time()
    try:
        import httpx  # noqa: F401
        import websockets.sync.client  # noqa: F401
    except ImportError:
        # 仅在确实缺少直连依赖时回退 CLI 子进程模式，避免掩盖运行时内部 ImportError 导致重复执行
        cli_payload = py_payload
        if is_bash:
            cli_payload = (
                "import subprocess, sys\n"
                f"cmd = {code!r}\n"
                "p = subprocess.run(cmd, shell=True, text=True, capture_output=True)\n"
                "if p.stdout:\n"
                "    print(p.stdout, end='')\n"
                "if p.stderr:\n"
                "    print(p.stderr, end='', file=sys.stderr)\n"
                "if p.returncode != 0:\n"
                "    sys.exit(p.returncode)\n"
            )
        return _exec_via_colab_cli(session_name, cli_payload, timeout=timeout, retries=retries)

    try:
        out, err, rc, attempts = kernel_pool.execute(
            session_name=session_name,
            py_code=py_payload,
            timeout=timeout,
            retries=min(max(1, retries), 3),
            channel=channel,
        )
        if is_bash:
            m = _BASH_RC_RE.search(out)
            if m:
                rc = int(m.group(1))
                out = out[: m.start()]
        urls = _TUNNEL_URL_RE.findall(out + "\n" + err)
        return {
            "ok": rc == 0,
            "returncode": rc,
            "stdout": out,
            "stderr": err.strip() if rc != 0 else err,
            "elapsed_sec": round(time.time() - t0, 2),
            "attempts": attempts,
            "detected_tunnel_url": urls[-1] if urls else None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "returncode": -1,
            "stdout": "",
            "stderr": _format_remote_error(str(exc)),
            "elapsed_sec": round(time.time() - t0, 2),
            "attempts": max(1, retries),
            "detected_tunnel_url": None,
        }


_METRICS_REMOTE_SCRIPT = """
import json
import os
import shutil
import subprocess
import time

def read_cpu_times():
    with open("/proc/stat", "r", encoding="utf-8") as f:
        parts = f.readline().split()
    vals = [int(x) for x in parts[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals)
    return idle, total

cpu_pct = 0.0
try:
    i1, t1 = read_cpu_times()
    time.sleep(0.15)
    i2, t2 = read_cpu_times()
    dt = t2 - t1
    di = i2 - i1
    if dt > 0:
        cpu_pct = max(0.0, min(100.0, (1.0 - (di / dt)) * 100.0))
except Exception:
    cpu_pct = 0.0

load_1m = 0.0
try:
    load_1m = round(os.getloadavg()[0], 2)
except Exception:
    load_1m = 0.0

cores = os.cpu_count() or 1

mem_total_gb = 0.0
mem_used_gb = 0.0
mem_pct = 0.0
try:
    info = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as f:
        for line in f:
            if ":" in line:
                k, v = line.split(":", 1)
                info[k.strip()] = int(v.strip().split()[0])
    total_kb = info.get("MemTotal", 0)
    avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
    if total_kb > 0:
        used_kb = max(0, total_kb - avail_kb)
        mem_total_gb = round(total_kb / (1024 * 1024), 2)
        mem_used_gb = round(used_kb / (1024 * 1024), 2)
        mem_pct = round(used_kb * 100.0 / total_kb, 1)
except Exception:
    pass

mount_path = "/content" if os.path.exists("/content") else "/"
du = shutil.disk_usage(mount_path)
gb = 1024 ** 3
disk_total = round(du.total / gb, 2)
disk_used = round(du.used / gb, 2)
disk_free = round(du.free / gb, 2)
disk_pct = round((du.used * 100.0 / du.total) if du.total else 0.0, 1)

gpus = []
try:
    p = subprocess.run(
        [
            "nvidia-smi",
            "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if p.returncode == 0 and p.stdout.strip():
        for row in p.stdout.strip().splitlines():
            cols = [c.strip() for c in row.split(",")]
            if len(cols) >= 4:
                def _num(s):
                    try:
                        return float(s)
                    except Exception:
                        return 0.0
                m_used = _num(cols[2])
                m_total = _num(cols[3])
                m_pct = round((m_used * 100.0 / m_total) if m_total > 0 else 0.0, 1)
                temp = _num(cols[4]) if len(cols) >= 5 else None
                gpus.append({
                    "name": cols[0],
                    "util_pct": round(_num(cols[1]), 1),
                    "mem_used_mb": round(m_used, 1),
                    "mem_total_mb": round(m_total, 1),
                    "mem_pct": m_pct,
                    "temp_c": round(temp, 0) if temp is not None and temp > 0 else None,
                })
except Exception:
    pass

payload = {
    "collected_at": time.time(),
    "cpu": {"percent": round(cpu_pct, 1), "cores": cores, "load_1m": load_1m},
    "memory": {"used_gb": mem_used_gb, "total_gb": mem_total_gb, "percent": mem_pct},
    "gpu": {"available": bool(gpus), "items": gpus},
    "disk": {
        "mount": mount_path,
        "used_gb": disk_used,
        "total_gb": disk_total,
        "free_gb": disk_free,
        "percent": disk_pct,
    },
}
print("__METRICS_JSON__:" + json.dumps(payload, ensure_ascii=False))
""".strip()


def collect_runtime_metrics(session_name: str) -> dict[str, Any]:
    """实时采集指定 Colab 运行时的 CPU、GPU、内存与硬盘占用情况。"""
    clean = str(session_name or "").strip()
    if not clean:
        raise ValueError("session_name 不能为空")

    res = exec_safe(clean, _METRICS_REMOTE_SCRIPT, language="python", timeout=15, retries=2, channel="metrics")
    if not res.get("ok"):
        raise RuntimeError(_format_remote_error(res.get("stderr") or "采集远端资源负载失败"))

    stdout = res.get("stdout") or ""
    for line in reversed(stdout.splitlines()):
        s = line.strip()
        if s.startswith("__METRICS_JSON__:"):
            raw = s[len("__METRICS_JSON__:") :].strip()
            data = json.loads(raw)
            data["session_name"] = clean
            data["elapsed_sec"] = res.get("elapsed_sec")
            return data

    raise RuntimeError(_format_remote_error(f"未能解析远端资源采样结果: {stdout[:200]}"))


_SOFT_RESET_REMOTE_SCRIPT = """
import json
import os
import signal
import subprocess
import time

my_pid = os.getpid()

# 1. 构建完整的受保护祖先链（当前内核 -> jupyter-server -> PID 1）
def _read_ppid_and_pgid(pid):
    ppid, pgid = 0, 0
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        rparen = raw.rfind(")")
        if rparen != -1:
            fields = raw[rparen + 2 :].split()
            if len(fields) >= 3:
                ppid = int(fields[1])
                pgid = int(fields[2])
    except Exception:
        pass
    return ppid, pgid

def _read_cmdline(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return f.read().replace(b"\\x00", b" ").decode("utf-8", errors="replace").strip()
    except Exception:
        return ""

def _read_cwd(pid):
    try:
        return os.readlink(f"/proc/{pid}/cwd")
    except Exception:
        return ""

protected_pids = {1, my_pid}
cur = my_pid
for _ in range(32):
    ppid, _ = _read_ppid_and_pgid(cur)
    if ppid <= 1 or ppid in protected_pids:
        break
    protected_pids.add(ppid)
    cur = ppid

# 系统基础设施关键字白名单：绝不误杀 Colab 内核网关、代理节点、SSH 通道与云盘挂载守护进程
_PROTECTED_KEYWORDS = (
    "jupyter-server",
    "jupyter-notebook",
    "jupyter-lab",
    "ipykernel_launcher",
    "colab_kernel_launcher",
    "dap_multiplexer",
    "oom_monitor",
    "kernel_manager_proxy",
    "language_service",
    "/datalab/",
    "/tools/node/",
    "colab-fileshim",
    "colab_daemon",
    "sshd",
    "fusermount",
    "drive",
    "google-drive",
    "tini",
    "dumb-init",
    "systemd",
    "rsyslogd",
    "dbus-daemon",
    "udevd",
)

def _is_protected_proc(pid, cmdline):
    if pid in protected_pids or pid <= 1:
        return True
    low = cmdline.lower()
    if not low:
        return True
    for kw in _PROTECTED_KEYWORDS:
        if kw in low:
            # 特例 1：用户脚本路径恰好包含 drive（如 /content/drive/.../start_*.sh）不应被当作挂载守护进程保护
            if kw == "drive" and ("/content/drive/" in low) and not ("fuse" in low or "mount" in low or "drive_fs" in low or "drivefs" in low):
                continue
            # 特例 2：仅保护 sshd 主监听进程（/usr/sbin/sshd 或 [listener]），放行清理 sshd: [accepted]/root 等僵尸子会话
            if kw == "sshd" and low.startswith("sshd:") and ("/usr/sbin/sshd" not in low) and ("[listener]" not in low):
                continue
            return True
    return False

# 收集所有受保护进程所在的进程组，避免 killpg 误伤系统进程组
all_procs = {}
protected_pgids = set()
try:
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        cmd = _read_cmdline(pid)
        ppid, pgid = _read_ppid_and_pgid(pid)
        cwd = _read_cwd(pid)
        prot = _is_protected_proc(pid, cmd)
        all_procs[pid] = {"ppid": ppid, "pgid": pgid, "cmd": cmd, "cwd": cwd, "protected": prot}
        if prot and pgid > 0:
            protected_pgids.add(pgid)
except Exception:
    pass

# 2. 收集 GPU 计算进程，并沿父进程链向上揪出外层非系统守护进程（如 serve/server.py）
gpu_pids = []
bg_pids = []
gpu_pid_set = set()
bg_pid_set = set()

try:
    p = subprocess.run(
        ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader,nounits"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if p.returncode == 0 and p.stdout.strip():
        for row in p.stdout.strip().splitlines():
            s = row.strip()
            if s.isdigit():
                pid = int(s)
                info = all_procs.get(pid)
                if info and info["protected"]:
                    continue
                if pid not in protected_pids and pid not in gpu_pid_set:
                    gpu_pid_set.add(pid)
                    gpu_pids.append(pid)
                    # 向上追溯直接/间接非受保护父进程（例如 serve/server.py 拉起的 strata-poly）
                    anc = info["ppid"] if info else 0
                    for _ in range(8):
                        if anc <= 1 or anc in protected_pids:
                            break
                        anc_info = all_procs.get(anc)
                        if not anc_info or anc_info["protected"]:
                            break
                        if anc not in gpu_pid_set and anc not in bg_pid_set:
                            bg_pid_set.add(anc)
                            bg_pids.append(anc)
                        anc = anc_info["ppid"]
except Exception:
    pass

# 3. 扫描 /proc，清理所有用户后台服务与脚本进程（含脱离 GPU 独立存活的 serve/server.py、cloudflared 等）
_USER_SERVICE_KEYWORDS = (
    "serve/server.py",
    "strata-poly",
    "strata-vision",
    "llama-server",
    "cloudflared",
    "vllm",
    "sglang",
    "ollama",
    "comfyui",
    "gradio",
    "uvicorn",
    "gunicorn",
    "tensorboard",
    "ngrok",
    "frpc",
    "/tmp/colab_station_scripts/",
)

for pid, info in all_procs.items():
    if info["protected"] or pid in gpu_pid_set or pid in bg_pid_set:
        continue
    cmd = info["cmd"]
    low = cmd.lower()
    matched = any(k in low for k in _USER_SERVICE_KEYWORDS)
    if not matched:
        if low.startswith("sshd:") and ("/usr/sbin/sshd" not in low) and ("[listener]" not in low):
            matched = True
        # 仅匹配命令行明确运行 /content/ 下用户目录脚本/可执行文件的进程，避免误伤系统代理进程
        elif "/content/" in cmd and not ("drivefs" in low or "fusermount" in low or "colab_kernel" in low or "ipykernel" in low):
            matched = True
    if matched:
        bg_pid_set.add(pid)
        bg_pids.append(pid)

# 4. 统一先 SIGTERM（仅对独立进程组组长 pgid==pid 使用 killpg，避免误伤共享进程组），等待后补 SIGKILL
all_targets = list(gpu_pids) + [x for x in bg_pids if x not in gpu_pid_set]
killed_pgids = set()

for pid in all_targets:
    info = all_procs.get(pid)
    pgid = info["pgid"] if info else 0
    try:
        if pgid == pid and pgid > 1 and pgid not in protected_pgids and pgid not in killed_pgids:
            os.killpg(pgid, signal.SIGTERM)
            killed_pgids.add(pgid)
        else:
            os.kill(pid, signal.SIGTERM)
    except Exception:
        pass

if all_targets:
    time.sleep(0.8)
    for pgid in list(killed_pgids):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except Exception:
            pass
    for pid in all_targets:
        try:
            os.kill(pid, 0)
            os.kill(pid, signal.SIGKILL)
        except Exception:
            pass

print("__RESET_JSON__:" + json.dumps({
    "killed_gpu_pids": gpu_pids,
    "killed_bg_pids": bg_pids,
}, ensure_ascii=False))
""".strip()


def reset_runtime_soft(session_name: str) -> dict[str, Any]:
    """
    快速软重置运行时：保留当前 GPU 实例、/content 文件与 Google Drive 挂载，
    彻底清理占用 GPU 显存的进程及用户后台服务进程（如 serve/server.py、cloudflared 等），
    并销毁/重置所有 Jupyter 内核与本地连接池。
    """
    clean = str(session_name or "").strip()
    if not clean:
        raise ValueError("session_name 不能为空")

    t0 = time.time()
    killed_gpu_pids: list[int] = []
    killed_bg_pids: list[int] = []
    try:
        res = exec_safe(clean, _SOFT_RESET_REMOTE_SCRIPT, language="python", timeout=20, retries=1, channel="metrics")
        stdout = res.get("stdout") or ""
        for line in reversed(stdout.splitlines()):
            s = line.strip()
            if s.startswith("__RESET_JSON__:"):
                payload = json.loads(s[len("__RESET_JSON__:") :].strip())
                if isinstance(payload.get("killed_gpu_pids"), list):
                    killed_gpu_pids = [int(x) for x in payload["killed_gpu_pids"]]
                if isinstance(payload.get("killed_bg_pids"), list):
                    killed_bg_pids = [int(x) for x in payload["killed_bg_pids"]]
                break
    except Exception as exc:
        _log.warning("软重置会话 %s 的远端进程清理步骤失败，将继续执行内核销毁: %s", clean, exc)

    # 销毁该运行时上的全部 Jupyter 内核，彻底释放 Python 内存与显存（超时自动重建连接重试）
    proxy_url = _effective_proxy_url()
    rec = kernel_pool._ensure_fresh_session(clean, force_refresh=False)

    def _delete_all_kernels(session_rec: dict[str, Any]) -> int:
        hc = kernel_pool._get_http_client(proxy_url)
        base_url = str(session_rec["url"]).rstrip("/")
        headers = {
            "X-Colab-Runtime-Proxy-Token": str(session_rec["token"]),
            "X-Colab-Client-Agent": "colab-cli",
        }
        rk = hc.get(f"{base_url}/api/kernels", headers=headers)
        if rk.status_code in (401, 403):
            raise PermissionError(f"HTTP {rk.status_code}")
        rk.raise_for_status()
        parsed_rk = rk.json()
        kernels = parsed_rk if isinstance(parsed_rk, list) else []
        deleted = 0
        for item in kernels:
            kid = item.get("id")
            if not kid:
                continue
            try:
                rd = hc.delete(f"{base_url}/api/kernels/{kid}", headers=headers)
                if rd.status_code < 400 or rd.status_code == 404:
                    deleted += 1
            except Exception:
                pass
        return deleted

    deleted_kernels = 0
    last_reset_exc: Exception | None = None
    for attempt in range(1, 3):
        try:
            deleted_kernels = _delete_all_kernels(rec)
            last_reset_exc = None
            break
        except PermissionError:
            rec = kernel_pool._ensure_fresh_session(clean, force_refresh=True)
            deleted_kernels = _delete_all_kernels(rec)
            last_reset_exc = None
            break
        except Exception as exc:
            last_reset_exc = exc
            low = str(exc).lower()
            if attempt < 2 and any(k in low for k in ("timed out", "timeout", "eof", "closed", "reset", "disconnected")):
                kernel_pool._reset_http_client(proxy_url)
                time.sleep(0.8)
                continue
            raise
    if last_reset_exc is not None:
        raise last_reset_exc

    kernel_pool.invalidate(clean)
    _save_session_kernel_state(clean, None, None)
    prewarm_session(clean)

    return {
        "session_name": clean,
        "killed_gpu_pids": killed_gpu_pids,
        "killed_bg_pids": killed_bg_pids,
        "deleted_kernels": deleted_kernels,
        "elapsed_sec": round(time.time() - t0, 2),
    }


_CLEAR_CONTENT_REMOTE_SCRIPT = """
import json
import os
import shutil

root = "/content"
skipped = []
errors = []
removed_count = 0

if not os.path.isdir(root):
    print("__CLEAR_JSON__:" + json.dumps({
        "removed_count": 0,
        "freed_mb": 0.0,
        "skipped": [],
        "errors": ["/content 目录不存在"],
    }, ensure_ascii=False))
else:
    before_used = shutil.disk_usage(root).used
    for name in sorted(os.listdir(root)):
        full = os.path.join(root, name)
        # 严格保护 Google Drive 挂载目录及任意系统挂载点，绝不误删云盘数据
        if name == "drive" or os.path.ismount(full):
            skipped.append(name)
            continue
        if os.path.islink(full):
            try:
                target = os.path.realpath(full)
                if target == "/content/drive" or target.startswith("/content/drive/") or os.path.ismount(target):
                    skipped.append(name)
                    continue
            except Exception:
                pass
        try:
            if os.path.islink(full) or os.path.isfile(full):
                os.unlink(full)
            elif os.path.isdir(full):
                shutil.rmtree(full)
            else:
                os.unlink(full)
            removed_count += 1
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    after_used = shutil.disk_usage(root).used
    freed_mb = round(max(0, before_used - after_used) / (1024 * 1024), 1)
    print("__CLEAR_JSON__:" + json.dumps({
        "removed_count": removed_count,
        "freed_mb": freed_mb,
        "skipped": skipped,
        "errors": errors,
    }, ensure_ascii=False))
""".strip()


def _is_drive_mounted_fast(session_name: str) -> bool:
    """毫秒级通过持久 WS 检查远端 /content/drive 是否处于挂载状态，避免 CLI 子进程超时误判。"""
    check_code = (
        "import os\n"
        "p = '/content/drive'\n"
        "m = os.path.ismount(p)\n"
        "if not m:\n"
        "    try:\n"
        "        with open('/proc/mounts', 'r', encoding='utf-8') as f:\n"
        "            m = any(' /content/drive ' in line for line in f)\n"
        "    except Exception:\n"
        "        pass\n"
        "print('__DRIVE_MOUNTED__:' + ('1' if m else '0'))\n"
    )
    res = exec_safe(session_name, check_code, language="python", timeout=15, retries=1, channel="metrics")
    if res.get("ok"):
        for line in reversed((res.get("stdout") or "").splitlines()):
            s = line.strip()
            if s == "__DRIVE_MOUNTED__:1":
                return True
            if s == "__DRIVE_MOUNTED__:0":
                return False
    st = colab_bridge.drive_status(session_name)
    return bool(isinstance(st, dict) and st.get("mounted") is True)


def clear_content_dir(session_name: str) -> dict[str, Any]:
    """
    安全清空远端 /content 下的本地文件与目录：
    1. 先通过快速远端检查（+ 缓存/CLI 兜底）确认 Google Drive 是否挂载，如已挂载则强制先卸载（卸载失败立即中止）；
    2. 卸载完成后再遍历删除 /content 本地文件，并继续双保险跳过 /content/drive 及任何挂载点。
    """
    clean = str(session_name or "").strip()
    if not clean:
        raise ValueError("session_name 不能为空")

    unmounted_drive = False
    try:
        mounted = _is_drive_mounted_fast(clean)
    except Exception as exc:
        raise RuntimeError(f"无法确认 Google Drive 挂载状态，为保护云盘数据已中止清空: {exc}") from exc

    if mounted:
        try:
            colab_bridge.unmount_drive(clean)
            unmounted_drive = True
        except Exception as exc:
            raise RuntimeError(f"清空前自动卸载 Google Drive 失败，为保护云盘数据已中止清空: {exc}") from exc

    res = exec_safe(clean, _CLEAR_CONTENT_REMOTE_SCRIPT, language="python", timeout=60, retries=2, channel="metrics")
    if not res.get("ok"):
        raise RuntimeError(_format_remote_error(res.get("stderr") or "清空 /content 失败"))

    stdout = res.get("stdout") or ""
    for line in reversed(stdout.splitlines()):
        s = line.strip()
        if s.startswith("__CLEAR_JSON__:"):
            data = json.loads(s[len("__CLEAR_JSON__:") :].strip())
            data["session_name"] = clean
            data["unmounted_drive"] = unmounted_drive
            data["drive_mounted"] = False
            data["elapsed_sec"] = res.get("elapsed_sec")
            ep = colab_bridge._resolve_session_endpoint(clean)
            if ep:
                with colab_bridge._DRIVE_LOCK:
                    colab_bridge._DRIVE_MOUNT_CACHE[ep] = False
            return data

    raise RuntimeError(_format_remote_error(f"未能解析清空 /content 结果: {stdout[:200]}"))

