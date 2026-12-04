# -*- coding: utf-8 -*-
"""高性能持久 WebSocket 远程执行引擎、内核池复用与后台任务追踪。"""

from __future__ import annotations

import json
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

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")
_BASH_RC_RE = re.compile(r"(?:^|\n)__COLAB_RC__:(-?\d+)\s*$")
_TOKEN_REFRESH_MARGIN_SEC = 300.0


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
    except Exception:
        pass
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
                path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            except Exception:
                continue


def _effective_proxy_url() -> str | None:
    try:
        cfg = load_config()
        p = str(cfg.get("proxy_url") or "").strip()
        if p:
            return p
    except Exception:
        pass
    for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        v = str(os.environ.get(k) or "").strip()
        if v:
            return v
    return None


@dataclass
class _KernelChannelEntry:
    session_name: str
    lock: threading.Lock = field(default_factory=threading.Lock)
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
        self._entries: dict[str, _KernelChannelEntry] = {}
        self._http_clients: dict[str, Any] = {}

    def _entry(self, session_name: str) -> _KernelChannelEntry:
        with self._guard:
            ent = self._entries.get(session_name)
            if ent is None:
                ent = _KernelChannelEntry(session_name=session_name)
                self._entries[session_name] = ent
            return ent

    def invalidate(self, session_name: str) -> None:
        with self._guard:
            ent = self._entries.get(session_name)
        if ent is not None:
            with ent.lock:
                ent.close_ws()
                ent.kernel_id = None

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
                    timeout=10.0,
                    trust_env=not bool(proxy_url),
                )
                self._http_clients[key] = hc
            return hc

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
        kernels = r_k.json() if isinstance(r_k.json(), list) else []

        attached_ids: set[str] = set()
        try:
            r_s = hc.get(f"{base_url}/api/sessions", headers=headers)
            if r_s.status_code < 400 and isinstance(r_s.json(), list):
                for item in r_s.json():
                    kid = (item.get("kernel") or {}).get("id")
                    if kid:
                        attached_ids.add(str(kid))
        except Exception:
            pass

        by_id = {str(k.get("id")): k for k in kernels if k.get("id")}
        preferred = None if clear_kernel else (ent.kernel_id or rec.get("kernel_id"))
        chosen_kid: str | None = None
        if preferred and str(preferred) in by_id:
            if by_id[str(preferred)].get("execution_state") != "starting":
                chosen_kid = str(preferred)

        if not chosen_kid and kernels:
            unattached_idle = [
                k for k in kernels
                if str(k.get("id")) not in attached_ids
                and k.get("execution_state") == "idle"
                and str(k.get("id")) != (preferred if clear_kernel else "")
            ]
            any_idle = [
                k for k in kernels
                if k.get("execution_state") == "idle"
                and str(k.get("id")) != (preferred if clear_kernel else "")
            ]
            pool = unattached_idle or any_idle
            if pool:
                pool.sort(key=lambda x: str(x.get("last_activity") or ""), reverse=True)
                chosen_kid = str(pool[0]["id"])

        if not chosen_kid:
            r_new = hc.post(f"{base_url}/api/kernels", headers=headers, json={"name": "python3"})
            r_new.raise_for_status()
            chosen_kid = str(r_new.json()["id"])

        orphans = [
            str(k["id"])
            for k in kernels
            if k.get("id") and str(k["id"]) not in attached_ids and str(k["id"]) != chosen_kid
        ]
        if len(orphans) > 2:
            self._cleanup_orphan_kernels_bg(base_url, headers, orphans, proxy_url)

        ent.kernel_id = chosen_kid
        if rec.get("kernel_id") != chosen_kid:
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
            open_timeout=10,
            ping_interval=20,
            ping_timeout=20,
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

    def execute(
        self,
        session_name: str,
        py_code: str,
        timeout: int = 35,
        retries: int = 2,
    ) -> tuple[str, str, int, int]:
        """在持久 WebSocket 内核连接上执行 Python 代码，返回 (stdout, stderr, rc, attempts)。"""
        ent = self._entry(session_name)
        with ent.lock:
            last_err = ""
            force_refresh = False
            clear_kernel = False
            max_attempts = max(1, int(retries))

            for attempt in range(1, max_attempts + 1):
                try:
                    self._connect_ws(ent, force_refresh=force_refresh, clear_kernel=clear_kernel)
                    force_refresh = False
                    clear_kernel = False

                    code_to_run = py_code
                    if not ent.cwd_inited:
                        code_to_run = (
                            "import os as _cs_os\n"
                            "_cs_os.makedirs('/content', exist_ok=True)\n"
                            "_cs_os.chdir('/content')\n"
                            f"{py_code}"
                        )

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

                    while not (got_idle and got_reply):
                        left = deadline - time.monotonic()
                        if left <= 0:
                            raise TimeoutError(f"远端执行超过 {timeout}s 超时")
                        raw = ent.ws.recv(timeout=min(left, 5.0 if got_reply or got_idle else left))
                        msg = json.loads(raw)
                        if msg.get("parent_header", {}).get("msg_id") != msg_id:
                            continue
                        mtype = msg.get("msg_type") or msg.get("header", {}).get("msg_type")
                        content = msg.get("content") or {}
                        if mtype == "stream":
                            name = content.get("name")
                            txt = content.get("text") or ""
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
                    if any(k in low for k in ("401", "403", "forbidden", "unauthorized")):
                        force_refresh = True
                    if any(k in low for k in ("404", "not found", "500", "dead", "closed", "timeout")):
                        clear_kernel = True
                    if attempt < max_attempts:
                        time.sleep(0.35)

            raise RuntimeError(last_err or "远端执行失败")


