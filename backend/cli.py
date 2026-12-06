# -*- coding: utf-8 -*-
"""Colab Station 命令行接口（CLI）：专为 AI Agent 与自动化脚本设计的结构化控制台入口。"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import secrets
import signal
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import colab_bridge, env_setup, safe_exec, settings
from .provisioner import ProvisionTaskManager

DEFAULT_SERVER_URL = "http://127.0.0.1:18765"

SUBCOMMAND_NAMES = {
    "env",
    "overview",
    "accounts",
    "runtimes",
    "exec",
    "metrics",
    "drive",
    "presets",
    "forward",
    "keepalive",
    "serve",
    "schema",
}


def _configure_stdio_utf8() -> None:
    """在 Windows 下尽量启用 UTF-8 输出，避免中文或 JSON 输出乱码。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2), flush=True)


def _extract_server_port(server_url: str) -> int | None:
    try:
        parsed = urlsplit(server_url)
        if parsed.port is not None:
            return int(parsed.port)
        return 443 if parsed.scheme == "https" else 80
    except Exception:
        return None


def _auth_headers(server_url: str) -> dict[str, str]:
    headers = {"X-Colab-Source": "cli"}
    tok = settings.read_runtime_token(_extract_server_port(server_url))
    if tok:
        headers["X-Colab-Token"] = tok
    return headers


def _request_server(
    server_url: str,
    path: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: int = 60,
) -> Any:
    url = server_url.rstrip("/") + path
    data = None
    headers = _auth_headers(server_url)
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
            if isinstance(parsed, dict) and parsed.get("ok") is True:
                return parsed.get("data")
            return parsed
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            err_json = json.loads(detail)
            detail = err_json.get("detail") or detail
        except Exception:
            pass
        raise RuntimeError(f"服务返回错误 ({exc.code}): {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"未能连接到本地 Colab Station 服务 ({server_url})，请先启动桌面端或运行 `colab-station serve`。"
        ) from exc


def _is_server_alive(server_url: str) -> bool:
    url = server_url.rstrip("/") + "/api/settings"
    try:
        req = urllib.request.Request(url, headers=_auth_headers(server_url), method="GET")
        with urllib.request.urlopen(req, timeout=0.8) as resp:
            return resp.status == 200
    except Exception:
        return False


def _should_use_server(args: argparse.Namespace) -> bool:
    return (not getattr(args, "standalone", False)) and _is_server_alive(getattr(args, "server", DEFAULT_SERVER_URL))


def _generate_session_name(hw: str | None) -> str:
    prefix = re.sub(r"[^A-Z0-9_]", "", str(hw or "L4").upper()) or "RT"
    chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    suffix = "".join(random.choice(chars) for _ in range(4))
    return f"{prefix}-{suffix}"


def _cmd_env(args: argparse.Namespace) -> Any:
    return env_setup.inspect_environment(check_update=args.check_update, force=args.force)


def _cmd_overview(args: argparse.Namespace) -> Any:
    env_info = env_setup.inspect_environment(check_update=False, force=args.force)
    runtime_options = colab_bridge.fetch_web_runtime_options(force=args.force)
    if not env_info.get("colab_installed"):
        return {
            "env": env_info,
            "runtime_options": runtime_options,
            "accounts": [],
            "usage": None,
            "runtimes": [],
            "errors": [],
        }

    errors: list[str] = []
    accounts: list[dict[str, Any]] = []
    usage: dict[str, Any] | None = None
    runtimes: list[dict[str, Any]] = []

    try:
        accounts = colab_bridge.list_accounts()
    except Exception as exc:
        errors.append(f"账号列表: {exc}")
    if accounts:
        try:
            usage = colab_bridge.get_usage()
        except Exception as exc:
            errors.append(f"用量查询: {exc}")
        try:
            runtimes = colab_bridge.list_runtimes()
        except Exception as exc:
            errors.append(f"运行时列表: {exc}")

    return {
        "env": env_info,
        "runtime_options": runtime_options,
        "accounts": accounts,
        "usage": usage,
        "runtimes": runtimes,
        "errors": errors,
    }


