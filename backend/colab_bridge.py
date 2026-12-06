# -*- coding: utf-8 -*-
"""Google Colab CLI 统一会话桥接层：账号、用量、会话同步、网页直连、SSH 终端、云盘挂载与幽灵清理。"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .settings import (
    build_subprocess_env,
    load_config,
    resolve_colab_exe,
    resolve_colab_uv_python,
    resolve_ssh_proxy_bridge,
    validate_account_name,
    validate_session_name,
)

_log = logging.getLogger(__name__)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
COLAB_CONFIG_ROOT = Path.home() / ".config" / "colab-cli"

_DRIVE_LOCK = threading.Lock()
_DRIVE_MOUNT_CACHE: dict[str, bool] = {}
_SYNC_LOCK = threading.Lock()

_WEB_OPTS_LOCK = threading.Lock()
_WEB_OPTS_CACHE: tuple[float, dict[str, Any]] | None = None
_DEFAULT_RUNTIME_VERSIONS = ["2026.10", "2026.07", "2026.04", "2026.01"]
def _atomic_write_text(path: Path, content: str) -> None:
    """使用同目录临时文件 + os.replace 原子写入，避免并发读或崩溃截断 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(content)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _ps_single_quote(val: str) -> str:
    """将文本安全包装为 PowerShell 单引号字面量，防止 $() 子表达式展开。"""
    return "'" + str(val).replace("'", "''") + "'"


_CANCEL_TLS = threading.local()


def bind_cancel_event(event: threading.Event | None) -> None:
    """在当前工作线程绑定或解除取消信号，使长耗时子进程可被立即中断。"""
    _CANCEL_TLS.event = event


def _get_cancel_event() -> threading.Event | None:
    return getattr(_CANCEL_TLS, "event", None)


def _kill_proc_tree(proc: subprocess.Popen) -> None:
    # Windows 下先按 PID 树杀（防止父进程先死导致孙进程脱离进程树）
    if os.name == "nt" and getattr(proc, "pid", None):
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass


def _run_cancellable_subprocess(
    cmd: list[str],
    env: dict[str, str],
    timeout: int,
) -> tuple[int, str, str]:
    cancel_ev = _get_cancel_event()
    if cancel_ev is None:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()

    if cancel_ev.is_set():
        raise InterruptedError("用户已取消申请")

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )
    result_box: dict[str, Any] = {}
    done_ev = threading.Event()

    def _reader() -> None:
        try:
            out, err = proc.communicate()
            result_box["rc"] = proc.returncode
            result_box["out"] = (out or "").strip()
            result_box["err"] = (err or "").strip()
        except Exception as exc:
            result_box["exc"] = exc
        finally:
            done_ev.set()

    threading.Thread(target=_reader, daemon=True).start()
    deadline = time.monotonic() + max(1, timeout)
    while not done_ev.wait(0.15):
        if cancel_ev.is_set():
            _kill_proc_tree(proc)
            done_ev.wait(1.5)
            raise InterruptedError("用户已取消申请")
        if time.monotonic() >= deadline:
            _kill_proc_tree(proc)
            done_ev.wait(1.5)
            raise subprocess.TimeoutExpired(cmd, timeout)

    if "exc" in result_box:
        raise result_box["exc"]
    return int(result_box.get("rc", -1)), result_box.get("out", ""), result_box.get("err", "")

_ACCOUNT_LINE_RE = re.compile(
    r"^(?P<active>\*)?\s*(?P<name>[^\s|]+)\s*\|\s*email:\s*(?P<email>[^|]+?)\s*"
    r"\|\s*colab:\s*(?P<colab>[^|]+?)\s*\|\s*drive:\s*(?P<drive>[^|]+?)\s*"
    r"\|\s*sessions:\s*(?P<sessions>.+)$"
)
_SESSION_LINE_RE = re.compile(
    r"^\[(?P<name>[^\]]+)\]\s+(?P<endpoint>\S+)\s*\|\s*Hardware:\s*(?P<hardware>[^|]+?)\s*"
    r"\|\s*Shape:\s*(?P<shape>[^|]+?)\s*\|\s*Variant:\s*(?P<variant>[^|]+?)"
    r"(?:\s*\|\s*Status:\s*(?P<status>.+))?$"
)


def _require_colab_exe() -> str:
    exe = resolve_colab_exe()
    if not exe:
        raise RuntimeError("未检测到 google-colab-cli (colab.exe)，请先在「环境向导」中一键安装。")
    return exe


