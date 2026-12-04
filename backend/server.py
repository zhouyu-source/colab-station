# -*- coding: utf-8 -*-
"""FastAPI 本地后端服务：提供全部 Colab 管理 REST API 与前端静态资源托管。"""

from __future__ import annotations

import asyncio
import concurrent.futures
import queue
import threading
import time
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import colab_bridge, env_setup, safe_exec
from .env_setup import install_manager
from .events import event_broker
from .keepalive import keepalive_manager
from .provisioner import provision_manager
from .settings import (
    FRONTEND_DIR,
    delete_forward_preset,
    delete_preset,
    import_presets,
    load_config,
    save_config,
    upsert_forward_preset,
    upsert_preset,
)
from .tunnel_manager import tunnel_manager

app = FastAPI(title="Colab Station", version="0.3.0")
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


_STATE_REV_LOCK = threading.Lock()
_STATE_REVISION = 0


def _bump_state_revision() -> int:
    global _STATE_REVISION
    with _STATE_REV_LOCK:
        _STATE_REVISION += 1
        return _STATE_REVISION


def _get_state_revision() -> int:
    with _STATE_REV_LOCK:
        base = _STATE_REVISION
    return base + int(getattr(provision_manager, "total_finished_seq", 0))


def _req_source(request: Request | None) -> str:
    if request is None:
        return "cli"
    src = (request.headers.get("x-colab-source") or "").strip().lower()
    return "ui" if src == "ui" else "cli"


def _wrap_mut(
    fn,
    *args,
    source: str = "cli",
    action: str = "",
    message: str = "",
    force_env: bool = False,
    extra: dict[str, Any] | None = None,
    **kwargs,
):
    try:
        res = fn(*args, **kwargs)
        rev = _bump_state_revision()
        payload: dict[str, Any] = {
            "action": action,
            "message": message,
            "force_env": force_env,
            "state_revision": rev,
        }
        if extra:
            payload.update(extra)
        event_broker.publish("state_changed", payload, source=source)
        return {"ok": True, "data": res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/events")
async def api_events(request: Request):
    """SSE 实时事件流：将 CLI 与后台操作状态毫秒级推送给桌面端前端。"""
    q = event_broker.subscribe()

    async def _stream():
        try:
            hello = {
                "seq": 0,
                "type": "connected",
                "source": "server",
                "ts": time.time(),
                "data": {
                    "state_revision": _get_state_revision(),
                    "provision": provision_manager.snapshot(),
                },
            }
            yield event_broker.format_sse(hello)
            last_ping = time.monotonic()
            while True:
                if await request.is_disconnected():
                    break
                emitted = False
                while True:
                    try:
                        msg = q.get_nowait()
                        yield event_broker.format_sse(msg)
                        emitted = True
                    except queue.Empty:
                        break
                now = time.monotonic()
                if not emitted and now - last_ping >= 15.0:
                    yield ": ping\n\n"
                    last_ping = now
                await asyncio.sleep(0.2)
        finally:
            event_broker.unsubscribe(q)

    return StreamingResponse(
        _stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------- 请求模型 ----------------

class InstallCliReq(BaseModel):
    method: str = Field(default="auto", pattern="^(auto|uv|pip)$")
    upgrade: bool = True


class InstallComponentReq(BaseModel):
    component: str = Field(..., pattern="^(uv|colab|openssh)$")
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


class ProvisionTaskActionReq(BaseModel):
    task_id: str | None = None


class AdoptRuntimeReq(BaseModel):
    session_name: str
    endpoint: str | None = None
    gpu: str | None = None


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


class ForwardPresetUpsertReq(BaseModel):
    id: str | None = None
    note: str = ""
    remote_port: int = Field(..., ge=1, le=65535)
    local_port: int = Field(..., ge=1, le=65535)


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


@app.post("/api/env/install-component")
def api_install_component(req: InstallComponentReq):
    return _wrap(
        install_manager.start_component_task,
        component=req.component,
        method=req.method,
        upgrade=req.upgrade,
    )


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
                "state_revision": _get_state_revision(),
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
        rts_ok = False
        try:
            runtimes = f_rts.result()
            rts_ok = True
        except Exception as e:
            errors.append(f"运行时列表: {e}")

    if rts_ok:
        active_names = {str(rt.get("session_name") or "").strip() for rt in runtimes if rt.get("session_name")}
        tunnel_manager.prune_stale_forwards(active_names)
        for stale_sn in list(keepalive_manager.status_all().keys()):
            if stale_sn not in active_names:
                keepalive_manager.stop(stale_sn)
                safe_exec.invalidate_session(stale_sn)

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
            "state_revision": _get_state_revision(),
            "errors": errors,
        },
    }


