# -*- coding: utf-8 -*-
"""google-colab-cli 与本地依赖环境极速检测、一键安装/升级及 SSH 密钥初始化。"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .settings import (
    build_subprocess_env,
    load_config,
    resolve_colab_exe,
    resolve_colab_uv_python,
    resolve_uv_exe,
)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
COLAB_CONFIG_ROOT = Path.home() / ".config" / "colab-cli"

_STATIC_LOCK = threading.Lock()
_STATIC_CACHE: dict[str, Any] | None = None


def clear_env_cache() -> None:
    """清除本地环境检测缓存（在安装/升级 CLI 或用户点击重新全面检测时调用）。"""
    global _STATIC_CACHE
    with _STATIC_LOCK:
        _STATIC_CACHE = None


def _run_quick(cmd: list[str], timeout: int = 12) -> tuple[int, str, str]:
    env = build_subprocess_env()
    try:
        p = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as exc:
        return -1, "", str(exc)


def _read_colab_version_fast(colab_exe: str | None) -> str | None:
    """直接读取 google-colab-cli 的 METADATA 文件获取版本号（~1ms，无需启动 Python 子进程）。"""
    uv_py = resolve_colab_uv_python()
    if uv_py:
        tool_root = Path(uv_py).parent.parent
        sp = tool_root / "Lib" / "site-packages"
        if not sp.is_dir():
            cands = list(tool_root.glob("lib/python*/site-packages"))
            if cands:
                sp = cands[0]
        if sp.is_dir():
            for meta in sp.glob("google_colab_cli-*.dist-info/METADATA"):
                try:
                    for line in meta.read_text(encoding="utf-8", errors="ignore").splitlines():
                        if line.startswith("Version:"):
                            return line.split(":", 1)[1].strip()
                except Exception:
                    pass

    # 检查 uv receipt / 或回落仅一次 colab version
    if colab_exe:
        rc, out, err = _run_quick([colab_exe, "version"], timeout=10)
        text = out or err
        m = re.search(r"(\d+\.\d+\.\d+[^\s]*)", text)
        return m.group(1) if m else (text.splitlines()[0] if text else "unknown")
    return None


def _is_valid_account_entry(name: str, info: Any) -> bool:
    """排除 colab-ext 清空账号后自动回填的无凭据空白 default 占位配置。"""
    if name.strip().lower() != "default":
        return True
    if not isinstance(info, dict):
        return False
    if info.get("email") or info.get("user_id") or info.get("adc_credentials_file"):
        return True
    acct_dir = COLAB_CONFIG_ROOT / "accounts" / name
    if acct_dir.is_dir():
        for p in acct_dir.iterdir():
            if p.is_file() and "token" in p.name.lower():
                return True
    return False


def _check_accounts_offline() -> tuple[bool, str]:
    """直接读取本地 ~/.config/colab-cli/accounts.json 判断账号是否已配置（~1ms，不启子进程）。"""
    acct_json = COLAB_CONFIG_ROOT / "accounts.json"
    if not acct_json.is_file():
        return False, ""
    try:
        data = json.loads(acct_json.read_text(encoding="utf-8"))
        accounts = data.get("accounts") or {}
        if isinstance(accounts, dict) and accounts:
            valid = {k: v for k, v in accounts.items() if _is_valid_account_entry(str(k), v)}
            if not valid:
                return False, ""
            active = data.get("active") if data.get("active") in valid else next(iter(valid.keys()))
            info = valid.get(active) if isinstance(valid.get(active), dict) else {}
            email = info.get("email") or active
            return True, f"活跃账号: {active} ({email})"
        if isinstance(accounts, list) and accounts:
            return True, f"已配置 {len(accounts)} 个账号"
    except Exception:
        pass
    return False, ""


def _scan_static_tools(force: bool = False) -> dict[str, Any]:
    global _STATIC_CACHE
    with _STATIC_LOCK:
        if _STATIC_CACHE is not None and not force:
            return dict(_STATIC_CACHE)

    cfg = load_config()
    colab_exe = resolve_colab_exe(cfg)
    uv_exe = resolve_uv_exe()
    ssh_exe = shutil.which("ssh")
    wt_exe = shutil.which("wt")
    pwsh_exe = shutil.which("pwsh") or shutil.which("powershell")
    colab_version = _read_colab_version_fast(colab_exe) if colab_exe else None

    uv_version = None
    if uv_exe:
        rc, out, _ = _run_quick([uv_exe, "--version"], timeout=5)
        if rc == 0 and out:
            uv_version = out.splitlines()[0].strip()

    static = {
        "colab_installed": bool(colab_exe),
        "colab_path": colab_exe,
        "colab_version": colab_version,
        "uv_installed": bool(uv_exe),
        "uv_path": uv_exe,
        "uv_version": uv_version,
        "ssh_installed": bool(ssh_exe),
        "ssh_path": ssh_exe,
        "wt_installed": bool(wt_exe),
        "wt_path": wt_exe,
        "shell_path": pwsh_exe,
    }
    with _STATIC_LOCK:
        _STATIC_CACHE = dict(static)
    return static


def inspect_environment(check_update: bool = False, force: bool = False) -> dict[str, Any]:
    """极速检测 google-colab-cli、uv、SSH、Windows Terminal 与本地账号配置。"""
    t0 = time.perf_counter()
    if force:
        clear_env_cache()
    info = _scan_static_tools(force=force)

    ssh_dir = Path.home() / ".ssh"
    pub_candidates = [ssh_dir / "id_ed25519.pub", ssh_dir / "id_ecdsa.pub", ssh_dir / "id_rsa.pub"]
    ssh_pubkey = next((str(p) for p in pub_candidates if p.is_file()), None)

    accounts_ok, account_summary = _check_accounts_offline()

    update_status = None
    if check_update and info["colab_path"]:
        rc, out, err = _run_quick([info["colab_path"], "update"], timeout=15)
        update_status = (out or err).strip()

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    info.update(
        {
            "ssh_key_exists": bool(ssh_pubkey),
            "ssh_pubkey_path": ssh_pubkey,
            "accounts_configured": accounts_ok,
            "account_summary": account_summary,
            "update_status": update_status,
            "elapsed_ms": elapsed_ms,
            "ready": bool(info["colab_installed"] and accounts_ok),
        }
    )
    return info


class InstallTaskManager:
    """管理 google-colab-cli 一键安装/升级异步任务与实时日志。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = False
        self.status = "idle"
        self.logs: list[str] = []
        self.result_env: dict[str, Any] | None = None
        self.error: str | None = None

    def _append(self, line: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            self.logs.append(f"[{ts}] {line}")
            if len(self.logs) > 400:
                self.logs = self.logs[-400:]

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "status": self.status,
                "logs": list(self.logs),
                "error": self.error,
                "environment": self.result_env,
            }

    def start_install(self, method: str = "auto", upgrade: bool = True) -> dict[str, Any]:
        with self._lock:
            if self.running:
                return {"started": False, "message": "已有安装任务正在运行中"}
            self.running = True
            self.status = "running"
            self.logs = []
            self.error = None
            self.result_env = None

        t = threading.Thread(target=self._worker, args=(method, upgrade), daemon=True)
        t.start()
        return {"started": True, "message": "已启动 google-colab-cli 安装任务"}

    def _stream_cmd(self, cmd: list[str], title: str) -> int:
        self._append(f"执行: {title}")
        self._append(f"$ {' '.join(cmd)}")
        env = build_subprocess_env()
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=CREATE_NO_WINDOW,
            bufsize=1,
        )
        assert proc.stdout is not None
        for line in proc.stdout:
            s = line.rstrip()
            if s:
                self._append(s)
        return proc.wait()

    def _worker(self, method: str, upgrade: bool) -> None:
        try:
            uv_exe = resolve_uv_exe()
            if method in ("auto", "uv"):
                if not uv_exe:
                    self._append("未检测到 uv，正在通过官方安装脚本安装 uv ...")
                    rc = self._stream_cmd(
                        [
                            "powershell",
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-Command",
                            "irm https://astral.sh/uv/install.ps1 | iex",
                        ],
                        "安装 uv 包管理器",
                    )
                    uv_exe = resolve_uv_exe()
                    if rc != 0 or not uv_exe:
                        self._append("uv 安装未能完成，尝试使用 pip 回落安装 google-colab-cli ...")

                if uv_exe:
                    cmd = [uv_exe, "tool", "install"]
                    if upgrade:
                        cmd.append("--upgrade")
                    cmd.append("google-colab-cli")
                    rc = self._stream_cmd(cmd, "使用 uv 安装/升级 google-colab-cli")
                    if rc == 0:
                        self._stream_cmd([uv_exe, "tool", "update-shell"], "更新 shell PATH")
                    else:
                        raise RuntimeError(f"uv tool install 退出码 {rc}")
                else:
                    rc = self._stream_cmd(
                        [sys.executable, "-m", "pip", "install", "--user", "--upgrade", "google-colab-cli"],
                        "使用 pip 安装/升级 google-colab-cli",
                    )
                    if rc != 0:
                        raise RuntimeError(f"pip install 退出码 {rc}")
            else:
                rc = self._stream_cmd(
                    [sys.executable, "-m", "pip", "install", "--user", "--upgrade", "google-colab-cli"],
                    "使用 pip 安装/升级 google-colab-cli",
                )
                if rc != 0:
                    raise RuntimeError(f"pip install 退出码 {rc}")

            env_info = inspect_environment(check_update=False, force=True)
            if not env_info["colab_installed"]:
                raise RuntimeError("安装流程结束但仍未找到 colab.exe，请检查网络或手动指定路径。")

            self._append(f"安装验证成功！colab 路径: {env_info['colab_path']} (v{env_info['colab_version']})")
            with self._lock:
                self.result_env = env_info
                self.status = "success"
                self.running = False
        except Exception as exc:
            self._append(f"[错误] {exc}")
            with self._lock:
                self.error = str(exc)
                self.status = "error"
                self.running = False