def _run_colab(args: list[str], timeout: int = 30) -> tuple[int, str, str]:
    exe = _require_colab_exe()
    env = build_subprocess_env()
    return _run_cancellable_subprocess([exe, *args], env=env, timeout=timeout)


def _active_account_name() -> str:
    """优先极速读取 accounts.json 中的活跃账号名，避免每次同步都拉起 `colab account list` 子进程。"""
    accounts_file = COLAB_CONFIG_ROOT / "accounts.json"
    if accounts_file.is_file():
        try:
            data = json.loads(accounts_file.read_text(encoding="utf-8"))
            active = str((data or {}).get("active") or "").strip()
            if active:
                return active
        except Exception:
            pass
    try:
        accounts = list_accounts()
        for acc in accounts:
            if acc.get("active"):
                return str(acc["name"])
    except Exception:
        pass
    return "default"


def _parse_iso_ts(val: Any) -> float:
    if not val:
        return 0.0
    try:
        from datetime import datetime

        return datetime.fromisoformat(str(val).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _merge_session_records(
    r_val: dict[str, Any],
    a_val: dict[str, Any],
    root_mtime: float = 0.0,
    acct_mtime: float = 0.0,
) -> dict[str, Any]:
    """合并双端 sessions.json 同名条目：保留较新 Token 且绝不抹除已有的 kernel_id / session_id。"""
    r_ep = str(r_val.get("endpoint") or "")
    a_ep = str(a_val.get("endpoint") or "")
    r_exp = _parse_iso_ts(r_val.get("token_expires_at"))
    a_exp = _parse_iso_ts(a_val.get("token_expires_at"))

    if r_ep and a_ep and r_ep != a_ep:
        if r_exp != a_exp:
            return dict(r_val if r_exp > a_exp else a_val)
        return dict(r_val if root_mtime > acct_mtime else a_val)

    if r_exp != a_exp:
        base, other = (r_val, a_val) if r_exp > a_exp else (a_val, r_val)
    elif root_mtime != acct_mtime:
        base, other = (r_val, a_val) if root_mtime > acct_mtime else (a_val, r_val)
    else:
        # 同优先级下优先保留活跃账号侧，再用另一侧非空状态字段补齐
        base, other = (a_val, r_val)

    merged = dict(base)
    for field in ("kernel_id", "session_id", "last_execution", "running"):
        if not merged.get(field) and other.get(field):
            merged[field] = other[field]
    return merged


def _account_sessions_file(account: str) -> Path:
    """安全构造账号级 sessions.json 路径，防止账号名路径遍历跳出配置根目录。"""
    clean_acc = validate_account_name(account)
    root_resolved = COLAB_CONFIG_ROOT.resolve()
    target = (COLAB_CONFIG_ROOT / "accounts" / clean_acc / "sessions.json").resolve()
    if not target.is_relative_to(root_resolved):
        raise ValueError(f"非法的账号路径: {account!r}")
    return target


def sync_session_files(session_name: str | None = None, account: str | None = None) -> None:
    """双向同步 ~/.config/colab-cli/sessions.json 与 accounts/<account>/sessions.json，消除会话割裂（线程安全）。"""
    acc = account or _active_account_name()
    root_file = COLAB_CONFIG_ROOT / "sessions.json"
    acct_file = _account_sessions_file(acc)

    with _SYNC_LOCK:
        acct_file.parent.mkdir(parents=True, exist_ok=True)
        root_data: dict[str, Any] = {}
        acct_data: dict[str, Any] = {}
        root_mtime = root_file.stat().st_mtime if root_file.exists() else 0.0
        acct_mtime = acct_file.stat().st_mtime if acct_file.exists() else 0.0
        if root_file.exists():
            try:
                root_data = json.loads(root_file.read_text(encoding="utf-8"))
            except Exception:
                root_data = {}
        if acct_file.exists():
            try:
                acct_data = json.loads(acct_file.read_text(encoding="utf-8"))
            except Exception:
                acct_data = {}

        if not isinstance(root_data, dict):
            root_data = {}
        if not isinstance(acct_data, dict):
            acct_data = {}

        changed_root = False
        changed_acct = False
        keys = [session_name] if session_name else list(set(root_data.keys()) | set(acct_data.keys()))
        for k in keys:
            if not k:
                continue
            r_val = root_data.get(k)
            a_val = acct_data.get(k)
            if r_val and not a_val:
                acct_data[k] = r_val
                changed_acct = True
            elif a_val and not r_val:
                root_data[k] = a_val
                changed_root = True
            elif isinstance(r_val, dict) and isinstance(a_val, dict):
                if r_val != a_val:
                    merged = _merge_session_records(r_val, a_val, root_mtime, acct_mtime)
                    if merged != r_val:
                        root_data[k] = merged
                        changed_root = True
                    if merged != a_val:
                        acct_data[k] = merged
                        changed_acct = True

        if changed_root:
            _atomic_write_text(root_file, json.dumps(root_data, indent=2))
        if changed_acct:
            _atomic_write_text(acct_file, json.dumps(acct_data, indent=2))


def _is_empty_default_placeholder(item: dict[str, Any]) -> bool:
    """判断是否为 colab-ext 自动生成的未绑定邮箱的 default 默认占位配置。"""
    name = str(item.get("name") or "").strip().lower()
    email = str(item.get("email") or "").strip()
    return name == "default" and (not email or email == "-")


def list_accounts() -> list[dict[str, Any]]:
    """解析 `colab account list` 输出，并过滤未授权的空白 default 占位项。"""
    rc, out, err = _run_colab(["account", "list"], timeout=15)
    if rc != 0:
        raise RuntimeError(err or out or "获取账号列表失败")
    items: list[dict[str, Any]] = []
    for raw in out.splitlines():
        line = raw.strip()
        if not line:
            continue
        m = _ACCOUNT_LINE_RE.match(line)
        if m:
            item = {
                "active": bool(m.group("active")),
                "name": m.group("name").strip(),
                "email": m.group("email").strip(),
                "colab_auth": m.group("colab").strip(),
                "drive_auth": m.group("drive").strip(),
                "sessions_summary": m.group("sessions").strip(),
            }
            if not _is_empty_default_placeholder(item):
                items.append(item)
    return items


def switch_account(account_name: str) -> dict[str, Any]:
    """切换当前激活的 Google Colab 账号。"""
    clean = validate_account_name(account_name)
    rc, out, err = _run_colab(["account", "use", clean], timeout=15)
    if rc != 0:
        raise RuntimeError(err or out or f"切换账号 {clean} 失败")
    return {"switched": True, "account": clean, "output": out}


def remove_account(account_name: str, force: bool = True) -> dict[str, Any]:
    """删除指定的 Google Colab 账号配置。"""
    clean = validate_account_name(account_name)
    args = ["account", "remove", clean]
    if force:
        args.append("--force")
    rc, out, err = _run_colab(args, timeout=20)
    if rc != 0:
        raise RuntimeError(err or out or f"删除账号 {clean} 失败")
    return {"removed": True, "account": clean, "output": out}


def get_usage() -> dict[str, Any]:
    """优先调用 Colab `/tun/m/ccu-info` 获取余额、消耗速率与账号实际可用硬件列表，失败时回落到 `colab usage`。"""
    code = """
import json
from colab_cli.common import state
data = state.client._issue_request(f"{state.client.colab_domain}/tun/m/ccu-info", schema=dict)
print(json.dumps(data or {}))
"""
    try:
        data = _run_uv_colab_python(code, timeout=20)
        balance = float(data["currentBalance"]) if data.get("currentBalance") is not None else None
        rate = float(data["consumptionRateHourly"]) if data.get("consumptionRateHourly") is not None else None
        assignments = int(data["assignmentsCount"]) if data.get("assignmentsCount") is not None else None
        eligible_gpus = [str(x).strip().upper() for x in (data.get("eligibleGpus") or []) if str(x).strip()]
        ineligible_gpus = [str(x).strip().upper() for x in (data.get("ineligibleGpus") or []) if str(x).strip()]
        eligible_tpus = [str(x).strip().upper() for x in (data.get("eligibleTpus") or []) if str(x).strip()]
        raw_lines = [
            f"Current balance: {balance:.2f} compute units" if balance is not None else "Current balance: --",
            f"Usage rate: {rate:.2f}/hr" if rate is not None else "Usage rate: --",
            f"Active assignments: {assignments}" if assignments is not None else "Active assignments: --",
        ]
        return {
            "balance_cu": balance,
            "usage_rate_hr": rate,
            "active_assignments": assignments,
            "eligible_gpus": eligible_gpus,
            "ineligible_gpus": ineligible_gpus,
            "eligible_tpus": eligible_tpus,
            "raw": "\n".join(raw_lines),
        }
    except Exception as exc:
        _log.warning("调用 /tun/m/ccu-info 失败，回落到 `colab usage`: %s", exc)

    rc, out, err = _run_colab(["usage"], timeout=20)
    if rc != 0:
        raise RuntimeError(err or out or "获取 CCU 用量失败")

    balance = None
    rate = None
    assignments = None
    for line in out.splitlines():
        m_bal = re.search(r"Current balance:\s*([0-9.]+)", line, re.I)
        if m_bal:
            balance = float(m_bal.group(1))
        m_rate = re.search(r"Usage rate:\s*([0-9.]+)/hr", line, re.I)
        if m_rate:
            rate = float(m_rate.group(1))
        m_ass = re.search(r"Active assignments:\s*(\d+)", line, re.I)
        if m_ass:
            assignments = int(m_ass.group(1))
    return {
        "balance_cu": balance,
        "usage_rate_hr": rate,
        "active_assignments": assignments,
        "eligible_gpus": None,
        "ineligible_gpus": [],
        "eligible_tpus": None,
        "raw": out,
    }


def list_runtimes() -> list[dict[str, Any]]:
    """获取当前账号下服务端所有活跃运行时（含已命名会话与未命名 `[?]` 幽灵/网页实例）。"""
    rc, out, err = _run_colab(["sessions"], timeout=25)
    if rc != 0:
        raise RuntimeError(err or out or "查询运行时列表失败")

    runtimes: list[dict[str, Any]] = []
    for raw in out.splitlines():
        line = raw.strip()
        if not line or line.startswith("[colab]") or "No active sessions" in line:
            continue
        m = _SESSION_LINE_RE.match(line)
        if m:
            name = m.group("name").strip()
            endpoint = m.group("endpoint").strip()
            adopted = name != "?"
            with _DRIVE_LOCK:
                drive_mounted = _DRIVE_MOUNT_CACHE.get(endpoint)
            runtimes.append(
                {
                    "session_name": name if adopted else None,
                    "display_name": name if adopted else f"未命名 ({endpoint[-8:]})",
                    "adopted": adopted,
                    "endpoint": endpoint,
                    "hardware": m.group("hardware").strip(),
                    "shape": m.group("shape").strip(),
                    "variant": m.group("variant").strip(),
                    "status": (m.group("status") or "ONLINE").strip(),
                    "drive_mounted": drive_mounted,
                }
            )
    return runtimes


def fetch_web_runtime_options(force: bool = False) -> dict[str, Any]:
    """从 Colab 网页端同步运行时版本列表与硬件高内存规则（带 10 分钟内存缓存，离线自动回落）。"""
    global _WEB_OPTS_CACHE
    now = time.time()
    with _WEB_OPTS_LOCK:
        if _WEB_OPTS_CACHE is not None and not force and (now - _WEB_OPTS_CACHE[0]) < 600:
            return dict(_WEB_OPTS_CACHE[1])

    versions: list[str] = list(_DEFAULT_RUNTIME_VERSIONS)
    fetched_ok = False
    try:
        env = build_subprocess_env()
        proxy_url = env.get("HTTPS_PROXY") or env.get("HTTP_PROXY")
        req = urllib.request.Request(
            "https://colab.research.google.com/notebooks/empty.ipynb",
            headers={"User-Agent": "Mozilla/5.0"},
        )
        if proxy_url:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
            )
            resp = opener.open(req, timeout=8)
        else:
            resp = urllib.request.urlopen(req, timeout=8)
        with resp:
            html_text = resp.read().decode("utf-8", errors="ignore")
        decoded = (
            html_text.replace("\\x22", '"')
            .replace("\\x5b", "[")
            .replace("\\x5d", "]")
        )
        m = re.search(r'"runtime_version_names"\s*:\s*(\[[^\]]*\])', decoded)
        if m:
            parsed = json.loads(m.group(1))
            if isinstance(parsed, list):
                clean_vers = [str(v).strip() for v in parsed if str(v).strip()]
                if clean_vers:
                    versions = clean_vers
                    fetched_ok = True
    except Exception:
        pass

    result = {
        "runtime_types": [
            {"value": "python3", "label": "Python 3"},
            {"value": "ir", "label": "R"},
            {"value": "julia", "label": "Julia"},
        ],
        "runtime_versions": [
            {"value": "", "label": "最新（推荐）"},
            *[{"value": v, "label": v} for v in versions],
        ],
        "high_mem_fixed_accelerators": ["L4", "G4", "H100", "V28", "V5E1", "V6E1"],
        "high_mem_selectable_accelerators": ["CPU", "T4", "A100"],
    }
    # 联网成功缓存 10 分钟；失败回落仅短缓存 60 秒，避免网络恢复后长时间滞留旧版本列表
    cache_ts = now if fetched_ok else (now - 540)
    with _WEB_OPTS_LOCK:
        _WEB_OPTS_CACHE = (cache_ts, result)
    return dict(result)