@app.post("/api/accounts/switch")
def api_switch_account(req: AccountNameReq, request: Request):
    return _wrap_mut(
        colab_bridge.switch_account,
        req.account_name,
        source=_req_source(request),
        action="account_switch",
        message=f"已切换活跃账号为 [{req.account_name}]",
        force_env=True,
    )


@app.post("/api/accounts/remove")
def api_remove_account(req: AccountNameReq, request: Request):
    return _wrap_mut(
        colab_bridge.remove_account,
        req.account_name,
        True,
        source=_req_source(request),
        action="account_remove",
        message=f"已删除账号 [{req.account_name}]",
        force_env=True,
    )


@app.post("/api/runtimes/create")
def api_create_runtime(req: CreateRuntimeReq, request: Request):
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
        source=_req_source(request),
    )


@app.get("/api/runtimes/provision-status")
def api_provision_status(task_id: str | None = None):
    snap = provision_manager.snapshot(task_id)
    snap["state_revision"] = _get_state_revision()
    return {"ok": True, "data": snap}


@app.post("/api/runtimes/provision-cancel")
def api_provision_cancel(req: ProvisionTaskActionReq | None = None):
    return _wrap(provision_manager.cancel, req.task_id if req else None)


@app.post("/api/runtimes/provision-dismiss")
def api_provision_dismiss(req: ProvisionTaskActionReq | None = None):
    return _wrap(provision_manager.dismiss, req.task_id if req else None)


def _stop_runtime_and_resources(session_name: str) -> dict[str, Any]:
    keepalive_manager.stop(session_name)
    safe_exec.invalidate_session(session_name)
    res = colab_bridge.stop_runtime(session_name)
    closed_ports = tunnel_manager.stop_session_forwards(session_name)
    if isinstance(res, dict):
        res["closed_forwards"] = closed_ports
    return res


@app.post("/api/runtimes/stop")
def api_stop_runtime(req: SessionActionReq, request: Request):
    return _wrap_mut(
        _stop_runtime_and_resources,
        req.session_name,
        source=_req_source(request),
        action="runtime_stop",
        message=f"已销毁实例 [{req.session_name}]",
        extra={"session_name": req.session_name},
    )


@app.post("/api/runtimes/adopt")
def api_adopt_runtime(req: AdoptRuntimeReq, request: Request):
    clean_name = req.session_name.strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="会话名称不能为空")
    return _wrap_mut(
        colab_bridge.adopt_runtime,
        session_name=clean_name,
        endpoint=req.endpoint,
        gpu=req.gpu,
        source=_req_source(request),
        action="runtime_adopt",
        message=f"已接管外部实例 [{clean_name}]",
        extra={"session_name": clean_name},
    )


@app.post("/api/runtimes/unassign-all")
def api_unassign_all(request: Request):
    keepalive_manager.stop_all()
    tunnel_manager.stop_all()
    safe_exec.close_all_kernels()
    return _wrap_mut(
        colab_bridge.unassign_all_ghosts,
        source=_req_source(request),
        action="runtime_purge",
        message="已销毁所有活跃实例",
    )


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
def api_mount_drive(req: SessionActionReq, request: Request):
    return _wrap_mut(
        colab_bridge.mount_drive,
        req.session_name,
        source=_req_source(request),
        action="drive_mount",
        message=f"[{req.session_name}] Google Drive 已挂载",
        extra={"session_name": req.session_name, "mounted": True},
    )


@app.post("/api/runtimes/unmount-drive")
def api_unmount_drive(req: SessionActionReq, request: Request):
    return _wrap_mut(
        colab_bridge.unmount_drive,
        req.session_name,
        source=_req_source(request),
        action="drive_unmount",
        message=f"[{req.session_name}] Google Drive 已卸载",
        extra={"session_name": req.session_name, "mounted": False},
    )


