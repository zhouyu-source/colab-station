# -*- coding: utf-8 -*-
"""Google Colab CLI 统一会话桥接层：账号、用量、会话同步、网页直连、SSH 终端、云盘挂载与幽灵清理。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .settings import (
    build_subprocess_env,
    load_config,
    resolve_colab_exe,
    resolve_colab_uv_python,
)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
COLAB_CONFIG_ROOT = Path.home() / ".config" / "colab-cli"

_DRIVE_LOCK = threading.Lock()
_DRIVE_MOUNT_CACHE: dict[str, bool] = {}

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
    proc = subprocess.run(
        [exe, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def _active_account_name() -> str:
    accounts = list_accounts()
    for acc in accounts:
        if acc.get("active"):
            return str(acc["name"])
    return "default"


def sync_session_files(session_name: str | None = None, account: str | None = None) -> None:
    """双向同步 ~/.config/colab-cli/sessions.json 与 accounts/<account>/sessions.json，消除会话割裂。"""
    acc = account or _active_account_name()
    root_file = COLAB_CONFIG_ROOT / "sessions.json"
    acct_file = COLAB_CONFIG_ROOT / "accounts" / acc / "sessions.json"
    acct_file.parent.mkdir(parents=True, exist_ok=True)

    root_data: dict[str, Any] = {}
    acct_data: dict[str, Any] = {}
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
            # 以更新时间或包含最新 endpoint 为准
            if r_val != a_val:
                # 优先保留带 created_at 较新的记录
                r_ts = float(r_val.get("created_at") or 0)
                a_ts = float(a_val.get("created_at") or 0)
                if r_ts >= a_ts:
                    acct_data[k] = r_val
                    changed_acct = True
                else:
                    root_data[k] = a_val
                    changed_root = True

    if changed_root:
        root_file.write_text(json.dumps(root_data, indent=2), encoding="utf-8")
    if changed_acct:
        acct_file.write_text(json.dumps(acct_data, indent=2), encoding="utf-8")


def list_accounts() -> list[dict[str, Any]]:
    """解析 `colab account list` 输出。"""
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
            items.append(
                {
                    "active": bool(m.group("active")),
                    "name": m.group("name").strip(),
                    "email": m.group("email").strip(),
                    "colab_auth": m.group("colab").strip(),
                    "drive_auth": m.group("drive").strip(),
                    "sessions_summary": m.group("sessions").strip(),
                }
            )
    return items


def switch_account(account_name: str) -> dict[str, Any]:
    """切换当前激活的 Google Colab 账号。"""
    rc, out, err = _run_colab(["account", "use", account_name], timeout=15)
    if rc != 0:
        raise RuntimeError(err or out or f"切换账号 {account_name} 失败")
    return {"switched": True, "account": account_name, "output": out}


def remove_account(account_name: str, force: bool = True) -> dict[str, Any]:
    """删除指定的 Google Colab 账号配置。"""
    clean = account_name.strip()
    if not clean:
        raise ValueError("账号名称不能为空")
    args = ["account", "remove", clean]
    if force:
        args.append("--force")
    rc, out, err = _run_colab(args, timeout=20)
    if rc != 0:
        raise RuntimeError(err or out or f"删除账号 {clean} 失败")
    return {"removed": True, "account": clean, "output": out}


def get_usage() -> dict[str, Any]:
    """解析 `colab usage` 输出，返回余额、每小时消耗与活跃 assignment 数。"""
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


def create_runtime(
    session_name: str,
    gpu: str | None = "L4",
    high_mem: bool = False,
    tpu: str | None = None,
) -> dict[str, Any]:
    """创建新的 Colab 运行时，并自动双向同步 sessions.json。"""
    clean_name = re.sub(r"[^a-zA-Z0-9_.-]", "-", session_name.strip())
    if not clean_name:
        raise ValueError("会话名称不能为空")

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


def stop_runtime(session_name: str) -> dict[str, Any]:
    """停止指定命名运行时并清理本地同步配置。"""
    rc, out, err = _run_colab(["stop", "-s", session_name], timeout=45)
    if rc != 0:
        raise RuntimeError(err or out or f"停止会话 {session_name} 失败")

    # 同步删除根 sessions.json 中的残留条目
    root_file = COLAB_CONFIG_ROOT / "sessions.json"
    if root_file.exists():
        try:
            d = json.loads(root_file.read_text(encoding="utf-8"))
            if isinstance(d, dict) and session_name in d:
                del d[session_name]
                root_file.write_text(json.dumps(d, indent=2), encoding="utf-8")
        except Exception:
            pass
    return {"stopped": True, "session_name": session_name, "output": out}


def _run_uv_colab_python(code: str, timeout: int = 35) -> dict[str, Any]:
    """在 google-colab-cli 隔离 Python 环境中执行底层 colab_cli 操作并解析 JSON 输出。"""
    py = resolve_colab_uv_python()
    if not py:
        raise RuntimeError("未找到 google-colab-cli 的 uv Python 隔离环境，无法执行底层认领/清场。")
    env = build_subprocess_env()
    p = subprocess.run(
        [py, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
        creationflags=CREATE_NO_WINDOW,
    )
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip()
    if p.returncode != 0:
        raise RuntimeError(err or out or f"colab_cli 脚本执行失败 (rc={p.returncode})")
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

s = SessionState(
    name={session_name!r},
    token=chosen.runtime_proxy_info.token,
    url=chosen.runtime_proxy_info.url,
    endpoint=chosen.endpoint,
    variant=var_str,
    accelerator=acc_str,
    machine_shape=shape_str,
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
    """一键在 Windows Terminal (或 PowerShell 新窗口) 中启动 `colab ssh -s <session_name>` 交互式终端。"""
    import base64

    sync_session_files(session_name)
    exe = _require_colab_exe()
    env = build_subprocess_env()
    safe_sess = session_name.replace('"', "")
    ps_script = (
        f'Write-Host "正在连接 Colab 运行时 [{safe_sess}] SSH 终端..." -ForegroundColor Cyan\n'
        f'& "{exe}" ssh -s "{safe_sess}"\n'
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


def mount_drive(session_name: str) -> dict[str, Any]:
    """零浏览器静默挂载 Google Drive (`colab drive mount -s <session_name>`)。"""
    sync_session_files(session_name)
    rc, out, err = _run_colab(["drive", "mount", "-s", session_name], timeout=60)
    if rc != 0:
        raise RuntimeError(err or out or f"挂载 Google Drive 失败 (rc={rc})")
    ep = _resolve_session_endpoint(session_name)
    if ep:
        with _DRIVE_LOCK:
            _DRIVE_MOUNT_CACHE[ep] = True
    return {"mounted": True, "session_name": session_name, "output": out}


def unmount_drive(session_name: str) -> dict[str, Any]:
    """卸载 Google Drive (`colab drive umount -s <session_name>`)。"""
    sync_session_files(session_name)
    rc, out, err = _run_colab(["drive", "umount", "-s", session_name], timeout=45)
    if rc != 0:
        raise RuntimeError(err or out or f"卸载 Google Drive 失败 (rc={rc})")
    ep = _resolve_session_endpoint(session_name)
    if ep:
        with _DRIVE_LOCK:
            _DRIVE_MOUNT_CACHE[ep] = False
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
    ep = _resolve_session_endpoint(session_name)
    if ep and mounted is not None:
        with _DRIVE_LOCK:
            _DRIVE_MOUNT_CACHE[ep] = mounted
    return {
        "ok": rc == 0,
        "mounted": mounted,
        "session_name": session_name,
        "output": text,
    }