def _cmd_accounts(args: argparse.Namespace) -> Any:
    if args.accounts_cmd == "list":
        return colab_bridge.list_accounts()
    if args.accounts_cmd == "switch":
        if _should_use_server(args):
            return _request_server(
                args.server,
                "/api/accounts/switch",
                method="POST",
                body={"account_name": args.account_name},
            )
        return colab_bridge.switch_account(args.account_name)
    if args.accounts_cmd == "remove":
        if _should_use_server(args) and not args.no_force:
            return _request_server(
                args.server,
                "/api/accounts/remove",
                method="POST",
                body={"account_name": args.account_name},
            )
        return colab_bridge.remove_account(args.account_name, force=not args.no_force)
    raise ValueError(f"未知账号操作: {args.accounts_cmd}")


def _cmd_runtimes(args: argparse.Namespace) -> Any:
    if args.runtimes_cmd == "list":
        return colab_bridge.list_runtimes()
    if args.runtimes_cmd == "stop":
        if (not args.standalone) and _is_server_alive(args.server):
            return _request_server(
                args.server,
                "/api/runtimes/stop",
                method="POST",
                body={"session_name": args.session_name},
            )
        return colab_bridge.stop_runtime(args.session_name)
    if args.runtimes_cmd == "purge":
        if (not args.standalone) and _is_server_alive(args.server):
            return _request_server(args.server, "/api/runtimes/unassign-all", method="POST")
        return colab_bridge.unassign_all_ghosts()
    if args.runtimes_cmd == "adopt":
        target_name = (args.name or "").strip() or _generate_session_name(args.gpu or "RT")
        if (not args.standalone) and _is_server_alive(args.server):
            return _request_server(
                args.server,
                "/api/runtimes/adopt",
                method="POST",
                body={
                    "session_name": target_name,
                    "endpoint": args.endpoint,
                    "gpu": args.gpu,
                },
            )
        return colab_bridge.adopt_runtime(
            session_name=target_name,
            endpoint=args.endpoint,
            gpu=args.gpu,
        )
    if args.runtimes_cmd == "create":
        tpu = args.tpu
        gpu = args.gpu
        if gpu and gpu.upper() in ("V28", "V5E1", "V6E1") and not tpu:
            tpu = gpu.upper()
            gpu = None
        session_name = (args.name or "").strip() or _generate_session_name(tpu or gpu or "CPU")
        use_server = (not args.standalone) and _is_server_alive(args.server)
        if use_server:
            payload = {
                "session_name": session_name,
                "gpu": gpu,
                "high_mem": args.high_mem,
                "tpu": tpu,
                "runtime_type": args.runtime_type,
                "runtime_version": args.runtime_version,
                "max_retries": args.retries,
                "retry_delay_sec": args.retry_delay,
                "mismatch_action": args.mismatch,
                "min_vram_gb": args.min_vram,
                "avoid_40g": args.avoid_40g,
                "auto_mount_drive": args.mount_drive,
                "notify_on_success": not args.no_notify,
            }
            snap = _request_server(args.server, "/api/runtimes/create", method="POST", body=payload)
            if args.no_wait:
                return snap
            task_id = str((snap or {}).get("task_id") or "").strip()
            if not task_id:
                raise RuntimeError("服务端未返回有效的申请任务 ID (task_id)")
            status_path = f"/api/runtimes/provision-status?task_id={task_id}"
            wait_limit = max(10, int(getattr(args, "wait_timeout", 1800) or 1800))
            wait_deadline = time.monotonic() + wait_limit
            while True:
                cur = _request_server(args.server, status_path, method="GET")
                if not cur.get("running"):
                    if cur.get("status") == "success":
                        return cur
                    raise RuntimeError(cur.get("error") or f"运行时申请结束 ({cur.get('status')})")
                if time.monotonic() >= wait_deadline:
                    raise TimeoutError(f"等待运行时申请超过 {wait_limit}s 超时 (task_id={task_id})")
                time.sleep(1.0)

        if args.no_wait:
            raise RuntimeError("独立 CLI 模式 (--standalone) 下不支持 --no-wait（进程退出将中止后台申请），请先启动本地服务或移除 --no-wait。")

        mgr = ProvisionTaskManager()
        snap = mgr.start(
            session_name=session_name,
            gpu=gpu,
            high_mem=args.high_mem,
            tpu=tpu,
            runtime_type=args.runtime_type,
            runtime_version=args.runtime_version,
            max_retries=args.retries,
            retry_delay_sec=args.retry_delay,
            mismatch_action=args.mismatch,
            min_vram_gb=args.min_vram,
            avoid_40g=args.avoid_40g,
            auto_mount_drive=args.mount_drive,
            notify_on_success=args.notify,
        )
        if args.no_wait:
            return snap

        task_id = snap.get("task_id") or None
        wait_limit = max(10, int(getattr(args, "wait_timeout", 1800) or 1800))
        wait_deadline = time.monotonic() + wait_limit
        while True:
            cur = mgr.snapshot(task_id)
            if not cur.get("running"):
                if cur.get("status") == "success":
                    return cur
                raise RuntimeError(cur.get("error") or f"运行时申请结束 ({cur.get('status')})")
            if time.monotonic() >= wait_deadline:
                mgr.cancel(task_id)
                raise TimeoutError(f"等待运行时申请超过 {wait_limit}s 超时")
            time.sleep(1.0)
    if args.runtimes_cmd == "tasks":
        if _should_use_server(args):
            snap = _request_server(args.server, "/api/runtimes/provision-status", method="GET")
            return snap.get("tasks") or []
        return []
    if args.runtimes_cmd == "cancel":
        if _should_use_server(args):
            body = {"task_id": args.task_id} if args.task_id else {}
            return _request_server(args.server, "/api/runtimes/provision-cancel", method="POST", body=body)
        raise RuntimeError("未检测到运行中的本地 Colab Station 服务。")
    raise ValueError(f"未知运行时操作: {args.runtimes_cmd}")