def create_runtime(
    session_name: str,
    gpu: str | None = "L4",
    high_mem: bool = False,
    tpu: str | None = None,
    runtime_version: str = "",
) -> dict[str, Any]:
    """创建新的 Colab 运行时（支持指定 runtime_version_label），并自动双向同步 sessions.json。"""
    clean_name = re.sub(r"[^a-zA-Z0-9_.-]", "-", session_name.strip())
    if not clean_name:
        raise ValueError("会话名称不能为空")

    clean_ver = str(runtime_version or "").strip()
    if clean_ver:
        code = f"""
import json, uuid
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from colab_cli.common import state
from colab_cli.client import resolve_runtime_options, PostAssignmentResponse, Shape
from colab_cli.state import SessionState

variant, accelerator, shape = resolve_runtime_options({gpu!r}, {tpu!r}, high_mem={bool(high_mem)!r})
orig_build = state.client._build_assign_url
def _patched_build(notebook_hash, v=None, acc=None, sh=None):
    base = orig_build(notebook_hash, v, acc, sh)
    parts = urlsplit(base)
    qs = parse_qsl(parts.query, keep_blank_values=True)
    qs.append(("runtime_version_label", {clean_ver!r}))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(qs), parts.fragment))

state.client._build_assign_url = _patched_build
res = state.client.assign(uuid.uuid4(), variant=variant, accelerator=accelerator, shape=shape)
if isinstance(res, PostAssignmentResponse):
    token = res.runtime_proxy_info.token
    url = res.runtime_proxy_info.url
    endpoint = res.endpoint
    expires_at = res.runtime_proxy_info.expires_at()
else:
    token = res.runtime_proxy_info.token if hasattr(res, "runtime_proxy_info") else getattr(res, "runtime_proxy_token", "")
    url = res.runtime_proxy_info.url if hasattr(res, "runtime_proxy_info") else ""
    endpoint = res.endpoint
    expires_at = res.runtime_proxy_info.expires_at() if hasattr(res, "runtime_proxy_info") else None

s = SessionState(
    name={clean_name!r},
    token=token,
    url=url,
    endpoint=endpoint,
    token_expires_at=expires_at,
    variant=variant.value,
    accelerator=accelerator.value,
    machine_shape=(Shape.HIGH_RAM.name if shape == Shape.HIGH_RAM else Shape.STANDARD.name),
)
state.store.add(s)
print(json.dumps({{"created": True, "endpoint": endpoint, "runtime_version": {clean_ver!r}}}))
"""
        res = _run_uv_colab_python(code, timeout=180)
        sync_session_files(clean_name)
        return {
            "created": True,
            "session_name": clean_name,
            "output": f"created with runtime_version={clean_ver} ({res.get('endpoint', '')})",
        }

    args = ["new", "-s", clean_name]
    if tpu and tpu.upper() != "NONE":
        args.extend(["--tpu", tpu.upper()])
    elif gpu and gpu.upper() != "CPU":
        args.extend(["--gpu", gpu.upper()])
    if high_mem:
        args.append("--high-mem")

    rc, out, err = _run_colab(args, timeout=180)
    if rc != 0:
        raise RuntimeError(err or out or f"创建运行时 {clean_name} 失败")
    sync_session_files(clean_name)
    return {"created": True, "session_name": clean_name, "output": out}