@app.post("/api/runtimes/drive-status")
def api_drive_status(req: SessionActionReq):
    return _wrap(colab_bridge.drive_status, req.session_name)


@app.post("/api/runtimes/metrics")
def api_runtime_metrics(req: SessionActionReq, request: Request):
    src = _req_source(request)
    try:
        res = safe_exec.collect_runtime_metrics(req.session_name)
        if src != "ui":
            event_broker.publish(
                "metrics_updated",
                {"session_name": req.session_name, "metrics": res},
                source=src,
            )
        return {"ok": True, "data": res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ---------------- 超时安全执行 ----------------

@app.post("/api/exec")
def api_exec(req: ExecCodeReq, request: Request):
    src = _req_source(request)
    if src != "ui":
        event_broker.publish(
            "exec_started",
            {
                "session_name": req.session_name,
                "language": req.language,
                "code": req.code,
            },
            source=src,
        )
    try:
        res = safe_exec.exec_safe(
            session_name=req.session_name,
            code=req.code,
            language=req.language,
            timeout=req.timeout,
            retries=req.retries,
        )
        if src != "ui":
            event_broker.publish(
                "exec_finished",
                {
                    "session_name": req.session_name,
                    "language": req.language,
                    "code": req.code,
                    "result": res,
                },
                source=src,
            )
        return {"ok": True, "data": res}
    except Exception as exc:
        if src != "ui":
            event_broker.publish(
                "exec_finished",
                {
                    "session_name": req.session_name,
                    "language": req.language,
                    "code": req.code,
                    "error": str(exc),
                },
                source=src,
            )
        raise HTTPException(status_code=400, detail=str(exc)) from exc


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
def api_ka_start(req: KeepaliveReq, request: Request):
    return _wrap_mut(
        keepalive_manager.start,
        req.session_name,
        req.interval_sec,
        source=_req_source(request),
        action="keepalive_start",
        message=f"[{req.session_name}] 已开启防休眠心跳",
        extra={"session_name": req.session_name},
    )


@app.post("/api/keepalive/stop")
def api_ka_stop(req: SessionActionReq, request: Request):
    return _wrap_mut(
        keepalive_manager.stop,
        req.session_name,
        source=_req_source(request),
        action="keepalive_stop",
        message=f"[{req.session_name}] 已关闭防休眠心跳",
        extra={"session_name": req.session_name},
    )


@app.post("/api/forwards/start")
def api_fw_start(req: ForwardReq, request: Request):
    return _wrap_mut(
        tunnel_manager.start_forward,
        req.session_name,
        req.remote_port,
        req.local_port,
        source=_req_source(request),
        action="forward_start",
        message=f"已建立端口转发 127.0.0.1:{req.local_port} -> {req.session_name}:{req.remote_port}",
        extra={"session_name": req.session_name, "local_port": req.local_port},
    )


@app.post("/api/forwards/stop")
def api_fw_stop(req: CloseForwardReq, request: Request):
    return _wrap_mut(
        tunnel_manager.stop_forward,
        req.local_port,
        source=_req_source(request),
        action="forward_stop",
        message=f"已关闭本地端口转发 :{req.local_port}",
        extra={"local_port": req.local_port},
    )


@app.post("/api/forwards/open")
def api_fw_open(req: CloseForwardReq):
    return _wrap(tunnel_manager.open_forward_url, req.local_port)


@app.get("/api/forward-presets")
def api_list_forward_presets():
    return {"ok": True, "data": load_config().get("forward_presets", [])}


@app.post("/api/forward-presets")
def api_upsert_forward_preset(req: ForwardPresetUpsertReq, request: Request):
    return _wrap_mut(
        upsert_forward_preset,
        req.model_dump(),
        source=_req_source(request),
        action="forward_preset_save",
        message="已保存常用端口转发配置",
    )


@app.delete("/api/forward-presets/{preset_id}")
def api_delete_forward_preset(preset_id: str, request: Request):
    return _wrap_mut(
        delete_forward_preset,
        preset_id,
        source=_req_source(request),
        action="forward_preset_delete",
        message="已删除常用端口转发配置",
    )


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