def _read_text_auto(path: Path) -> str:
    """读取本地脚本文件：优先 UTF-8 (含 BOM)，失败时兼容中文 Windows GB18030/GBK。"""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _cmd_exec(args: argparse.Namespace) -> Any:
    if args.file:
        code_path = Path(args.file)
        if not code_path.is_file():
            raise FileNotFoundError(f"脚本文件不存在: {args.file}")
        code = _read_text_auto(code_path)
        lang = args.lang or ("python" if code_path.suffix.lower() == ".py" else "bash")
    elif args.command is not None:
        code = args.command
        lang = args.lang or "bash"
    else:
        raise ValueError("必须通过 -c/--command 或 -f/--file 提供要执行的指令或脚本")

    if _should_use_server(args):
        res = _request_server(
            args.server,
            "/api/exec",
            method="POST",
            body={
                "session_name": args.session_name,
                "code": code,
                "language": lang,
                "timeout": args.timeout,
                "retries": args.retries,
            },
            timeout=max(30, args.timeout * max(1, args.retries) + 15),
        )
    else:
        res = safe_exec.exec_safe(
            session_name=args.session_name,
            code=code,
            language=lang,
            timeout=args.timeout,
            retries=args.retries,
        )
    if not res.get("ok") and not args.allow_nonzero:
        raise RuntimeError(res.get("stderr") or f"远端执行失败 (rc={res.get('returncode')})")
    return res


def _cmd_metrics(args: argparse.Namespace) -> Any:
    if _should_use_server(args):
        return _request_server(
            args.server,
            "/api/runtimes/metrics",
            method="POST",
            body={"session_name": args.session_name},
            timeout=30,
        )
    return safe_exec.collect_runtime_metrics(args.session_name)


def _cmd_drive(args: argparse.Namespace) -> Any:
    if args.drive_cmd == "status":
        if _should_use_server(args):
            return _request_server(
                args.server,
                "/api/runtimes/drive-status",
                method="POST",
                body={"session_name": args.session_name},
                timeout=35,
            )
        return colab_bridge.drive_status(args.session_name)
    if args.drive_cmd == "mount":
        if _should_use_server(args):
            return _request_server(
                args.server,
                "/api/runtimes/mount-drive",
                method="POST",
                body={"session_name": args.session_name},
                timeout=75,
            )
        return colab_bridge.mount_drive(args.session_name)
    if args.drive_cmd == "unmount":
        if _should_use_server(args):
            return _request_server(
                args.server,
                "/api/runtimes/unmount-drive",
                method="POST",
                body={"session_name": args.session_name},
                timeout=60,
            )
        return colab_bridge.unmount_drive(args.session_name)
    raise ValueError(f"未知云盘操作: {args.drive_cmd}")


