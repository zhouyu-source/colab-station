# -*- coding: utf-8 -*-
"""应用配置管理与代理环境构造。"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

_LOGGER = logging.getLogger("colab_station.settings")
_CONFIG_LOCK = threading.RLock()
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def validate_session_name(session_name: str) -> str:
    """统一校验会话名称白名单，防 SSH ProxyCommand 命令注入与路径异常。"""
    clean = str(session_name or "").strip()
    if not clean or ".." in clean or not _SAFE_IDENT_RE.match(clean):
        raise ValueError("会话名称仅支持 1-64 位字母、数字、下划线、点号与连字符，且不能包含 '..'")
    return clean


def validate_account_name(account_name: str) -> str:
    """统一校验账号别名白名单，防止 accounts/<acc>/sessions.json 路径遍历。"""
    clean = str(account_name or "").strip()
    if not clean or clean in (".", "..") or ".." in clean or not _SAFE_IDENT_RE.match(clean):
        raise ValueError("账号别名仅支持 1-64 位字母、数字、下划线、点号与连字符，且不能包含 '..'")
    return clean


def get_runtime_token_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "ColabStation"
    base.mkdir(parents=True, exist_ok=True)
    return base / ".runtime_token"


def write_runtime_token(token: str, port: int) -> Path:
    """将当前运行实例的随机 API 令牌与端口写入用户私有目录，供本机 CLI 自动认证。"""
    path = get_runtime_token_path()
    payload = json.dumps({"token": token, "port": int(port), "pid": os.getpid()}, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(prefix=".runtime_token.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(payload)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def read_runtime_token(port: int | None = None) -> str:
    """读取本机运行中的 Colab Station 随机 API 令牌（可选按端口匹配）。"""
    path = get_runtime_token_path()
    if not path.is_file():
        return ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return ""
        if port is not None and data.get("port") and int(data["port"]) != int(port):
            return ""
        return str(data.get("token") or "").strip()
    except Exception:
        return ""


def _resolve_runtime_roots() -> tuple[Path, Path]:
    """区分内置只读资源目录（_MEIPASS / 源码根目录）与可写配置目录（EXE 同级目录或 LocalAppData）。"""
    if getattr(sys, "frozen", False):
        resource_root = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        exe_dir = Path(sys.executable).resolve().parent
        # 优先放在 EXE 同级目录（便携版体验）；若无写权限则回退到 LocalAppData
        try:
            probe = exe_dir / ".colab_station_write_probe"
            probe.touch()
            probe.unlink()
            data_root = exe_dir
        except OSError:
            data_root = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "ColabStation"
            data_root.mkdir(parents=True, exist_ok=True)
        return resource_root, data_root
    repo_root = Path(__file__).resolve().parent.parent
    return repo_root, repo_root


RESOURCE_ROOT, APP_ROOT = _resolve_runtime_roots()
FRONTEND_DIR = RESOURCE_ROOT / "frontend"
BUILTIN_SCRIPTS_DIR = RESOURCE_ROOT / "scripts"
CONFIG_PATH = APP_ROOT / "config.json"

DEFAULT_PRESET_SCRIPTS: list[dict[str, Any]] = [
    {
        "id": "preset_gpu_env",
        "name": "GPU 与磁盘体检",
        "description": "查看显卡型号、显存、内存与磁盘空间",
        "language": "bash",
        "command": "nvidia-smi --query-gpu=name,memory.used,memory.total,utilization.gpu --format=csv && free -h && df -h /content",
        "log_path": "/tmp/colab_env_check.log",
        "mount_drive_first": False,
    },
    {
        "id": "preset_drive_ls",
        "name": "查看云盘目录",
        "description": "检查 /content 与 Google Drive 挂载目录",
        "language": "bash",
        "command": "ls -la /content && ls -la /content/drive/MyDrive 2>&1 || true",
        "log_path": "/tmp/colab_drive_ls.log",
        "mount_drive_first": False,
    },
    {
        "id": "preset_qwen4_l4_strata",
        "name": "Qwen4-35B-A3B 一键部署 (L4 · PolyStrata)",
        "description": "内置脚本：在 L4 GPU 上极速部署 Qwen4-35B-A3B (CUDA 13 · 256K 上下文 · OpenAI/Anthropic 双协议)",
        "language": "bash",
        "command": "bash start_qwen4_l4_strata.sh",
        "log_path": "/tmp/qwen4_strata_server.log",
        "mount_drive_first": False,
        "source_type": "local_script",
        "local_script_path": str(BUILTIN_SCRIPTS_DIR / "start_qwen4_l4_strata.sh"),
        "companion_py_path": str(BUILTIN_SCRIPTS_DIR / "start_qwen4_l4_strata.py"),
        "script_args": {},
        "extra_args": "",
    },
]

DEFAULT_FORWARD_PRESETS: list[dict[str, Any]] = [
    {"id": "fw_18080", "note": "Qwen4 / PolyStrata", "remote_port": 18080, "local_port": 18080},
    {"id": "fw_8188", "note": "", "remote_port": 8188, "local_port": 18188},
    {"id": "fw_7860", "note": "Gradio", "remote_port": 7860, "local_port": 17860},
    {"id": "fw_8888", "note": "Jupyter", "remote_port": 8888, "local_port": 18888},
    {"id": "fw_8000", "note": "", "remote_port": 8000, "local_port": 18000},
    {"id": "fw_6006", "note": "TensorBoard", "remote_port": 6006, "local_port": 16006},
]

DEFAULT_CONFIG: dict[str, Any] = {
    "colab_exe": "",
    "proxy_url": "",
    "keepalive_interval_sec": 600,
    "minimize_to_tray": True,
    "close_action": "ask",
    "browser_authuser": "",
    "theme": "light",
    "preset_scripts": DEFAULT_PRESET_SCRIPTS,
    "forward_presets": DEFAULT_FORWARD_PRESETS,
}


def _normalize_forward_preset(item: dict[str, Any], *, strict: bool = False) -> dict[str, Any] | None:
    try:
        remote_port = int(item.get("remote_port"))
        local_port = int(item.get("local_port"))
    except (TypeError, ValueError):
        if strict:
            raise ValueError("远端端口和本地端口必须为 1 – 65535 之间的整数")
        return None
    if not (1 <= remote_port <= 65535 and 1 <= local_port <= 65535):
        if strict:
            raise ValueError("端口号需为 1 – 65535 之间的整数")
        return None
    note = str(item.get("note") or "").strip()[:40]
    return {
        "id": str(item.get("id") or f"fw_{uuid.uuid4().hex[:8]}"),
        "note": note,
        "remote_port": remote_port,
        "local_port": local_port,
    }


def _normalize_preset(item: dict[str, Any]) -> dict[str, Any]:
    lang = str(item.get("language") or "bash").lower()
    if lang not in ("bash", "python"):
        lang = "bash"
    src_type = str(item.get("source_type") or "inline").strip().lower()
    if src_type not in ("inline", "local_script"):
        src_type = "inline"
    raw_args = item.get("script_args")
    script_args = dict(raw_args) if isinstance(raw_args, dict) else {}
    return {
        "id": str(item.get("id") or f"preset_{uuid.uuid4().hex[:8]}"),
        "name": str(item.get("name") or "未命名指令").strip(),
        "description": str(item.get("description") or "").strip(),
        "language": lang,
        "command": str(item.get("command") or ""),
        "log_path": str(item.get("log_path") or "/tmp/colab_task.log").strip() or "/tmp/colab_task.log",
        "mount_drive_first": bool(item.get("mount_drive_first", False)),
        "source_type": src_type,
        "local_script_path": str(item.get("local_script_path") or "").strip(),
        "companion_py_path": str(item.get("companion_py_path") or "").strip(),
        "script_args": script_args,
        "extra_args": str(item.get("extra_args") or "").strip(),
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """使用同目录临时文件 + os.replace 原子写入配置，防止并发读写或崩溃导致文件截断。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, indent=2)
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