def switch_runtime_kernel(
    session_name: str,
    runtime_type: str = "python3",
    runtime_version: str = "",
) -> dict[str, Any]:
    """为已创建的运行时切换到指定 Jupyter 内核类型（python3 / ir / julia）。"""
    clean_type = str(runtime_type or "python3").strip()
    if clean_type not in ("python3", "ir", "julia") or clean_type == "python3":
        return {"switched": False, "runtime_type": "python3"}
    clean_ver = str(runtime_version or "").strip()
    code = f"""
import json, requests
from urllib.parse import urlencode
from colab_cli.common import state

s = state.get_session({session_name!r})
api_url = s.url.rstrip("/") + "/api/kernels"
if {clean_ver!r}:
    api_url += "?" + urlencode({{"backend_version": {clean_ver!r}}})
resp = requests.post(
    api_url,
    json={{"name": {clean_type!r}}},
    headers={{
        "X-Colab-Runtime-Proxy-Token": s.token,
        "X-Colab-Client-Agent": "colab-cli",
    }},
    timeout=30,
)
resp.raise_for_status()
data = resp.json()
kid = data.get("id")
if kid:
    s.kernel_id = kid
    state.store.add(s)
print(json.dumps({{"switched": True, "runtime_type": {clean_type!r}, "kernel_id": kid}}))
"""
    res = _run_uv_colab_python(code, timeout=40)
    sync_session_files(session_name)
    return res