def _cmd_presets(args: argparse.Namespace) -> Any:
    cfg = settings.load_config()
    presets = cfg.get("preset_scripts") or []
    if args.presets_cmd == "list":
        return presets
    if args.presets_cmd == "run":
        target = args.preset.strip()
        chosen = next(
            (p for p in presets if p.get("id") == target or p.get("name") == target),
            None,
        )
        if not chosen:
            raise ValueError(f"未找到预设指令: {target}")
        code = chosen.get("command") or ""
        lang = chosen.get("language") or "bash"
        if chosen.get("mount_drive_first"):
            if _should_use_server(args):
                _request_server(
                    args.server,
                    "/api/runtimes/mount-drive",
                    method="POST",
                    body={"session_name": args.session_name},
                    timeout=75,
                )
            else:
                colab_bridge.mount_drive(args.session_name)
        if _should_use_server(args):
            return _request_server(
                args.server,
                "/api/exec",
                method="POST",
                body={
                    "session_name": args.session_name,
                    "code": code,
                    "language": lang,
                    "timeout": args.timeout,
                    "retries": args.retries,
                },
                timeout=max(30, args.timeout * max(1, args.retries) + 15),
            )
        return safe_exec.exec_safe(
            session_name=args.session_name,
            code=code,
            language=lang,
            timeout=args.timeout,
            retries=args.retries,
        )
    raise ValueError(f"未知预设指令操作: {args.presets_cmd}")


def _cmd_forward(args: argparse.Namespace) -> Any:
    if args.forward_cmd == "start" and args.foreground:
        from .tunnel_manager import TunnelManager

        tm = TunnelManager()
        info = tm.start_forward(args.session_name, args.remote_port, args.local_port)
        if args.json:
            _print_json({"ok": True, "data": {**info, "foreground": True}})
        else:
            print(f"端口转发运行中: {info['local_url']} -> {args.session_name}:{args.remote_port} (按 Ctrl+C 停止)", flush=True)
        stop_flag = False

        def _handle_sig(_signum, _frame):
            nonlocal stop_flag
            stop_flag = True

        signal.signal(signal.SIGINT, _handle_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sig)
        try:
            while not stop_flag:
                time.sleep(0.5)
        finally:
            # Colab 单实例仅允许一条 SSH 连接，退出时必须连同共享 mux 网关一起释放避免下次 429
            tm.stop_all()
        return None

    if args.forward_cmd == "list":
        return _request_server(args.server, "/api/forwards", method="GET")
    if args.forward_cmd == "start":
        body: dict[str, Any] = {
            "session_name": args.session_name,
            "remote_port": args.remote_port,
        }
        if args.local_port is not None:
            body["local_port"] = args.local_port
        return _request_server(
            args.server,
            "/api/forwards/start",
            method="POST",
            body=body,
        )
    if args.forward_cmd == "stop":
        return _request_server(
            args.server,
            "/api/forwards/stop",
            method="POST",
            body={"local_port": args.local_port},
        )
    raise ValueError(f"未知端口转发操作: {args.forward_cmd}")


def _cmd_keepalive(args: argparse.Namespace) -> Any:
    if args.keepalive_cmd == "status":
        ov = _request_server(args.server, "/api/overview", method="GET")
        return ov.get("keepalives", {}) if isinstance(ov, dict) else ov
    if args.keepalive_cmd == "start":
        body: dict[str, Any] = {"session_name": args.session_name}
        if args.interval is not None:
            body["interval_sec"] = args.interval
        return _request_server(args.server, "/api/keepalive/start", method="POST", body=body)
    if args.keepalive_cmd == "stop":
        return _request_server(
            args.server,
            "/api/keepalive/stop",
            method="POST",
            body={"session_name": args.session_name},
        )
    raise ValueError(f"未知心跳保活操作: {args.keepalive_cmd}")


