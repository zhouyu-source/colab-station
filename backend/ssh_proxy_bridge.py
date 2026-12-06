# -*- coding: utf-8 -*-
"""Colab CLI SSH 兼容桥接入口：修复 google-colab-cli 0.8.0 握手携带 Origin 导致 403 的问题。"""

from __future__ import annotations

import functools
import os
import shlex
import subprocess
import sys
from pathlib import Path


def install_ssh_compat_patches() -> None:
    """为 google-colab-cli 注入兼容补丁：

    1. 针对 `/colab/ssh` WebSocket 升级强制 `suppress_origin=True`（若未显式传入），
       避免 Colab 服务端自 2026-12-02 起对携带 `Origin` 头的握手返回 HTTP 403。
    2. 劫持 `colab_cli.commands.ssh._proxy_command`，使交互式 `colab ssh`
       派生 OpenSSH `ProxyCommand` 子进程时同样经过本桥接脚本，保持补丁传递。
    """
    try:
        import websocket

        orig_connect = websocket.WebSocket.connect
        if not getattr(orig_connect, "_colab_station_suppress_origin", False):

            @functools.wraps(orig_connect)
            def _wrapped_connect(self, url: str, *args, **kwargs):
                if "/colab/ssh" in str(url):
                    kwargs.setdefault("suppress_origin", True)
                return orig_connect(self, url, *args, **kwargs)

            _wrapped_connect._colab_station_suppress_origin = True  # type: ignore[attr-defined]
            websocket.WebSocket.connect = _wrapped_connect  # type: ignore[method-assign]
    except Exception as exc:
        print(f"[ssh_proxy_bridge] 注入 websocket suppress_origin 补丁失败: {exc}", file=sys.stderr)

    try:
        from colab_cli.commands import ssh as colab_ssh

        orig_proxy_cmd = getattr(colab_ssh, "_proxy_command", None)
        if callable(orig_proxy_cmd) and not getattr(orig_proxy_cmd, "_colab_station_patched", False):
            bridge_script = str(Path(__file__).resolve())

            @functools.wraps(orig_proxy_cmd)
            def _wrapped_proxy_command(session, identity=None, mode: str = "proxy") -> str:
                from colab_cli.auth import AuthProvider
                from colab_cli.common import state

                argv = [sys.executable, bridge_script]
                if state.auth_provider is not AuthProvider.OAUTH2:
                    argv += ["--auth", state.auth_provider.value]
                if state.config_path:
                    argv += ["--config", os.path.abspath(state.config_path)]
                argv += ["ssh", "--proxy-mode", "-s", session.name]
                if identity:
                    argv += ["--identity", identity]
                argv += ["--colab-internal-mode", mode]
                if sys.platform == "win32":
                    return subprocess.list2cmdline(argv)
                return shlex.join(argv)

            _wrapped_proxy_command._colab_station_patched = True  # type: ignore[attr-defined]
            colab_ssh._proxy_command = _wrapped_proxy_command
    except Exception as exc:
        print(f"[ssh_proxy_bridge] 注入 colab_cli ProxyCommand 补丁失败: {exc}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    install_ssh_compat_patches()
    from colab_cli.cli import app

    args = list(sys.argv[1:] if argv is None else argv)
    sys.argv = ["colab", *args]
    try:
        app()
        return 0
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else (0 if code is None else 1)


if __name__ == "__main__":
    raise SystemExit(main())