def stop_runtime(session_name: str) -> dict[str, Any]:
    """停止指定命名运行时并同时清理根与当前账号双端 sessions.json，避免同步复活死会话。"""
    clean_sess = validate_session_name(session_name)
    rc, out, err = _run_colab(["stop", "-s", clean_sess], timeout=45)
    if rc != 0:
        raise RuntimeError(err or out or f"停止会话 {clean_sess} 失败")

    acc = _active_account_name()
    targets = [
        COLAB_CONFIG_ROOT / "sessions.json",
        _account_sessions_file(acc),
    ]
    with _SYNC_LOCK:
        for target_file in targets:
            if target_file.exists():
                try:
                    d = json.loads(target_file.read_text(encoding="utf-8"))
                    if isinstance(d, dict) and clean_sess in d:
                        del d[clean_sess]
                        _atomic_write_text(target_file, json.dumps(d, indent=2))
                except Exception as exc:
                    _log.warning("清理本地会话文件 %s 失败: %s", target_file, exc)
    return {"stopped": True, "session_name": clean_sess, "output": out}


def _run_uv_colab_python(code: str, timeout: int = 35) -> dict[str, Any]:
    """在 google-colab-cli 隔离 Python 环境中执行底层 colab_cli 操作并解析 JSON 输出。"""
    py = resolve_colab_uv_python()
    if not py:
        raise RuntimeError("未找到 google-colab-cli 的 uv Python 隔离环境，无法执行底层认领/清场。")
    env = build_subprocess_env()
    rc, out, err = _run_cancellable_subprocess([py, "-c", code], env=env, timeout=timeout)
    if rc != 0:
        raise RuntimeError(err or out or f"colab_cli 脚本执行失败 (rc={rc})")
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            return json.loads(line)
    raise RuntimeError(f"未能解析 colab_cli 返回值: {out or err}")


