# -*- coding: utf-8 -*-
"""FastAPI 本地后端服务：提供全部 Colab 管理 REST API 与前端静态资源托管。"""

from __future__ import annotations

import concurrent.futures
import threading
from typing import Any, Callable

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import colab_bridge, env_setup, safe_exec
from .env_setup import install_manager
from .keepalive import keepalive_manager
from .provisioner import provision_manager
from .settings import (
    FRONTEND_DIR,
    delete_preset,
    import_presets,
    load_config,
    save_config,
    upsert_preset,
)
from .tunnel_manager import tunnel_manager

app = FastAPI(title="Colab Station", version="0.2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _wrap(fn, *args, **kwargs):
    try:
        return {"ok": True, "data": fn(*args, **kwargs)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------- 请求模型 ----------------

class InstallCliReq(BaseModel):
    method: str = Field(default="auto", pattern="^(auto|uv|pip)$")
    upgrade: bool = True


class AccountLoginReq(BaseModel):
    account_name: str | None = None
    is_new: bool = False


class AccountNameReq(BaseModel):
    account_name: str


class CreateRuntimeReq(BaseModel):
    session_name: str
    gpu: str | None = "L4"
    high_mem: bool = False
    tpu: str | None = None
    runtime_type: str = Field(default="python3", pattern="^(python3|ir|julia)$")
    runtime_version: str = ""
    max_retries: int = Field(default=3, ge=1, le=999)
    retry_delay_sec: int = Field(default=5, ge=1, le=600)
    mismatch_action: str = Field(default="release_and_retry", pattern="^(release_and_retry|accept)$")
    min_vram_gb: int = Field(default=0, ge=0, le=1024)
    avoid_40g: bool = False
    auto_mount_drive: bool = False
    notify_on_success: bool = True


class SessionActionReq(BaseModel):
    session_name: str


class ExecCodeReq(BaseModel):
    session_name: str
    code: str
    language: str = Field(default="bash", pattern="^(python|bash)$")
    timeout: int = Field(default=35, ge=5, le=120)
    retries: int = Field(default=3, ge=1, le=5)


class KeepaliveReq(BaseModel):
    session_name: str
    interval_sec: int | None = None


class ForwardReq(BaseModel):
    session_name: str
    remote_port: int = Field(default=8188, ge=1, le=65535)
    local_port: int = Field(default=18188, ge=1, le=65535)


class CloseForwardReq(BaseModel):
    local_port: int


class PresetUpsertReq(BaseModel):
    id: str | None = None
    name: str
    description: str = ""
    language: str = Field(default="bash", pattern="^(bash|python)$")
    command: str
    log_path: str = "/tmp/colab_task.log"
    mount_drive_first: bool = False


class PresetImportReq(BaseModel):
    items: list[dict[str, Any]]
    mode: str = Field(default="merge", pattern="^(merge|replace)$")


class SettingsUpdateReq(BaseModel):
    updates: dict[str, Any]


class WindowActionReq(BaseModel):
    action: str = Field(pattern="^(tray|exit)$")
    remember: bool = False


_window_action_handler: Callable[[str], None] | None = None


def set_window_action_handler(handler: Callable[[str], None] | None) -> None:
    """由桌面端主进程注册窗口最小化到托盘/退出的回调。"""
    global _window_action_handler
    _window_action_handler = handler


# ---------------- 环境检测与一键安装 ----------------

@app.get("/api/env")
def api_env(check_update: bool = False, force: bool = False):
    return _wrap(env_setup.inspect_environment, check_update=check_update, force=force)


@app.post("/api/env/install-cli")
def api_install_cli(req: InstallCliReq):
    return _wrap(install_manager.start_install, method=req.method, upgrade=req.upgrade)


@app.get("/api/env/install-status")
def api_install_status():
    return {"ok": True, "data": install_manager.snapshot()}


@app.post("/api/env/ssh-keygen")
def api_ssh_keygen():
    return _wrap(env_setup.generate_ssh_key)


@app.post("/api/env/account-login")
def api_account_login(req: AccountLoginReq):
    return _wrap(env_setup.launch_account_login_terminal, account_name=req.account_name, is_new=req.is_new)


# ---------------- 总览、账号与运行时 ----------------

@app.get("/api/overview")
def api_overview(force: bool = False):
    env_info = env_setup.inspect_environment(check_update=False, force=force)
    runtime_options = colab_bridge.fetch_web_runtime_options(force=force)
    if not env_info["colab_installed"]:
        return {
            "ok": True,
            "data": {
                "env": env_info,
                "runtime_options": runtime_options,
                "accounts": [],
                "usage": None,
                "runtimes": [],
                "keepalives": keepalive_manager.status_all(),
                "forwards": tunnel_manager.list_forwards(),
                "provision": provision_manager.snapshot(),
                "errors": [],
            },
        }

    errors: list[str] = []
    accounts: list[dict[str, Any]] = []
    usage: dict[str, Any] | None = None
    runtimes: list[dict[str, Any]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        f_acc = pool.submit(colab_bridge.list_accounts)
        f_usg = pool.submit(colab_bridge.get_usage)
        f_rts = pool.submit(colab_bridge.list_runtimes)

        try:
            accounts = f_acc.result()
        except Exception as e:
            errors.append(f"账号列表: {e}")
        try:
            usage = f_usg.result()
        except Exception as e:
            errors.append(f"用量查询: {e}")
        try:
            runtimes = f_rts.result()
        except Exception as e:
            errors.append(f"运行时列表: {e}")

    ka = keepalive_manager.status_all()
    fw = tunnel_manager.list_forwards()
    for rt in runtimes:
        sn = rt.get("session_name")
        rt["keepalive"] = ka.get(sn) if sn else None
        rt["forwards"] = [f for f in fw if f["session_name"] == sn] if sn else []

    return {
        "ok": True,
        "data": {
            "env": env_info,
            "runtime_options": runtime_options,
            "accounts": accounts,
            "usage": usage,
            "runtimes": runtimes,
            "keepalives": ka,
            "forwards": fw,
            "provision": provision_manager.snapshot(),
            "errors": errors,
        },
    }


@app.post("/api/accounts/switch")
def api_switch_account(req: AccountNameReq):
    return _wrap(colab_bridge.switch_account, req.account_name)


@app.post("/api/accounts/remove")
def api_remove_account(req: AccountNameReq):
    return _wrap(colab_bridge.remove_account, req.account_name, True)


@app.post("/api/runtimes/create")
def api_create_runtime(req: CreateRuntimeReq):
    return _wrap(
        provision_manager.start,
        session_name=req.session_name,
        gpu=req.gpu,
        high_mem=req.high_mem,
        tpu=req.tpu,
        runtime_type=req.runtime_type,
        runtime_version=req.runtime_version,
        max_retries=req.max_retries,
        retry_delay_sec=req.retry_delay_sec,
        mismatch_action=req.mismatch_action,
        min_vram_gb=req.min_vram_gb,
        avoid_40g=req.avoid_40g,
        auto_mount_drive=req.auto_mount_drive,
        notify_on_success=req.notify_on_success,
    )


@app.get("/api/runtimes/provision-status")
def api_provision_status():
    return {"ok": True, "data": provision_manager.snapshot()}


@app.post("/api/runtimes/provision-cancel")
def api_provision_cancel():
    return _wrap(provision_manager.cancel)


@app.post("/api/runtimes/stop")
def api_stop_runtime(req: SessionActionReq):
    keepalive_manager.stop(req.session_name)
    return _wrap(colab_bridge.stop_runtime, req.session_name)


@app.post("/api/runtimes/unassign-all")
def api_unassign_all():
    keepalive_manager.stop_all()
    tunnel_manager.stop_all()
    return _wrap(colab_bridge.unassign_all_ghosts)


# ---------------- 核心直连动作：网页附着 + 本地 SSH 终端 + 云盘挂载 ----------------

@app.post("/api/runtimes/url")
def api_runtime_url(req: SessionActionReq):
    return _wrap(lambda s: {"url": colab_bridge.get_browser_url(s), "session_name": s}, req.session_name)


@app.post("/api/runtimes/open-browser")
def api_open_browser(req: SessionActionReq):
    return _wrap(colab_bridge.open_in_browser, req.session_name)


@app.post("/api/runtimes/open-ssh")
def api_open_ssh(req: SessionActionReq):
    return _wrap(colab_bridge.open_ssh_terminal, req.session_name)


@app.post("/api/runtimes/mount-drive")
def api_mount_drive(req: SessionActionReq):
    return _wrap(colab_bridge.mount_drive, req.session_name)


@app.post("/api/runtimes/unmount-drive")
def api_unmount_drive(req: SessionActionReq):
    return _wrap(colab_bridge.unmount_drive, req.session_name)


@app.post("/api/runtimes/drive-status")
def api_drive_status(req: SessionActionReq):
    return _wrap(colab_bridge.drive_status, req.session_name)


@app.post("/api/runtimes/metrics")
def api_runtime_metrics(req: SessionActionReq):
    return _wrap(safe_exec.collect_runtime_metrics, req.session_name)


# ---------------- 超时安全执行 ----------------

@app.post("/api/exec")
def api_exec(req: ExecCodeReq):
    return _wrap(
        safe_exec.exec_safe,
        session_name=req.session_name,
        code=req.code,
        language=req.language,
        timeout=req.timeout,
        retries=req.retries,
    )


# ---------------- 预设一键指令 CRUD & 导入导出 ----------------

@app.get("/api/presets")
def api_list_presets():
    return {"ok": True, "data": load_config().get("preset_scripts", [])}


@app.post("/api/presets")
def api_upsert_preset(req: PresetUpsertReq):
    return _wrap(upsert_preset, req.model_dump())


@app.delete("/api/presets/{preset_id}")
def api_delete_preset(preset_id: str):
    return _wrap(delete_preset, preset_id)


@app.post("/api/presets/import")
def api_import_presets(req: PresetImportReq):
    return _wrap(import_presets, req.items, req.mode)


# ---------------- 防休眠心跳与端口转发 ----------------

@app.post("/api/keepalive/start")
def api_ka_start(req: KeepaliveReq):
    return _wrap(keepalive_manager.start, req.session_name, req.interval_sec)


@app.post("/api/keepalive/stop")
def api_ka_stop(req: SessionActionReq):
    return _wrap(keepalive_manager.stop, req.session_name)


@app.post("/api/forwards/start")
def api_fw_start(req: ForwardReq):
    return _wrap(tunnel_manager.start_forward, req.session_name, req.remote_port, req.local_port)


@app.post("/api/forwards/stop")
def api_fw_stop(req: CloseForwardReq):
    return _wrap(tunnel_manager.stop_forward, req.local_port)


@app.post("/api/forwards/open")
def api_fw_open(req: CloseForwardReq):
    return _wrap(tunnel_manager.open_forward_url, req.local_port)


# ---------------- 配置与前端静态资源 ----------------

@app.get("/api/settings")
def api_get_settings():
    return {"ok": True, "data": load_config()}


@app.post("/api/settings")
def api_save_settings(req: SettingsUpdateReq):
    return _wrap(save_config, req.updates)


@app.post("/api/app/window-action")
def api_window_action(req: WindowActionReq):
    if req.remember:
        save_config({"close_action": req.action})
    handler = _window_action_handler
    if handler is not None:
        threading.Timer(0.05, handler, args=(req.action,)).start()
    return {"ok": True, "data": {"action": req.action, "remembered": req.remember, "handled": handler is not None}}


if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
def serve_index():
    return FileResponse(str(FRONTEND_DIR / "index.html"))
