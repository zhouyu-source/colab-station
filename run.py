#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Colab Station 桌面端主入口：启动本地 FastAPI 服务 + Windows WebView2 窗口。"""

from __future__ import annotations

import argparse
import ctypes
import os
import secrets
import socket
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path

def _resolve_log_file() -> Path:
    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    candidate = base / "app.log"
    try:
        with open(candidate, "a", encoding="utf-8"):
            pass
        return candidate
    except OSError:
        fallback_dir = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "ColabStation"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        return fallback_dir / "app.log"


LOG_FILE = _resolve_log_file()


def _ensure_stdio() -> None:
    """在 pythonw.exe 无控制台环境下重定向 stdout/stderr 到 app.log，避免 uvicorn 等库调用 isatty() 崩溃。"""
    if sys.stdout is None or sys.stderr is None:
        log_fp = open(LOG_FILE, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_fp
        if sys.stderr is None:
            sys.stderr = log_fp


def _show_error_box(title: str, message: str) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(0, message, title, 0x10)
    except Exception:
        pass


_ensure_stdio()

import uvicorn

from backend.app_icon import build_lightning_icon_image, ensure_app_icons
from backend.keepalive import keepalive_manager
from backend.safe_exec import close_all_kernels
from backend.server import app, configure_runtime_security, set_window_action_handler
from backend.settings import load_config, write_runtime_token
from backend.tunnel_manager import tunnel_manager


def _pick_port(preferred: int = 18765) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    return 18765


def _wait_server_ready(url: str, api_token: str | None = None, timeout: float = 12.0) -> bool:
    deadline = time.time() + timeout
    headers = {"X-Colab-Token": api_token} if api_token else {}
    while time.time() < deadline:
        try:
            req = urllib.request.Request(f"{url}/api/settings", headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=1.5) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.2)
    return False


def main() -> None:
    # 若直接传入 `cli` 或任一 CLI 子命令（例如 python run.py runtimes list --json），透传至命令行接口
    if len(sys.argv) > 1:
        from backend.cli import SUBCOMMAND_NAMES, main as cli_main

        first = sys.argv[1]
        if first == "cli":
            raise SystemExit(cli_main(sys.argv[2:]))
        if first in SUBCOMMAND_NAMES:
            raise SystemExit(cli_main(sys.argv[1:]))

    parser = argparse.ArgumentParser(description="Colab Station 桌面端管理工具")
    parser.add_argument("--port", type=int, default=18765, help="本地服务端口（默认 18765）")
    parser.add_argument("--web-only", action="store_true", help="仅启动本地服务并在浏览器打开（不创建桌面窗口）")
    parser.add_argument("--headless", action="store_true", help="仅启动本地 API 服务（不创建桌面窗口也不打开浏览器）")
    args = parser.parse_args()

    port = _pick_port(args.port)
    url = f"http://127.0.0.1:{port}"
    api_token = secrets.token_urlsafe(32)
    configure_runtime_security(port=port, api_token=api_token)
    write_runtime_token(api_token, port)

    # log_config=None 彻底避免 pythonw.exe 下 uvicorn 默认日志配置触发 isatty() 异常
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, access_log=False)
    server = uvicorn.Server(config)
    server_err: list[str] = []

    def _run_server() -> None:
        try:
            server.run()
        except Exception:
            server_err.append(traceback.format_exc())

    t = threading.Thread(target=_run_server, daemon=True)
    t.start()

    if not _wait_server_ready(url, api_token=api_token, timeout=12.0):
        detail = server_err[0] if server_err else f"本地服务未能启动: {url}"
        raise RuntimeError(detail)

    try:
        if args.web_only or args.headless:
            print(f"[Colab Station] {'无头' if args.headless else 'Web'} 模式已就绪: {url}", flush=True)
            if args.web_only:
                webbrowser.open(url)
            while t.is_alive():
                time.sleep(0.5)
        else:
            import webview
            import pystray

            ico_path, _ = ensure_app_icons()
            tray_img = build_lightning_icon_image(64)

            bg = "#f4f6fa" if load_config().get("theme", "light") == "light" else "#0b0f17"
            win = webview.create_window(
                title="Colab Station · 桌面端 Colab 管理中控台",
                url=url,
                width=1280,
                height=840,
                min_size=(980, 660),
                background_color=bg,
                text_select=True,
            )

            tray_lock = threading.Lock()
            tray_state = {"icon": None, "force_exit": False}

            def _stop_tray() -> None:
                with tray_lock:
                    icon = tray_state.get("icon")
                    tray_state["icon"] = None
                if icon is not None:
                    try:
                        icon.stop()
                    except Exception:
                        pass

            def _restore_window(icon=None, item=None) -> None:
                _stop_tray()
                try:
                    win.show()
                    win.restore()
                except Exception:
                    pass

            def _exit_from_tray(icon=None, item=None) -> None:
                with tray_lock:
                    tray_state["force_exit"] = True
                _stop_tray()
                try:
                    win.destroy()
                except Exception:
                    pass

            def _minimize_to_tray() -> None:
                with tray_lock:
                    if tray_state.get("icon") is None:
                        menu = pystray.Menu(
                            pystray.MenuItem("打开 Colab Station", _restore_window, default=True),
                            pystray.MenuItem("退出程序", _exit_from_tray),
                        )
                        icon = pystray.Icon("ColabStation", tray_img, "Colab Station", menu=menu)
                        tray_state["icon"] = icon
                        threading.Thread(target=icon.run, daemon=True).start()
                try:
                    win.hide()
                except Exception:
                    pass

            def _handle_window_action(action: str) -> None:
                if action == "tray":
                    _minimize_to_tray()
                elif action == "exit":
                    _exit_from_tray()

            set_window_action_handler(_handle_window_action)

            def _on_closing() -> bool:
                with tray_lock:
                    force_exit = bool(tray_state.get("force_exit"))
                if force_exit:
                    return True
                action = load_config().get("close_action", "ask")
                if action == "tray":
                    _minimize_to_tray()
                    return False
                if action == "exit":
                    return True
                # 在后台线程触发应用内关闭弹窗，避免阻塞 WinForms closing 钩子
                def _prompt_in_app() -> None:
                    try:
                        win.evaluate_js("window.openCloseConfirmModal && window.openCloseConfirmModal()")
                    except Exception:
                        pass

                threading.Thread(target=_prompt_in_app, daemon=True).start()
                return False

            win.events.closing += _on_closing
            try:
                webview.start(gui="edgechromium", icon=str(ico_path))
            finally:
                set_window_action_handler(None)
                _stop_tray()
    finally:
        keepalive_manager.stop_all()
        tunnel_manager.stop_all()
        close_all_kernels()
        server.should_exit = True


if __name__ == "__main__":
    try:
        main()
    except Exception:
        err_text = traceback.format_exc()
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as fp:
                fp.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] 启动异常:\n{err_text}\n")
        except Exception:
            pass
        _show_error_box("Colab Station 启动失败", f"启动发生错误，详情已写入 {LOG_FILE}:\n\n{err_text[:1200]}")
        sys.exit(1)