def adopt_runtime(
    session_name: str = "l4",
    endpoint: str | None = None,
    gpu: str | None = None,
) -> dict[str, Any]:
    """认领服务端活跃运行时（如网页端或 colab-playground 启动的实例），写入并同步双端 sessions.json。"""
    session_name = validate_session_name(session_name)
    acc = _active_account_name()
    code = f"""
import json
from colab_cli.common import _apply_proxy_info, state
from colab_cli.state import SessionState

def _enum_str(val, default="", prefer_name=False):
    if val is None:
        return default
    if prefer_name and hasattr(val, "name"):
        return str(val.name)
    if hasattr(val, "value"):
        if isinstance(val.value, int) and hasattr(val, "name"):
            return str(val.name)
        return str(val.value)
    return str(val)

assignments = state.client.list_assignments()
if not assignments:
    raise RuntimeError("服务端当前没有活跃的 Colab 运行时可认领")

target_ep = {endpoint!r}
target_gpu = {gpu!r}
chosen = None
if target_ep:
    for a in assignments:
        if a.endpoint == target_ep:
            chosen = a
            break
    if chosen is None:
        raise RuntimeError(f"服务端未找到指定 endpoint ({{target_ep}}) 对应的活跃运行时")
if chosen is None and target_gpu:
    for a in assignments:
        if target_gpu.upper() in _enum_str(a.accelerator, "NONE").upper():
            chosen = a
            break
if chosen is None:
    for kw in ("G4", "H100", "A100", "L4", "T4"):
        for a in assignments:
            if kw in _enum_str(a.accelerator, "NONE").upper():
                chosen = a
                break
        if chosen is not None:
            break
if chosen is None:
    chosen = assignments[0]

acc_str = _enum_str(chosen.accelerator, "NONE")
var_str = _enum_str(chosen.variant, "DEFAULT")
shape_str = _enum_str(getattr(chosen, "machine_shape", None), "STANDARD", prefer_name=True)

existing = state.store.get({session_name!r})
keep_kid = existing.kernel_id if (existing and existing.endpoint == chosen.endpoint) else None
keep_sid = existing.session_id if (existing and existing.endpoint == chosen.endpoint) else None

s = SessionState(
    name={session_name!r},
    token=chosen.runtime_proxy_info.token,
    url=chosen.runtime_proxy_info.url,
    endpoint=chosen.endpoint,
    variant=var_str,
    accelerator=acc_str,
    machine_shape=shape_str,
    kernel_id=keep_kid,
    session_id=keep_sid,
)
_apply_proxy_info(s, chosen.runtime_proxy_info)
state.store.add(s)
print(json.dumps({{
    "adopted": True,
    "session_name": s.name,
    "endpoint": s.endpoint,
    "accelerator": s.accelerator,
    "shape": s.machine_shape,
}}))
"""
    res = _run_uv_colab_python(code, timeout=35)
    sync_session_files(session_name, account=acc)
    return res