def load_config() -> dict[str, Any]:
    """加载应用配置，缺失字段自动用默认值补齐，并清理旧版 ComfyUI 残留字段。"""
    with _CONFIG_LOCK:
        cfg = dict(DEFAULT_CONFIG)
        if CONFIG_PATH.exists():
            try:
                saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(saved, dict):
                    for key in DEFAULT_CONFIG:
                        if key in saved:
                            cfg[key] = saved[key]
                else:
                    raise ValueError("config.json 根节点不是对象")
            except Exception as exc:
                # 损坏时自动备份原文件，避免下次保存静默覆盖导致用户自定义指令永久丢失
                try:
                    bak = CONFIG_PATH.with_name(f"{CONFIG_PATH.name}.corrupt.{int(time.time())}.bak")
                    if not bak.exists():
                        shutil.copy2(CONFIG_PATH, bak)
                    _LOGGER.warning("config.json 解析失败 (%s)，已备份至 %s 并回落默认配置", exc, bak)
                except Exception:
                    _LOGGER.warning("config.json 解析失败 (%s)，已回落默认配置", exc)
        if cfg.get("theme") not in ("dark", "light"):
            cfg["theme"] = "light"
        if cfg.get("close_action") not in ("ask", "tray", "exit"):
            cfg["close_action"] = "ask"
        auth_idx = str(cfg.get("browser_authuser") or "").strip()
        cfg["browser_authuser"] = auth_idx if auth_idx.isdigit() else ""
        raw_presets = cfg.get("preset_scripts")
        if isinstance(raw_presets, list):
            cfg["preset_scripts"] = [_normalize_preset(p) for p in raw_presets if isinstance(p, dict)]
        else:
            cfg["preset_scripts"] = [dict(p) for p in DEFAULT_PRESET_SCRIPTS]
        raw_fw = cfg.get("forward_presets")
        if isinstance(raw_fw, list):
            norm_fw = [_normalize_forward_preset(p) for p in raw_fw if isinstance(p, dict)]
            cfg["forward_presets"] = [p for p in norm_fw if p is not None]
        else:
            cfg["forward_presets"] = [dict(p) for p in DEFAULT_FORWARD_PRESETS]
        return cfg


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    """合并更新并持久化保存到 config.json（线程安全 + 原子写入）。"""
    with _CONFIG_LOCK:
        cfg = load_config()
        for key, val in updates.items():
            if key in DEFAULT_CONFIG:
                cfg[key] = val
        if cfg.get("theme") not in ("dark", "light"):
            cfg["theme"] = "light"
        if cfg.get("close_action") not in ("ask", "tray", "exit"):
            cfg["close_action"] = "ask"
        auth_idx = str(cfg.get("browser_authuser") or "").strip()
        cfg["browser_authuser"] = auth_idx if auth_idx.isdigit() else ""
        if isinstance(cfg.get("preset_scripts"), list):
            cfg["preset_scripts"] = [_normalize_preset(p) for p in cfg["preset_scripts"] if isinstance(p, dict)]
        if isinstance(cfg.get("forward_presets"), list):
            norm_fw = [_normalize_forward_preset(p) for p in cfg["forward_presets"] if isinstance(p, dict)]
            cfg["forward_presets"] = [p for p in norm_fw if p is not None]
        _atomic_write_json(CONFIG_PATH, cfg)
        return cfg