install_manager = InstallTaskManager()


def generate_ssh_key() -> dict[str, Any]:
    """若 ~/.ssh/id_ed25519 不存在则一键生成，确保 colab ssh 与端口转发开箱即用。"""
    ssh_keygen = shutil.which("ssh-keygen")
    if not ssh_keygen:
        raise RuntimeError("未在系统中找到 ssh-keygen，请启用 Windows OpenSSH 客户端。")
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(parents=True, exist_ok=True)
    key_path = ssh_dir / "id_ed25519"
    pub_path = ssh_dir / "id_ed25519.pub"
    if key_path.exists() and pub_path.exists():
        return {"created": False, "pubkey_path": str(pub_path), "message": "SSH 密钥已存在"}

    rc, out, err = _run_quick(
        [ssh_keygen, "-t", "ed25519", "-N", "", "-f", str(key_path), "-C", "colab-station"],
        timeout=20,
    )
    if rc != 0 or not pub_path.exists():
        raise RuntimeError(f"生成 SSH 密钥失败: {err or out}")
    return {"created": True, "pubkey_path": str(pub_path), "message": "已生成 ed25519 SSH 密钥"}


def _encode_ps_command(script: str) -> str:
    """将 PowerShell 脚本编码为 UTF-16LE Base64，彻底避免 wt.exe 将分号拆分成多个标签页。"""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def launch_account_login_terminal(account_name: str | None = None, is_new: bool = False) -> dict[str, Any]:
    """在独立终端窗口拉起 colab account login / add 完成 Google OAuth 交互授权。"""
    colab_exe = resolve_colab_exe()
    if not colab_exe:
        raise RuntimeError("尚未安装 google-colab-cli，请先一键安装。")
    sub = "add" if is_new else "login"
    args_str = f'& "{colab_exe}" account {sub}'
    if account_name and account_name.strip():
        safe_name = account_name.strip().replace('"', "")
        args_str += f' "{safe_name}"'
    ps_script = (
        f'{args_str}\n'
        'Write-Host ""\n'
        'Write-Host "操作完成，可关闭此窗口返回 Colab Station。" -ForegroundColor Green\n'
        'Read-Host "按回车退出"\n'
    )
    encoded = _encode_ps_command(ps_script)

    env = build_subprocess_env()
    wt_exe = shutil.which("wt")
    if wt_exe:
        subprocess.Popen(
            [wt_exe, "new-tab", "--title", f"Colab 账号授权 ({sub})", "powershell", "-NoProfile", "-EncodedCommand", encoded],
            env=env,
        )
    else:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-EncodedCommand", encoded],
            env=env,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )
    return {"launched": True, "action": sub, "account": account_name or "default"}