def unassign_all_ghosts() -> dict[str, Any]:
    """扫描服务端所有活跃 assignment 并全部释放（用于彻底清除网页断开残留的计费幽灵实例）。"""
    code = """
import json
from colab_cli.common import state

assignments = state.client.list_assignments()
released = []
for a in assignments:
    state.client.unassign(a.endpoint)
    released.append({"endpoint": a.endpoint, "accelerator": str(a.accelerator)})
print(json.dumps({"released": released, "count": len(released)}))
"""
    res = _run_uv_colab_python(code, timeout=45)
    # 同步清理本地 sessions.json 里的失效记录
    _run_colab(["sessions"], timeout=20)
    usage = get_usage()
    res["usage"] = usage
    return res


def _resolve_session_endpoint(session_name: str) -> str | None:
    root_file = COLAB_CONFIG_ROOT / "sessions.json"
    if root_file.is_file():
        try:
            d = json.loads(root_file.read_text(encoding="utf-8"))
            if isinstance(d, dict) and isinstance(d.get(session_name), dict):
                return d[session_name].get("endpoint")
        except Exception:
            pass
    return None


def _resolve_active_account_email() -> str | None:
    acct_json = COLAB_CONFIG_ROOT / "accounts.json"
    if not acct_json.is_file():
        return None
    try:
        data = json.loads(acct_json.read_text(encoding="utf-8"))
        accounts = data.get("accounts") or {}
        active = data.get("active")
        if active and isinstance(accounts, dict) and isinstance(accounts.get(active), dict):
            return accounts[active].get("email") or None
        if isinstance(accounts, dict):
            for info in accounts.values():
                if isinstance(info, dict) and info.get("email"):
                    return info["email"]
    except Exception:
        pass
    return None


def _attach_authuser(url: str, authuser: str | None) -> str:
    """仅当用户显式配置了纯数字账号序号时附加 authuser=<N>，保持 #datalabBackendUrl 片段原样。"""
    clean = str(authuser or "").strip()
    if not clean.isdigit():
        return url
    parts = urlsplit(url)
    qs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() != "authuser"]
    qs.insert(0, ("authuser", clean))
    new_query = urlencode(qs)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, parts.fragment))


def get_browser_url(session_name: str) -> str:
    """调用 `colab url -s <session_name>` 生成浏览器附着直连 URL。"""
    sync_session_files(session_name)
    rc, out, err = _run_colab(["url", "-s", session_name], timeout=20)
    if rc != 0:
        raise RuntimeError(err or out or f"获取会话 {session_name} 网页直连 URL 失败")
    auth_idx = str(load_config().get("browser_authuser") or "").strip()
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("https://") or s.startswith("http://"):
            return _attach_authuser(s, auth_idx)
    raise RuntimeError(f"未从 `colab url` 输出中提取到有效链接: {out}")


def open_in_browser(session_name: str) -> dict[str, Any]:
    """获取会话附着 URL 并直接在系统默认浏览器中打开。"""
    url = get_browser_url(session_name)
    email = _resolve_active_account_email()
    webbrowser.open(url)
    return {"opened": True, "session_name": session_name, "url": url, "account_email": email}