def upsert_forward_preset(preset: dict[str, Any]) -> list[dict[str, Any]]:
    """新增或更新一条常用端口转发配置并保存。"""
    norm = _normalize_forward_preset(preset, strict=True)
    if norm is None:
        raise ValueError("端口转发预设参数无效")
    with _CONFIG_LOCK:
        cfg = load_config()
        items: list[dict[str, Any]] = list(cfg["forward_presets"])
        replaced = False
        for idx, old in enumerate(items):
            if old.get("id") == norm["id"]:
                items[idx] = norm
                replaced = True
                break
        if not replaced:
            items.append(norm)
        save_config({"forward_presets": items})
        return items


def delete_forward_preset(preset_id: str) -> list[dict[str, Any]]:
    """删除指定 ID 的常用端口转发配置。"""
    with _CONFIG_LOCK:
        cfg = load_config()
        items = [p for p in cfg["forward_presets"] if p.get("id") != preset_id]
        save_config({"forward_presets": items})
        return items


def upsert_preset(preset: dict[str, Any]) -> list[dict[str, Any]]:
    """新增或更新一条一键指令并保存。"""
    norm = _normalize_preset(preset)
    if not norm["name"]:
        raise ValueError("指令名称不能为空")
    if norm["source_type"] == "local_script":
        if not norm["local_script_path"]:
            raise ValueError("本地脚本路径不能为空")
        if not norm["command"].strip():
            norm["command"] = Path(norm["local_script_path"]).name
    elif not norm["command"].strip():
        raise ValueError("指令内容不能为空")

    with _CONFIG_LOCK:
        cfg = load_config()
        presets: list[dict[str, Any]] = list(cfg["preset_scripts"])
        replaced = False
        for idx, old in enumerate(presets):
            if old.get("id") == norm["id"]:
                presets[idx] = norm
                replaced = True
                break
        if not replaced:
            presets.append(norm)
        save_config({"preset_scripts": presets})
        return presets


def delete_preset(preset_id: str) -> list[dict[str, Any]]:
    """删除指定 ID 的一键指令。"""
    with _CONFIG_LOCK:
        cfg = load_config()
        presets = [p for p in cfg["preset_scripts"] if p.get("id") != preset_id]
        save_config({"preset_scripts": presets})
        return presets