def _cmd_serve(args: argparse.Namespace) -> Any:
    import uvicorn
    from .keepalive import keepalive_manager
    from .server import app, configure_runtime_security
    from .tunnel_manager import tunnel_manager

    api_token = secrets.token_urlsafe(32)
    is_loopback = str(args.host or "").strip().lower() in ("127.0.0.1", "localhost", "::1")
    if not is_loopback:
        print(
            f"[安全警告] 正在监听非回环地址 {args.host}:{args.port}，已强制启用随机 X-Colab-Token 鉴权。",
            file=sys.stderr,
            flush=True,
        )
    configure_runtime_security(port=args.port if is_loopback else None, api_token=api_token)
    settings.write_runtime_token(api_token, args.port)

    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    finally:
        keepalive_manager.stop_all()
        tunnel_manager.stop_all()
        safe_exec.close_all_kernels()
    return None


def _cmd_schema(_args: argparse.Namespace) -> dict[str, Any]:
    return {
        "name": "colab-station",
        "description": "Colab Station 自动化 CLI，所有命令支持 --json 输出结构化结果 {ok, data/error}",
        "commands": [
            {"cmd": "colab-station env --json", "desc": "检查本地 colab-cli、uv、OpenSSH、密钥与账号状态"},
            {"cmd": "colab-station overview --json", "desc": "获取账号配额、可用 GPU/TPU、运行时与转发全量状态"},
            {"cmd": "colab-station accounts list --json", "desc": "列出所有已配置 Google 账号"},
            {"cmd": "colab-station accounts switch <name> --json", "desc": "切换当前活跃 Google 账号"},
            {"cmd": "colab-station accounts remove <name> --json", "desc": "删除指定账号配置"},
            {"cmd": "colab-station runtimes list --json", "desc": "列出所有活跃 Colab 运行时实例"},
            {
                "cmd": "colab-station runtimes create --gpu L4 [--name L4-XXXX] [--high-mem] [--runtime-type python3] [--avoid-40g] [--mount-drive] [--retries 3] --json",
                "desc": "申请并校验创建运行时（默认等待至分配成功）",
            },
            {"cmd": "colab-station runtimes adopt --name <session> [--endpoint <ep>] [--gpu <hw>] --json", "desc": "接管外部未命名运行时"},
            {"cmd": "colab-station runtimes stop <session> --json", "desc": "停止并销毁指定已纳管实例"},
            {"cmd": "colab-station runtimes purge --json", "desc": "销毁当前账号所有实例（含外部/幽灵实例）"},
            {"cmd": "colab-station exec <session> -c <command> [--lang bash|python] [--timeout 35] --json", "desc": "在远端安全执行 Bash/Python 并捕获输出与隧道 URL"},
            {"cmd": "colab-station metrics <session> --json", "desc": "实时采集远端 CPU、GPU、显存、内存与硬盘占用"},
            {"cmd": "colab-station drive <status|mount|unmount> <session> --json", "desc": "查询或静默挂载/卸载 Google Drive"},
            {"cmd": "colab-station presets <list|run> ...", "desc": "查看或直接执行内置/自定义一键指令"},
            {"cmd": "colab-station forward <list|start|stop> ...", "desc": "管理本地 SSH 端口转发（支持 --foreground 独立运行）"},
            {"cmd": "colab-station keepalive <status|start|stop> ...", "desc": "管理后端服务防休眠心跳"},
            {"cmd": "colab-station serve [--port 18765]", "desc": "以无 GUI 纯后端服务模式启动本地 API 守护进程"},
        ],
    }