def open_ssh_terminal(session_name: str) -> dict[str, Any]:
    """一键在 Windows Terminal (或 PowerShell 新窗口) 中启动交互式 SSH 终端；优先复用本地 SSH 网关避免 429 冲突。"""
    import base64

    sync_session_files(session_name)
    exe = _require_colab_exe()
    uv_py = resolve_colab_uv_python()
    bridge = resolve_ssh_proxy_bridge()
    ssh_exe = shutil.which("ssh")
    env = build_subprocess_env()
    safe_sess = validate_session_name(session_name)
    ps_sess = _ps_single_quote(safe_sess)
    if ssh_exe:
        from .tunnel_manager import tunnel_manager

        mux_port = tunnel_manager.ensure_mux(safe_sess)
        launch_line = (
            f"& {_ps_single_quote(ssh_exe)} -p {int(mux_port)} "
            "-o StrictHostKeyChecking=no -o UserKnownHostsFile=NUL -o LogLevel=ERROR "
            "-t root@127.0.0.1 'cd /content 2>/dev/null; exec ${SHELL:-/bin/bash} -l'"
        )
    elif uv_py and bridge is not None:
        launch_line = f"& {_ps_single_quote(uv_py)} {_ps_single_quote(str(bridge))} ssh -s {ps_sess}"
    else:
        launch_line = f"& {_ps_single_quote(exe)} ssh -s {ps_sess}"
    banner_text = _ps_single_quote(f"正在连接 Colab 运行时 [{safe_sess}] SSH 终端...")
    ps_script = (
        f"Write-Host {banner_text} -ForegroundColor Cyan\n"
        f"{launch_line}\n"
        'Write-Host ""\n'
        'Write-Host "SSH 会话已退出。" -ForegroundColor Yellow\n'
        'Read-Host "按回车关闭窗口"\n'
    )
    encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    wt_exe = shutil.which("wt")
    if wt_exe:
        subprocess.Popen(
            [wt_exe, "new-tab", "--title", f"Colab SSH - {safe_sess}", "powershell", "-NoProfile", "-EncodedCommand", encoded],
            env=env,
        )
        launcher = "Windows Terminal"
    else:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-EncodedCommand", encoded],
            env=env,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
        launcher = "PowerShell"
    return {"launched": True, "session_name": session_name, "launcher": launcher}


def _set_drive_mount_cache(endpoint: str | None, mounted: bool) -> None:
    if not endpoint:
        return
    with _DRIVE_LOCK:
        if len(_DRIVE_MOUNT_CACHE) >= 200 and endpoint not in _DRIVE_MOUNT_CACHE:
            _DRIVE_MOUNT_CACHE.pop(next(iter(_DRIVE_MOUNT_CACHE)))
        _DRIVE_MOUNT_CACHE[endpoint] = mounted


def mount_drive(session_name: str) -> dict[str, Any]:
    """零浏览器静默挂载 Google Drive (`colab drive mount -s <session_name>`)。"""
    sync_session_files(session_name)
    rc, out, err = _run_colab(["drive", "mount", "-s", session_name], timeout=60)
    if rc != 0:
        raise RuntimeError(err or out or f"挂载 Google Drive 失败 (rc={rc})")
    _set_drive_mount_cache(_resolve_session_endpoint(session_name), True)
    return {"mounted": True, "session_name": session_name, "output": out}


def unmount_drive(session_name: str) -> dict[str, Any]:
    """卸载 Google Drive (`colab drive umount -s <session_name>`)。"""
    sync_session_files(session_name)
    rc, out, err = _run_colab(["drive", "umount", "-s", session_name], timeout=45)
    if rc != 0:
        raise RuntimeError(err or out or f"卸载 Google Drive 失败 (rc={rc})")
    _set_drive_mount_cache(_resolve_session_endpoint(session_name), False)
    return {"mounted": False, "session_name": session_name, "output": out}


def drive_status(session_name: str) -> dict[str, Any]:
    """查询指定运行时 Google Drive 挂载状态并更新缓存。"""
    sync_session_files(session_name)
    rc, out, err = _run_colab(["drive", "status", "-s", session_name], timeout=25)
    text = (out or err or "").strip()
    mounted: bool | None = None
    if re.search(r"\bnot mounted\b", text, re.I):
        mounted = False
    elif re.search(r"\bMOUNTED\b", text):
        mounted = True
    elif rc == 0 and "mounted at" in text.lower():
        mounted = True
    if mounted is not None:
        _set_drive_mount_cache(_resolve_session_endpoint(session_name), mounted)
    return {
        "ok": rc == 0,
        "mounted": mounted,
        "session_name": session_name,
        "output": text,
    }