def import_presets(items: list[dict[str, Any]], mode: str = "merge") -> list[dict[str, Any]]:
    """批量导入一键指令（merge 追加/按 id 更新，replace 全量替换）。"""
    cleaned = [
        _normalize_preset(x)
        for x in items
        if isinstance(x, dict)
        and (str(x.get("command") or "").strip() or str(x.get("local_script_path") or "").strip())
    ]
    if not cleaned:
        raise ValueError("未在导入数据中找到有效的指令条目（需包含 command 字段）")

    with _CONFIG_LOCK:
        if mode == "replace":
            save_config({"preset_scripts": cleaned})
            return cleaned

        cfg = load_config()
        current: list[dict[str, Any]] = list(cfg["preset_scripts"])
        by_id = {p["id"]: i for i, p in enumerate(current)}
        for item in cleaned:
            if item["id"] in by_id:
                current[by_id[item["id"]]] = item
            else:
                by_id[item["id"]] = len(current)
                current.append(item)
        save_config({"preset_scripts": current})
        return current


def resolve_colab_exe(cfg: dict[str, Any] | None = None) -> str | None:
    """按配置路径、~/.local/bin、uv 工具目录及 PATH 顺序自动定位 colab.exe。"""
    cfg = cfg or load_config()
    custom = str(cfg.get("colab_exe") or "").strip()
    if custom and Path(custom).is_file():
        return custom

    candidates = [
        Path.home() / ".local" / "bin" / "colab.exe",
        Path.home() / ".local" / "bin" / "colab",
        Path.home() / "AppData" / "Roaming" / "uv" / "tools" / "google-colab-cli" / "Scripts" / "colab.exe",
        Path.home() / ".local" / "share" / "uv" / "tools" / "google-colab-cli" / "Scripts" / "colab.exe",
        Path.home() / "AppData" / "Roaming" / "Python" / "Scripts" / "colab.exe",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)

    return shutil.which("colab")


def resolve_uv_exe() -> str | None:
    """自动定位 uv 可执行文件。"""
    candidates = [
        Path.home() / ".local" / "bin" / "uv.exe",
        Path.home() / ".cargo" / "bin" / "uv.exe",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    return shutil.which("uv")


def resolve_colab_uv_python() -> str | None:
    """定位 google-colab-cli 工具隔离环境中的 Python 解释器。"""
    candidates: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "uv" / "tools" / "google-colab-cli" / "Scripts" / "python.exe")
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        candidates.append(Path(local_appdata) / "uv" / "tools" / "google-colab-cli" / "Scripts" / "python.exe")

    candidates.extend(
        [
            Path.home() / "AppData" / "Roaming" / "uv" / "tools" / "google-colab-cli" / "Scripts" / "python.exe",
            Path.home() / ".local" / "share" / "uv" / "tools" / "google-colab-cli" / "Scripts" / "python.exe",
            Path.home() / ".local" / "share" / "uv" / "tools" / "google-colab-cli" / "bin" / "python",
        ]
    )
    for p in candidates:
        if p.is_file():
            return str(p)

    uv_exe = resolve_uv_exe()
    if uv_exe:
        try:
            import subprocess

            p = subprocess.run(
                [uv_exe, "tool", "dir"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            tool_dir = (p.stdout or "").strip()
            if tool_dir:
                for sub in ("Scripts/python.exe", "bin/python"):
                    cand = Path(tool_dir) / "google-colab-cli" / sub
                    if cand.is_file():
                        return str(cand)
        except Exception:
            pass
    return None


def build_subprocess_env(cfg: dict[str, Any] | None = None) -> dict[str, str]:
    """构造子进程环境变量：强制 UTF-8 输出，并按配置注入代理同时排除本地回环。"""
    cfg = cfg or load_config()
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["NO_COLOR"] = "1"
    env["RICH_NO_COLOR"] = "1"
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin.lower() not in env.get("PATH", "").lower():
        env["PATH"] = local_bin + os.pathsep + env.get("PATH", "")

    proxy = str(cfg.get("proxy_url") or "").strip()
    if proxy:
        env["http_proxy"] = proxy
        env["https_proxy"] = proxy
        env["HTTP_PROXY"] = proxy
        env["HTTPS_PROXY"] = proxy
        env["no_proxy"] = "localhost,127.0.0.1,::1"
        env["NO_PROXY"] = "localhost,127.0.0.1,::1"
    return env


def resolve_ssh_proxy_bridge() -> Path | None:
    """解析 SSH 兼容桥接脚本路径（同时兼容源码目录与 PyInstaller _MEIPASS 单文件包）。"""
    candidates = [
        RESOURCE_ROOT / "backend" / "ssh_proxy_bridge.py",
        Path(__file__).resolve().with_name("ssh_proxy_bridge.py"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    return None