def _format_human(cmd: str, data: Any) -> str:
    if isinstance(data, dict) and cmd == "metrics":
        cpu = data.get("cpu") or {}
        mem = data.get("memory") or {}
        disk = data.get("disk") or {}
        gpu = data.get("gpu") or {}
        lines = [
            f"[{data.get('session_name')}] 采集耗时 {data.get('elapsed_sec')}s",
            f"  CPU : {cpu.get('percent')}% ({cpu.get('cores')} vCPU, 负载 {cpu.get('load_1m')})",
            f"  内存: {mem.get('percent')}% ({mem.get('used_gb')} / {mem.get('total_gb')} GB)",
        ]
        if gpu.get("available") and gpu.get("items"):
            for i, g in enumerate(gpu["items"]):
                lines.append(
                    f"  GPU{i}: {g.get('util_pct')}% · {g.get('name')} · 显存 {g.get('mem_used_mb')}/{g.get('mem_total_mb')} MB ({g.get('mem_pct')}%)"
                )
        else:
            lines.append("  GPU : 无独立 GPU")
        lines.append(
            f"  硬盘: {disk.get('percent')}% ({disk.get('used_gb')} / {disk.get('total_gb')} GB, 余 {disk.get('free_gb')} GB @ {disk.get('mount')})"
        )
        return "\n".join(lines)

    if isinstance(data, dict) and cmd == "exec":
        out = (data.get("stdout") or "").rstrip()
        err = (data.get("stderr") or "").rstrip()
        parts = []
        if out:
            parts.append(out)
        if err:
            parts.append(f"[STDERR]\n{err}")
        if data.get("detected_tunnel_url"):
            parts.append(f"[Tunnel URL] {data['detected_tunnel_url']}")
        if not parts:
            parts.append(f"(执行完成，耗时 {data.get('elapsed_sec')}s)")
        return "\n".join(parts)

    return json.dumps(data, ensure_ascii=False, indent=2)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-j", "--json", action="store_true", default=argparse.SUPPRESS, help="以结构化 JSON 格式输出结果（推荐 Agent 调用）")
    common.add_argument("--server", default=argparse.SUPPRESS, help=f"优先联动的本地服务地址（默认 {DEFAULT_SERVER_URL}）")
    common.add_argument("--standalone", action="store_true", default=argparse.SUPPRESS, help="强制跳过本地服务直接在 CLI 进程内执行")

    parser = argparse.ArgumentParser(
        prog="colab-station",
        description="Colab Station 命令行接口 — 为 AI Agent 与自动化脚本提供的 Google Colab 控制工具",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="cmd", metavar="<子命令>")

    # env
    p_env = sub.add_parser("env", parents=[common], help="检测本地 CLI、uv、OpenSSH 与账号配置状态")
    p_env.add_argument("--force", action="store_true", help="跳过缓存强制重新扫描")
    p_env.add_argument("--check-update", action="store_true", help="同时联网检查 google-colab-cli 更新")

    # overview
    p_ov = sub.add_parser("overview", parents=[common], help="获取账号、配额、可用硬件、运行时与转发全量状态")
    p_ov.add_argument("--force", action="store_true", help="强制刷新本地与网页端元数据缓存")

    # accounts
    p_acc = sub.add_parser("accounts", parents=[common], help="管理多个 Google 账号")
    acc_sub = p_acc.add_subparsers(dest="accounts_cmd", required=True)
    acc_sub.add_parser("list", parents=[common], help="列出已配置账号")
    p_acc_sw = acc_sub.add_parser("switch", parents=[common], help="切换活跃账号")
    p_acc_sw.add_argument("account_name", help="目标账号名称")
    p_acc_rm = acc_sub.add_parser("remove", parents=[common], help="删除账号配置")
    p_acc_rm.add_argument("account_name", help="目标账号名称")
    p_acc_rm.add_argument("--no-force", action="store_true", help="不附加 --force 强制参数")

    # runtimes
    p_rt = sub.add_parser("runtimes", parents=[common], help="管理 Colab 运行时实例")
    rt_sub = p_rt.add_subparsers(dest="runtimes_cmd", required=True)
    rt_sub.add_parser("list", parents=[common], help="列出活跃运行时")
    p_rt_create = rt_sub.add_parser("create", parents=[common], help="创建并校验运行时")
    p_rt_create.add_argument("--name", default="", help="会话名称（默认按硬件自动生成如 L4-XXXX）")
    p_rt_create.add_argument("--gpu", default="L4", help="目标加速器：CPU, T4, L4, A100, H100, G4 等（默认 L4）")
    p_rt_create.add_argument("--tpu", default=None, help="目标 TPU 型号（如 V28, V5E1, V6E1）")
    p_rt_create.add_argument("--high-mem", action="store_true", help="申请高内存机型 (High-RAM)")
    p_rt_create.add_argument("--runtime-type", default="python3", choices=["python3", "ir", "julia"], help="运行时语言类型")
    p_rt_create.add_argument("--runtime-version", default="", help="运行时版本号（留空为最新）")
    p_rt_create.add_argument("--retries", type=int, default=3, help="最大重试次数（默认 3）")
    p_rt_create.add_argument("--retry-delay", type=int, default=5, help="重试间隔秒数（默认 5）")
    p_rt_create.add_argument("--mismatch", default="release_and_retry", choices=["release_and_retry", "accept"], help="分配到非目标硬件时的动作")
    p_rt_create.add_argument("--min-vram", type=int, default=0, help="最低显存要求（GB）")
    p_rt_create.add_argument("--avoid-40g", action="store_true", help="不要 40G 显存版本（用于 A100）")
    p_rt_create.add_argument("--mount-drive", action="store_true", help="创建成功后自动挂载 Google Drive")
    p_rt_create.add_argument("--notify", action="store_true", help="独立 CLI 模式下分配成功时发送系统通知")
    p_rt_create.add_argument("--no-notify", action="store_true", help="联动桌面服务时禁用系统弹窗通知")
    p_rt_create.add_argument("--no-wait", action="store_true", help="异步提交后立即返回（默认等待分配完成）")
    p_rt_create.add_argument("--wait-timeout", type=int, default=1800, help="等待分配完成的最长秒数（默认 1800）")

    p_rt_adopt = rt_sub.add_parser("adopt", parents=[common], help="接管网页端或外部创建的未命名实例")
    p_rt_adopt.add_argument("--name", default="", help="接管后的会话名称（留空则自动生成）")
    p_rt_adopt.add_argument("--endpoint", default=None, help="目标实例 endpoint")
    p_rt_adopt.add_argument("--gpu", default=None, help="目标硬件名称（辅助匹配与命名）")

    p_rt_stop = rt_sub.add_parser("stop", parents=[common], help="销毁指定命名运行时")
    p_rt_stop.add_argument("session_name", help="目标会话名称")

    rt_sub.add_parser("purge", parents=[common], help="销毁当前账号所有实例（含外部实例）")
    rt_sub.add_parser("tasks", parents=[common], help="列出本地服务中并行的运行时申请任务")
    p_rt_cancel = rt_sub.add_parser("cancel", parents=[common], help="取消本地服务中正在申请的任务")
    p_rt_cancel.add_argument("task_id", nargs="?", default=None, help="可选，指定要取消的 task_id")

    # exec
    p_exec = sub.add_parser("exec", parents=[common], help="安全执行远端 Bash 或 Python（带超时保护）")
    p_exec.add_argument("session_name", help="目标已纳管会话名称")
    p_exec.add_argument("-c", "--command", default=None, help="要执行的 Bash 命令或 Python 代码")
    p_exec.add_argument("-f", "--file", default=None, help="要上传执行的本地脚本文件路径")
    p_exec.add_argument("--lang", choices=["bash", "python"], default=None, help="执行语言类型")
    p_exec.add_argument("--timeout", type=int, default=35, help="超时时间秒数（默认 35）")
    p_exec.add_argument("--retries", type=int, default=3, help="重试次数（默认 3）")
    p_exec.add_argument("--allow-nonzero", action="store_true", help="即使远端返回非 0 也正常输出 JSON 结果")

    # metrics
    p_met = sub.add_parser("metrics", parents=[common], help="采集目标运行时的 CPU、GPU、内存与硬盘占用")
    p_met.add_argument("session_name", help="目标已纳管会话名称")

    # drive
    p_drv = sub.add_parser("drive", parents=[common], help="Google Drive 挂载管理")
    drv_sub = p_drv.add_subparsers(dest="drive_cmd", required=True)
    for act, h in (("status", "查询挂载状态"), ("mount", "静默挂载云盘"), ("unmount", "卸载云盘")):
        p_d = drv_sub.add_parser(act, parents=[common], help=h)
        p_d.add_argument("session_name", help="目标会话名称")

    # presets
    p_pre = sub.add_parser("presets", parents=[common], help="查看或执行一键指令库")
    pre_sub = p_pre.add_subparsers(dest="presets_cmd", required=True)
    pre_sub.add_parser("list", parents=[common], help="列出所有预设一键指令")
    p_pre_run = pre_sub.add_parser("run", parents=[common], help="在指定运行时执行一条预设指令")
    p_pre_run.add_argument("preset", help="预设指令 ID 或名称")
    p_pre_run.add_argument("session_name", help="目标会话名称")
    p_pre_run.add_argument("--timeout", type=int, default=35, help="超时秒数")
    p_pre_run.add_argument("--retries", type=int, default=3, help="重试次数")

    # forward
    p_fw = sub.add_parser("forward", parents=[common], help="管理原生 SSH 本地端口转发")
    fw_sub = p_fw.add_subparsers(dest="forward_cmd", required=True)
    fw_sub.add_parser("list", parents=[common], help="列出活跃本地端口转发")
    p_fw_st = fw_sub.add_parser("start", parents=[common], help="开启本地端口转发")
    p_fw_st.add_argument("session_name", help="目标会话名称")
    p_fw_st.add_argument("remote_port", type=int, help="远端端口（如 8188）")
    p_fw_st.add_argument("local_port", type=int, nargs="?", default=None, help="本机端口（留空自动分配）")
    p_fw_st.add_argument("--foreground", action="store_true", help="在前台直接保持隧道运行（不依赖后台服务）")
    p_fw_sp = fw_sub.add_parser("stop", parents=[common], help="停止端口转发")
    p_fw_sp.add_argument("local_port", type=int, help="要停止的本机端口")

    # keepalive
    p_ka = sub.add_parser("keepalive", parents=[common], help="管理运行中的本地服务防休眠心跳")
    ka_sub = p_ka.add_subparsers(dest="keepalive_cmd", required=True)
    ka_sub.add_parser("status", parents=[common], help="查看心跳任务状态")
    p_ka_on = ka_sub.add_parser("start", parents=[common], help="开启防休眠心跳")
    p_ka_on.add_argument("session_name", help="目标会话名称")
    p_ka_on.add_argument("--interval", type=int, default=None, help="心跳间隔秒数")
    p_ka_off = ka_sub.add_parser("stop", parents=[common], help="停止防休眠心跳")
    p_ka_off.add_argument("session_name", help="目标会话名称")

    # serve
    p_srv = sub.add_parser("serve", parents=[common], help="以无 GUI 纯后端 API 模式运行本地服务")
    p_srv.add_argument("--host", default="127.0.0.1", help="监听主机（默认 127.0.0.1）")
    p_srv.add_argument("--port", type=int, default=18765, help="监听端口（默认 18765）")

    # schema
    sub.add_parser("schema", parents=[common], help="输出所有 CLI 命令与用途摘要（供 Agent 检索）")

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio_utf8()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(raw_argv)
    as_json = bool(getattr(args, "json", False))
    args.json = as_json
    args.server = getattr(args, "server", DEFAULT_SERVER_URL)
    args.standalone = bool(getattr(args, "standalone", False))

    if not args.cmd:
        if as_json:
            _print_json({"ok": True, "data": _cmd_schema(args)})
            return 0
        parser.print_help()
        return 0

    dispatch = {
        "env": _cmd_env,
        "overview": _cmd_overview,
        "accounts": _cmd_accounts,
        "runtimes": _cmd_runtimes,
        "exec": _cmd_exec,
        "metrics": _cmd_metrics,
        "drive": _cmd_drive,
        "presets": _cmd_presets,
        "forward": _cmd_forward,
        "keepalive": _cmd_keepalive,
        "serve": _cmd_serve,
        "schema": _cmd_schema,
    }

    try:
        fn = dispatch[args.cmd]
        data = fn(args)
        if data is not None:
            if as_json:
                _print_json({"ok": True, "data": data})
            else:
                print(_format_human(args.cmd, data), flush=True)
        return 0
    except KeyboardInterrupt:
        if as_json:
            _print_json({"ok": False, "error": "操作被用户中断"})
        else:
            print("已取消操作。", file=sys.stderr)
        return 130
    except Exception as exc:
        if as_json:
            _print_json({"ok": False, "error": str(exc)})
        else:
            print(f"[错误] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
