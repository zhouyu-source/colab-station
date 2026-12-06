# -*- coding: utf-8 -*-
"""google-colab-cli 与本地依赖环境极速检测、一键安装/升级及 SSH 密钥初始化。"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

from .settings import (
    build_subprocess_env,
    load_config,
    resolve_colab_exe,
    resolve_colab_uv_python,
    resolve_uv_exe,
)

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
COLAB_CONFIG_ROOT = Path.home() / ".config" / "colab-cli"
COLAB_EXT_ARCHIVE_URL = "https://github.com/deluxebear/colab-ext/archive/refs/heads/main.zip"

_STATIC_LOCK = threading.Lock()
_STATIC_CACHE: dict[str, Any] | None = None
_ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _ps_single_quote(val: str) -> str:
    """将文本安全包装为 PowerShell 单引号字面量，禁止 $() 与反引号展开。"""
    return "'" + str(val).replace("'", "''") + "'"


def _resolve_system_python_cmd() -> list[str] | None:
    """解析可用于 `pip install` 的真实 Python 解释器（兼容 PyInstaller 单文件冻结环境）。"""
    if not getattr(sys, "frozen", False):
        return [sys.executable]
    for name in ("python", "python3"):
        exe = shutil.which(name)
        if exe:
            return [exe]
    py_launcher = shutil.which("py")
    if py_launcher:
        return [py_launcher, "-3"]
    return None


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


def _py_site_sort_key(path: Path) -> tuple[int, ...]:
    """按真实 Python 版本号元组排序 lib/pythonX.Y 目录，避免 python3.9 排在 python3.11 前。"""
    m = re.search(r"python(\d+)(?:\.(\d+))?", str(path).lower())
    if not m:
        return (0, 0)
    return (int(m.group(1)), int(m.group(2) or 0))


def _resolve_colab_site_packages(colab_exe: str | None = None) -> Path | None:
    """定位实际安装有 `colab_cli` 包的 site-packages 目录（优先 uv 工具隔离环境）。"""
    uv_py = resolve_colab_uv_python()
    if uv_py:
        tool_root = Path(uv_py).parent.parent
        cands = [tool_root / "Lib" / "site-packages", *sorted(tool_root.glob("lib/python*/site-packages"), key=_py_site_sort_key, reverse=True)]
        for sp in cands:
            if (sp / "colab_cli").is_dir() or list(sp.glob("google_colab_cli-*.dist-info")):
                return sp
        for sp in cands:
            if sp.is_dir():
                return sp

    if colab_exe:
        exe_path = Path(colab_exe)
        # 检查 Scripts/bin 同级环境下的 site-packages
        tool_root = exe_path.parent.parent
        cands = [tool_root / "Lib" / "site-packages", *sorted(tool_root.glob("lib/python*/site-packages"), key=_py_site_sort_key, reverse=True)]
        for sp in cands:
            if (sp / "colab_cli").is_dir():
                return sp
    return None


def _download_colab_ext(ext_dir: Path, log_cb: Callable[[str], None] | None = None) -> None:
    """从官方仓库下载 deluxebear/colab-ext 源码压缩包并解压至 ~/.colab-ext（纯标准库，支持代理）。"""
    if log_cb:
        log_cb("未检测到本地 ~/.colab-ext，正在下载 colab-ext 多账号与云盘扩展 ...")
    cfg = load_config()
    proxy_url = str(cfg.get("proxy_url") or "").strip() or None
    handlers: list[Any] = []
    if proxy_url:
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(COLAB_EXT_ARCHIVE_URL, headers={"User-Agent": "ColabStation"})
    with opener.open(req, timeout=30) as resp:
        raw = resp.read()

    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        names = zf.namelist()
        if not names:
            raise RuntimeError("colab-ext 压缩包为空")
        top_prefix = names[0].split("/", 1)[0] + "/"
        ext_dir.mkdir(parents=True, exist_ok=True)
        for member in names:
            if not member.startswith(top_prefix):
                continue
            rel = member[len(top_prefix) :]
            if not rel or rel.endswith("/"):
                continue
            if rel == "colab_ext_loader.py" or rel.startswith("colab_ext/"):
                target = (ext_dir / rel).resolve()
                if not target.is_relative_to(ext_dir.resolve()):
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)


def ensure_colab_ext(
    colab_exe: str | None = None,
    allow_download: bool = False,
    log_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """确保 colab-ext（提供 `colab account` / `colab drive` 命令）已挂载到 google-colab-cli 环境。"""
    ext_dir = Path.home() / ".colab-ext"
    has_source = (ext_dir / "colab_ext" / "inject.py").is_file() and (ext_dir / "colab_ext_loader.py").is_file()
    if not has_source:
        if not allow_download:
            return {"ok": False, "wired": False, "reason": "missing_source"}
        _download_colab_ext(ext_dir, log_cb=log_cb)
        has_source = (ext_dir / "colab_ext" / "inject.py").is_file() and (ext_dir / "colab_ext_loader.py").is_file()
        if not has_source:
            raise RuntimeError("下载 colab-ext 后未找到 colab_ext_loader.py，请检查压缩包内容。")

    site_dir = _resolve_colab_site_packages(colab_exe)
    if not site_dir:
        return {"ok": False, "wired": False, "reason": "missing_site_packages"}

    pth_file = site_dir / "colab_ext.pth"
    if pth_file.is_file():
        return {"ok": True, "wired": True, "changed": False, "pth": str(pth_file), "site_dir": str(site_dir)}

    inject_path = ext_dir / "colab_ext" / "inject.py"
    spec = importlib.util.spec_from_file_location("_cs_colab_ext_inject", str(inject_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {inject_path}")
    mod = importlib.util.module_from_spec(spec)
    old_ext_env = os.environ.get("COLAB_EXT_SOURCE")
    try:
        spec.loader.exec_module(mod)
        rep = mod.ensure(site_dir=str(site_dir), copy_source=False, quiet=True)
    finally:
        if old_ext_env is None:
            os.environ.pop("COLAB_EXT_SOURCE", None)
        else:
            os.environ["COLAB_EXT_SOURCE"] = old_ext_env

    if log_cb:
        log_cb(f"已挂载 colab-ext 多账号与云盘扩展 -> {rep.get('pth') or pth_file}")
    return {
        "ok": True,
        "wired": bool((site_dir / "colab_ext.pth").is_file()),
        "changed": bool(rep.get("changed")),
        "pth": str(rep.get("pth") or pth_file),
        "site_dir": str(site_dir),
    }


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
    """仅将已完成授权且非无邮箱 default 占位的账号视为有效已配置账号。"""
    if not isinstance(info, dict):
        return False
    clean_name = name.strip().lower()
    email = str(info.get("email") or "").strip()
    if clean_name == "default" and (not email or email == "-"):
        return False
    if email and email != "-":
        return True
    if info.get("user_id") or info.get("adc_credentials_file"):
        return True
    acct_dir = COLAB_CONFIG_ROOT / "accounts" / name
    if acct_dir.is_dir():
        for p in acct_dir.iterdir():
            if p.is_file() and "token" in p.name.lower() and p.stat().st_size > 0:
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
    ext_installed = False
    if info["colab_installed"]:
        try:
            ext_res = ensure_colab_ext(colab_exe=info["colab_path"], allow_download=False)
            ext_installed = bool(ext_res.get("wired"))
        except Exception:
            ext_installed = False

    update_status = None
    if check_update and info["colab_path"]:
        rc, out, err = _run_quick([info["colab_path"], "update"], timeout=15)
        update_status = (out or err).strip()

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
    info.update(
        {
            "colab_ext_installed": ext_installed,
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
    """管理环境组件（uv / google-colab-cli / OpenSSH）一键安装升级异步任务与实时日志。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = False
        self.status = "idle"
        self.component = "colab"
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
                "component": self.component,
                "logs": list(self.logs),
                "error": self.error,
                "environment": self.result_env,
            }

    def start_install(self, method: str = "auto", upgrade: bool = True) -> dict[str, Any]:
        return self.start_component_task("colab", method=method, upgrade=upgrade)

    def start_component_task(
        self,
        component: str,
        method: str = "auto",
        upgrade: bool = True,
    ) -> dict[str, Any]:
        comp = str(component or "colab").strip().lower()
        if comp not in ("uv", "colab", "openssh"):
            raise ValueError(f"不支持的环境组件: {component}")
        labels = {"uv": "uv 包管理器", "colab": "google-colab-cli", "openssh": "Windows OpenSSH"}
        with self._lock:
            if self.running:
                return {"started": False, "message": "已有安装/升级任务正在运行中"}
            self.running = True
            self.status = "running"
            self.component = comp
            self.logs = []
            self.error = None
            self.result_env = None

        t = threading.Thread(target=self._dispatch_worker, args=(comp, method, upgrade), daemon=True)
        t.start()
        return {"started": True, "component": comp, "message": f"已启动 {labels[comp]} 安装/升级任务"}

    def _dispatch_worker(self, component: str, method: str, upgrade: bool) -> None:
        if component == "uv":
            self._worker_uv()
        elif component == "openssh":
            self._worker_openssh()
        else:
            self._worker_colab(method, upgrade)

    def _worker_uv(self) -> None:
        try:
            uv_exe = resolve_uv_exe()
            if uv_exe:
                self._append(f"检测到已有 uv: {uv_exe}，尝试执行自更新...")
                rc = self._stream_cmd([uv_exe, "self", "update"], "更新 uv 包管理器")
                if rc != 0:
                    self._append("uv self update 未完成，改用官方安装脚本刷新安装 ...")
                    rc = self._stream_cmd(
                        [
                            "powershell",
                            "-NoProfile",
                            "-ExecutionPolicy",
                            "Bypass",
                            "-Command",
                            "irm https://astral.sh/uv/install.ps1 | iex",
                        ],
                        "通过官方脚本安装/升级 uv",
                    )
                    if rc != 0:
                        raise RuntimeError(f"uv 安装/升级退出码 {rc}")
            else:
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
                if rc != 0:
                    raise RuntimeError(f"uv 安装退出码 {rc}")

            env_info = inspect_environment(check_update=False, force=True)
            if not env_info["uv_installed"]:
                raise RuntimeError("安装完成但未检测到 uv.exe，请检查网络或手动将 ~/.local/bin 加入 PATH。")
            self._append(f"uv 安装/升级成功: {env_info['uv_version'] or env_info['uv_path']}")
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

    def _worker_openssh(self) -> None:
        try:
            ssh_before = shutil.which("ssh")
            winget_exe = shutil.which("winget")
            handled = False
            if winget_exe:
                action = "upgrade" if ssh_before else "install"
                self._append(f"检测到 winget，尝试通过 winget {action} Microsoft.OpenSSH.Client ...")
                rc = self._stream_cmd(
                    [
                        winget_exe,
                        action,
                        "--id",
                        "Microsoft.OpenSSH.Client",
                        "--accept-package-agreements",
                        "--accept-source-agreements",
                    ],
                    f"winget {action} OpenSSH Client",
                )
                if rc == 0:
                    handled = True
                elif ssh_before:
                    self._append("winget 无可升级包或系统自带 OpenSSH 已由 Windows 管理。")
                    handled = True

            if not handled:
                if os.name != "nt":
                    raise RuntimeError("当前仅支持在 Windows 上自动安装 OpenSSH 客户端。")
                import tempfile

                with tempfile.NamedTemporaryFile(suffix=".log", delete=False) as tf:
                    temp_log = tf.name
                try:
                    self._append("正在请求管理员权限启用 Windows 可选功能 OpenSSH.Client~~~~0.0.1.0（请在弹出的 UAC 窗口中确认）...")
                    ps_inner = (
                        f"Start-Transcript -Path {_ps_single_quote(temp_log)} -Force | Out-Null; "
                        "try { "
                        "$cap = Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0; "
                        "Write-Output ('RestartNeeded=' + $cap.RestartNeeded) "
                        "} finally { Stop-Transcript | Out-Null }"
                    )
                    # 内层脚本改走 -EncodedCommand，彻底避免外层双引号将 $cap 提前展开为空
                    inner_encoded = _encode_ps_command(ps_inner)
                    outer_cmd = (
                        "Start-Process powershell -Verb RunAs -Wait -ArgumentList "
                        f"'-NoProfile','-ExecutionPolicy','Bypass','-EncodedCommand','{inner_encoded}'"
                    )
                    rc = self._stream_cmd(
                        [
                            "powershell",
                            "-NoProfile",
                            "-Command",
                            outer_cmd,
                        ],
                        "启用 Windows OpenSSH 客户端",
                    )
                    if Path(temp_log).is_file():
                        for line in Path(temp_log).read_text(encoding="utf-8", errors="ignore").splitlines():
                            s = line.strip()
                            if s:
                                self._append(s)
                    if rc != 0:
                        raise RuntimeError("Windows OpenSSH 启用未完成（可能取消了管理员授权）。")
                finally:
                    try:
                        Path(temp_log).unlink(missing_ok=True)
                    except Exception:
                        pass

            env_info = inspect_environment(check_update=False, force=True)
            if not env_info["ssh_installed"]:
                raise RuntimeError("未能检测到 ssh.exe，请打开 Windows 设置 -> 系统 -> 可选功能 手动启用 OpenSSH 客户端。")
            self._append(f"OpenSSH 客户端已就绪: {env_info['ssh_path']}")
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

    def _stream_cmd(self, cmd: list[str], title: str, timeout: int = 300) -> int:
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
        timed_out = threading.Event()

        def _watchdog() -> None:
            timed_out.set()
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

        timer = threading.Timer(max(10, int(timeout)), _watchdog)
        timer.daemon = True
        timer.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                s = line.rstrip()
                if s:
                    self._append(s)
            rc = proc.wait()
        finally:
            timer.cancel()
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
        if timed_out.is_set():
            raise TimeoutError(f"{title} 超时（>{timeout}s），已中止子进程")
        return rc

    def _worker_colab(self, method: str, upgrade: bool) -> None:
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
                    cmd = [uv_exe, "tool", "install", "--with", "socksio"]
                    if upgrade:
                        cmd.append("--upgrade")
                    cmd.append("google-colab-cli")
                    rc = self._stream_cmd(cmd, "使用 uv 安装/升级 google-colab-cli")
                    if rc == 0:
                        self._stream_cmd([uv_exe, "tool", "update-shell"], "更新 shell PATH")
                    else:
                        raise RuntimeError(f"uv tool install 退出码 {rc}")
                else:
                    py_cmd = _resolve_system_python_cmd()
                    if not py_cmd:
                        raise RuntimeError("未检测到系统 Python 解释器且 uv 安装失败，请先安装 uv 或 Python 后重试。")
                    rc = self._stream_cmd(
                        [*py_cmd, "-m", "pip", "install", "--user", "--upgrade", "google-colab-cli", "socksio"],
                        "使用 pip 安装/升级 google-colab-cli",
                    )
                    if rc != 0:
                        raise RuntimeError(f"pip install 退出码 {rc}")
            else:
                py_cmd = _resolve_system_python_cmd()
                if not py_cmd:
                    raise RuntimeError("当前便携版环境未检测到系统 Python，请改用 uv 方式或先安装 Python。")
                rc = self._stream_cmd(
                    [*py_cmd, "-m", "pip", "install", "--user", "--upgrade", "google-colab-cli", "socksio"],
                    "使用 pip 安装/升级 google-colab-cli",
                )
                if rc != 0:
                    raise RuntimeError(f"pip install 退出码 {rc}")

            clear_env_cache()
            try:
                ensure_colab_ext(colab_exe=resolve_colab_exe(), allow_download=True, log_cb=self._append)
            except Exception as ext_exc:
                self._append(f"[警告] colab-ext 扩展自动挂载未完成: {ext_exc}")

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
    """在独立终端窗口拉起账号 OAuth 授权：通过 --url-only 自动打开完整浏览器链接，避免终端折行截断 PKCE 参数导致 invalid_grant。"""
    colab_exe = resolve_colab_exe()
    if not colab_exe:
        raise RuntimeError("尚未安装 google-colab-cli，请先一键安装。")
    ext_res = ensure_colab_ext(colab_exe=colab_exe, allow_download=True)
    if not ext_res.get("wired"):
        raise RuntimeError(
            "检测到当前 google-colab-cli 尚未挂载 colab-ext 多账号扩展，请先在「CLI 检测与安装」中重新执行一键安装。"
        )
    sub = "add" if is_new else "login"
    raw_name = (account_name or "").strip()
    if raw_name and not _ACCOUNT_NAME_RE.match(raw_name):
        raise ValueError("账号别名仅支持字母、数字、下划线、点号与连字符（a-zA-Z0-9_.-）")
    ps_colab = _ps_single_quote(colab_exe)
    if raw_name:
        ps_name = _ps_single_quote(raw_name)
        if is_new:
            url_step = (
                f"$urlOut = & {ps_colab} account add {ps_name} --url-only 2>&1\n"
                "if ($LASTEXITCODE -ne 0) {\n"
                f"  $urlOut = & {ps_colab} account login {ps_name} --url-only 2>&1\n"
                "}\n"
            )
        else:
            url_step = f"$urlOut = & {ps_colab} account login {ps_name} --url-only 2>&1\n"
        login_cmd = f"& {ps_colab} account login {ps_name} --code $code --with-drive"
        fallback_cmd = f"& {ps_colab} account {sub} {ps_name} --with-drive"
    else:
        url_step = f"$urlOut = & {ps_colab} account {sub} --url-only 2>&1\n"
        login_cmd = f"& {ps_colab} account login --code $code --with-drive"
        fallback_cmd = f"& {ps_colab} account {sub} --with-drive"

    ps_script = (
        f'Write-Host "正在生成 Google OAuth 授权链接..." -ForegroundColor Cyan\n'
        f"{url_step}"
        '$authUrl = ($urlOut | ForEach-Object { $_.ToString().Trim() } | Where-Object { $_ -match "^https://accounts\\.google\\.com/" } | Select-Object -First 1)\n'
        'if ($authUrl) {\n'
        '  Write-Host ""\n'
        '  Write-Host "已自动在浏览器中打开完整授权页面（防止终端折行截断授权参数）。" -ForegroundColor Green\n'
        '  Write-Host "若浏览器未弹出，请手动复制完整链接打开：" -ForegroundColor DarkGray\n'
        '  Write-Host $authUrl\n'
        '  try { Start-Process $authUrl } catch {}\n'
        '  Write-Host ""\n'
        '  $rawCode = Read-Host "请在浏览器点击允许后，粘贴 Google 显示的授权码并按回车"\n'
        "  $code = ($rawCode -replace '[\\r\\n\\s\\x22\\x27\\x60]', '').Trim()\n"
        '  if ($code) {\n'
        f'    {login_cmd}\n'
        '  } else {\n'
        '    Write-Host "未输入授权码，已取消。" -ForegroundColor Yellow\n'
        '  }\n'
        '} else {\n'
        '  Write-Host "未能以 --url-only 模式获取链接，回落标准交互授权..." -ForegroundColor Yellow\n'
        f'  {fallback_cmd}\n'
        '}\n'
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