kernel_pool = _PersistentKernelPool()


def invalidate_session(session_name: str) -> None:
    """丢弃指定会话的持久内核缓存（销毁或重置运行时时调用）。"""
    kernel_pool.invalidate(session_name)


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


def exec_safe(
    session_name: str,
    code: str,
    language: str = "python",
    timeout: int = 35,
    retries: int = 3,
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
        out, err, rc, attempts = kernel_pool.execute(
            session_name=session_name,
            py_code=py_payload,
            timeout=timeout,
            retries=min(max(1, retries), 3),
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
    except ImportError:
        # 缺少 websockets/httpx 时回退 CLI 子进程模式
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


def launch_background_task(
    session_name: str,
    bash_command: str,
    log_path: str = "/tmp/colab_station_task.log",
) -> dict[str, Any]:
    """通过 nohup 在远端脱机启动长耗时脚本，1~3 秒内立即返回，避免阻塞连接。"""
    py_code = f"""
import subprocess, time
cmd = {bash_command!r}
log_path = {log_path!r}
wrapped = f"nohup bash -lc {{cmd!r}} > {{log_path!r}} 2>&1 </dev/null & echo PID=$!"
p = subprocess.run(wrapped, shell=True, text=True, capture_output=True)
print(p.stdout.strip())
if p.stderr.strip():
    print(p.stderr.strip())
"""
    res = exec_safe(session_name, py_code, language="python", timeout=30, retries=3)
    pid = None
    m = re.search(r"PID=(\d+)", res.get("stdout", ""))
    if m:
        pid = int(m.group(1))
    res["pid"] = pid
    res["log_path"] = log_path
    return res


def tail_remote_log(
    session_name: str,
    log_path: str = "/tmp/colab_station_task.log",
    lines: int = 80,
) -> dict[str, Any]:
    """安全拉取远端日志末尾，并自动探测是否已生成 Cloudflare 隧道链接。"""
    py_code = f"""
import collections, os
p = {log_path!r}
n = {int(lines)}
if not os.path.exists(p):
    print("(日志文件尚未生成:", p, ")")
else:
    size = os.path.getsize(p)
    if size == 0:
        print("(日志文件已创建但暂无输出内容:", p, ")")
    else:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            tail_lines = list(collections.deque(f, maxlen=n))
        content = "".join(tail_lines)
        if not content.strip():
            print("(日志文件暂无可见文本内容，当前大小:", size, "字节)")
        else:
            print(content, end="" if content.endswith("\\n") else "\\n")
"""
    res = exec_safe(session_name, py_code, language="python", timeout=20, retries=2)
    res["log_path"] = log_path
    return res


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

    res = exec_safe(clean, _METRICS_REMOTE_SCRIPT, language="python", timeout=15, retries=2)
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
