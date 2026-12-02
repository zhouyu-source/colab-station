#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Colab Station 桌面端主入口：启动本地 FastAPI 服务 + Windows WebView2 窗口。"""

from __future__ import annotations

import argparse
import ctypes
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
LOG_FILE = APP_DIR / "app.log"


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

from backend.keepalive import keepalive_manager
from backend.server import app
from backend.settings import load_config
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


def _wait_server_ready(url: str, timeout: float = 12.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{url}/api/settings", timeout=1.5) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.2)
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Colab Station 桌面端管理工具")
    parser.add_argument("--port", type=int, default=18765, help="本地服务端口（默认 18765）")
    parser.add_argument("--web-only", action="store_true", help="仅启动本地服务并在浏览器打开（不创建桌面窗口）")
    args = parser.parse_args()

    port = _pick_port(args.port)
    url = f"http://127.0.0.1:{port}"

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

    if not _wait_server_ready(url, timeout=12.0):
        detail = server_err[0] if server_err else f"本地服务未能启动: {url}"
        raise RuntimeError(detail)

    try:
        if args.web_only:
            print(f"[Colab Station] Web 模式已就绪: {url}", flush=True)
            webbrowser.open(url)
            while t.is_alive():
                time.sleep(0.5)
        else:
            import webview
            from PIL import Image, ImageDraw
            import pystray

            def _build_tray_icon_image():
                img = Image.new("RGBA", (64, 64), (9, 105, 218, 255))
                draw = ImageDraw.Draw(img)
                draw.rounded_rectangle((2, 2, 61, 61), radius=14, fill=(9, 105, 218, 255))
                draw.polygon([(35, 10), (17, 36), (31, 36), (27, 54), (47, 27), (33, 27)], fill=(255, 255, 255, 255))
                return img

            bg = "#f6f8fa" if load_config().get("theme", "light") == "light" else "#0d1117"
            win = webview.create_window(
                title="Colab Station · 桌面端 Colab 管理中控台",
                url=url,
                width=1280,
                height=840,
                min_size=(980, 660),
                background_color=bg,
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
                        icon = pystray.Icon("ColabStation", _build_tray_icon_image(), "Colab Station", menu=menu)
                        tray_state["icon"] = icon
                        threading.Thread(target=icon.run, daemon=True).start()
                try:
                    win.hide()
                except Exception:
                    pass

            def _on_closing() -> bool:
                if tray_state.get("force_exit"):
                    return True
                action = load_config().get("close_action", "ask")
                if action == "tray":
                    _minimize_to_tray()
                    return False
                if action == "exit":
                    return True
                # MB_YESNOCANCEL (0x3) | MB_ICONQUESTION (0x20) | MB_SYSTEMMODAL (0x1000) | MB_TOPMOST (0x40000)
                choice = ctypes.windll.user32.MessageBoxW(
                    0,
                    "选择「是」：最小化到系统托盘后台运行（保留保活心跳与端口转发）\n"
                    "选择「否」：彻底退出程序\n"
                    "选择「取消」：返回窗口\n\n"
                    "可在「账号与设置」中修改默认关闭行为。",
                    "关闭 Colab Station",
                    0x00041023,
                )
                if choice == 6:  # IDYES -> 最小化到托盘
                    _minimize_to_tray()
                    return False
                if choice == 7:  # IDNO -> 退出
                    return True
                return False  # IDCANCEL -> 留在本窗口

            win.events.closing += _on_closing
            try:
                webview.start(gui="edgechromium")
            finally:
                _stop_tray()
    finally:
        keepalive_manager.stop_all()
        tunnel_manager.stop_all()
        server.should_exit = True


if __name__ == "__main__":
    try:
        main()
    except Exception:
        err_text = traceback.format_exc()
        try:
            LOG_FILE.write_text(err_text, encoding="utf-8")
        except Exception:
            pass
        _show_error_box("Colab Station 启动失败", f"启动发生错误，详情已写入 {LOG_FILE}:\n\n{err_text[:1200]}")
        sys.exit(1)
