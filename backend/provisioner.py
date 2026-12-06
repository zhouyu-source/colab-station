# -*- coding: utf-8 -*-
"""带重试机制、目标硬件校验、非目标自动释放与系统提醒的运行时申请引擎。"""

from __future__ import annotations

import base64
import html
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from . import colab_bridge, safe_exec
from .events import event_broker

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TOAST_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"


def _ps_single_quote(val: str) -> str:
    """将文本安全包装为 PowerShell 单引号字面量，防止引号截断或表达式展开。"""
    return "'" + str(val).replace("'", "''") + "'"


def notify_user_success(title: str, message: str) -> None:
    """发送带系统提示音的 Windows 原生系统通知（Toast），不弹出阻塞窗口。"""
    def _alert() -> None:
        xml_title = html.escape(title, quote=True)
        xml_msg = html.escape(message, quote=True)
        toast_xml = (
            '<toast><visual><binding template="ToastText02">'
            f'<text id="1">{xml_title}</text>'
            f'<text id="2">{xml_msg}</text>'
            '</binding></visual>'
            '<audio src="ms-winsoundevent:Notification.Default"/></toast>'
        )
        ps_script = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
            "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
            f"$xml.LoadXml({_ps_single_quote(toast_xml)})\n"
            "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)\n"
            f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier({_ps_single_quote(_TOAST_APP_ID)}).Show($toast)\n"
        )
        encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
            if proc.returncode == 0:
                return
        except Exception:
            pass

        # 回退方案：系统托盘气泡通知（纯文本无需 HTML 实体转义，仅做 PowerShell 单引号转义）
        fallback_ps = (
            "Add-Type -AssemblyName System.Windows.Forms\n"
            "Add-Type -AssemblyName System.Drawing\n"
            "$n = New-Object System.Windows.Forms.NotifyIcon\n"
            "$n.Icon = [System.Drawing.SystemIcons]::Information\n"
            "$n.Visible = $true\n"
            f"$n.ShowBalloonTip(5000, {_ps_single_quote(title)}, {_ps_single_quote(message)}, [System.Windows.Forms.ToolTipIcon]::Info)\n"
            "Start-Sleep -Seconds 5\n"
            "$n.Dispose()\n"
        )
        try:
            enc_fb = base64.b64encode(fallback_ps.encode("utf-16-le")).decode("ascii")
            subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc_fb],
                capture_output=True,
                timeout=12,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass

    threading.Thread(target=_alert, daemon=True).start()


def _matches_target(
    runtime_info: dict[str, Any],
    requested_gpu: str | None,
    requested_tpu: str | None,
    requested_high_mem: bool,
    min_vram_gb: int,
    probed_vram_gb: float | None,
) -> tuple[bool, str]:
    """校验实际分配到的运行时是否满足用户目标要求。"""
    actual_hw = str(runtime_info.get("hardware") or "").upper()
    actual_shape = str(runtime_info.get("shape") or "").upper()
    actual_var = str(runtime_info.get("variant") or "").upper()

    if requested_tpu and requested_tpu.upper() != "NONE":
        want = requested_tpu.upper()
        if want not in actual_hw and "TPU" not in actual_var:
            return False, f"目标 TPU={want}，实际分配为 {actual_hw} ({actual_var})"
    elif requested_gpu and requested_gpu.upper() != "CPU":
        want = requested_gpu.upper()
        if want not in actual_hw:
            return False, f"目标 GPU={want}，实际分配为 {actual_hw} ({actual_var})"
        if min_vram_gb > 0:
            if probed_vram_gb is None:
                return False, f"要求最低显存 {min_vram_gb} GB，但未能探测到显卡显存"
            if probed_vram_gb + 1.0 < min_vram_gb:
                return False, f"要求最低显存 {min_vram_gb} GB，实际仅 {probed_vram_gb:.1f} GB"
    else:
        # 明确申请免费 CPU 时，如果意外分配到 GPU 也提示
        if "GPU" in actual_var or any(g in actual_hw for g in ("T4", "L4", "G4", "A100", "H100")):
            return False, f"目标免费 CPU，实际分配为 {actual_hw} ({actual_var})"

    # L4/TPU 等单规格硬件会忽略 --high-mem，仅对 CPU/T4/A100 校验 high-mem
    if requested_high_mem and (not requested_gpu or requested_gpu.upper() in ("CPU", "T4", "A100")):
        if "HIGH" not in actual_shape:
            return False, f"要求高内存机型 (High-RAM)，实际分配为 {actual_shape}"

    return True, "匹配目标硬件"


def _probe_vram_gb(session_name: str) -> float | None:
    """快速探测远端 GPU 总显存（单位 GiB），用于 A100 40G/80G 等显存门槛校验。"""
    res = safe_exec.exec_safe(
        session_name,
        "nvidia-smi --query-gpu=memory.total --format=csv,noheader,nounits",
        language="bash",
        timeout=25,
        retries=2,
    )
    if not res.get("ok"):
        return None
    m = re.search(r"(\d+)", res.get("stdout") or "")
    if not m:
        return None
    return int(m.group(1)) / 1024.0


@dataclass
class ProvisionTask:
    """单个异步运行时申请任务状态。"""

    task_id: str
    session_name: str
    requested_spec: str
    max_retries: int
    source: str = "ui"
    cancel_event: threading.Event = field(default_factory=threading.Event)
    uses_shared_cancel: bool = False
    running: bool = True
    status: str = "running"  # running | success | cancelled | error
    attempt: int = 0
    logs: list[str] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None
    finished_seq: int = 0
    dismissed: bool = False
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "running": self.running,
            "status": self.status,
            "attempt": self.attempt,
            "max_retries": self.max_retries,
            "session_name": self.session_name,
            "requested_spec": self.requested_spec,
            "logs": list(self.logs),
            "result": self.result,
            "error": self.error,
            "finished_seq": self.finished_seq,
            "source": self.source,
            "dismissed": self.dismissed,
            "created_at": self.created_at,
        }


class ProvisionTaskManager:
    """支持多任务并行的运行时申请调度器（兼容单任务快照接口）。"""

    _MAX_HISTORY = 20

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # 保留 _cancel_event 供首位未占用任务复用，向后兼容已有单元测试
        self._cancel_event = threading.Event()
        self._tasks: dict[str, ProvisionTask] = {}
        self._task_order: list[str] = []
        self.total_finished_seq = 0

    def _emit_task(self, task: ProvisionTask) -> None:
        with self._lock:
            task_snap = task.to_dict()
            all_tasks = self._list_snapshots_unlocked(include_dismissed=False)
        event_broker.publish(
            "provision",
            {**task_snap, "tasks": all_tasks},
            source=task.source,
        )

    def _log(self, task: ProvisionTask, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self._lock:
            task.logs.append(f"[{ts}] {msg}")
            if len(task.logs) > 200:
                task.logs = task.logs[-200:]
        self._emit_task(task)

    def _list_snapshots_unlocked(self, include_dismissed: bool = False) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for tid in self._task_order:
            t = self._tasks.get(tid)
            if t is None:
                continue
            if not include_dismissed and t.dismissed:
                continue
            out.append(t.to_dict())
        return out

    def list_snapshots(self, include_dismissed: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            return self._list_snapshots_unlocked(include_dismissed=include_dismissed)

    def snapshot(self, task_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            all_tasks = self._list_snapshots_unlocked(include_dismissed=False)
            chosen: ProvisionTask | None = None
            if task_id and task_id in self._tasks:
                chosen = self._tasks[task_id]
            else:
                for tid in reversed(self._task_order):
                    t = self._tasks.get(tid)
                    if t is not None and t.running:
                        chosen = t
                        break
                if chosen is None and self._task_order:
                    for tid in reversed(self._task_order):
                        t = self._tasks.get(tid)
                        if t is not None and not t.dismissed:
                            chosen = t
                            break
                    if chosen is None:
                        chosen = self._tasks.get(self._task_order[-1])

            if chosen is None:
                return {
                    "task_id": "",
                    "running": False,
                    "status": "idle",
                    "attempt": 0,
                    "max_retries": 1,
                    "session_name": "",
                    "requested_spec": "",
                    "logs": [],
                    "result": None,
                    "error": None,
                    "finished_seq": self.total_finished_seq,
                    "tasks": all_tasks,
                }
            return {**chosen.to_dict(), "tasks": all_tasks}

    def cancel(self, task_id: str | None = None) -> dict[str, Any]:
        targets: list[ProvisionTask] = []
        with self._lock:
            if task_id:
                t = self._tasks.get(task_id)
                if t is not None:
                    targets.append(t)
            else:
                for tid in reversed(self._task_order):
                    t = self._tasks.get(tid)
                    if t is not None and t.running:
                        targets.append(t)
                        break

        if not targets:
            return {"cancelling": False, "task_id": task_id or ""}

        for t in targets:
            already = t.cancel_event.is_set()
            t.cancel_event.set()
            if not already:
                self._log(t, "已收到取消请求，正在立即中止当前申请并清理...")
        return {"cancelling": True, "task_id": targets[0].task_id}

    def dismiss(self, task_id: str | None = None) -> dict[str, Any]:
        changed = False
        with self._lock:
            if task_id:
                t = self._tasks.get(task_id)
                if t is not None and not t.running and not t.dismissed:
                    t.dismissed = True
                    changed = True
            else:
                for t in self._tasks.values():
                    if not t.running and not t.dismissed:
                        t.dismissed = True
                        changed = True
            all_tasks = self._list_snapshots_unlocked(include_dismissed=False)
        if changed:
            event_broker.publish(
                "provision",
                {**self.snapshot(), "tasks": all_tasks},
                source="ui",
            )
        return {"dismissed": changed, "tasks": all_tasks}

    def start(
        self,
        session_name: str,
        gpu: str | None = "L4",
        high_mem: bool = False,
        tpu: str | None = None,
        runtime_type: str = "python3",
        runtime_version: str = "",
        max_retries: int = 3,
        retry_delay_sec: int = 5,
        mismatch_action: str = "release_and_retry",  # release_and_retry | accept
        min_vram_gb: int = 0,
        avoid_40g: bool = False,
        auto_mount_drive: bool = False,
        notify_on_success: bool = True,
        source: str = "ui",
    ) -> dict[str, Any]:
        clean_name = re.sub(r"[^a-zA-Z0-9_.-]", "-", session_name.strip())
        if not clean_name:
            raise ValueError("会话名称不能为空")
        if mismatch_action not in ("release_and_retry", "accept"):
            raise ValueError(f"不支持的非目标处理动作: {mismatch_action}")

        total_attempts = max(1, min(int(max_retries), 999))
        delay_sec = max(1, min(int(retry_delay_sec), 600))
        clean_rtype = str(runtime_type or "python3").strip() or "python3"
        if clean_rtype not in ("python3", "ir", "julia"):
            clean_rtype = "python3"
        clean_rver = str(runtime_version or "").strip()
        is_a100 = bool(gpu and gpu.upper() == "A100")
        min_vram = max(0, int(min_vram_gb))
        if is_a100 and avoid_40g:
            min_vram = max(min_vram, 50)

        spec_label = tpu.upper() if (tpu and tpu.upper() != "NONE") else (gpu.upper() if gpu else "CPU")
        if high_mem:
            spec_label += " High-RAM"
        if clean_rtype != "python3":
            spec_label += f" ({clean_rtype})"
        if clean_rver:
            spec_label += f" [{clean_rver}]"
        if is_a100 and avoid_40g:
            spec_label += " (不要40G显存版本)"
        elif min_vram > 0:
            spec_label += f" (>={min_vram}GB)"
        if auto_mount_drive:
            spec_label += " + 自动挂载云盘"

        with self._lock:
            for existing in self._tasks.values():
                if existing.running and existing.session_name.lower() == clean_name.lower():
                    raise RuntimeError(f"会话 [{clean_name}] 正在申请中，请勿重复提交或更换会话名称。")

            # 如果共享 _cancel_event 未被其他运行中的任务占用，则复用它以兼容单任务 mock 测试
            shared_in_use = any(t.running and t.uses_shared_cancel for t in self._tasks.values())
            if not shared_in_use:
                self._cancel_event.clear()
                ev = self._cancel_event
                uses_shared = True
            else:
                ev = threading.Event()
                uses_shared = False

            task_id = f"prov_{uuid.uuid4().hex[:8]}"
            task = ProvisionTask(
                task_id=task_id,
                session_name=clean_name,
                requested_spec=spec_label,
                max_retries=total_attempts,
                source=source or "ui",
                cancel_event=ev,
                uses_shared_cancel=uses_shared,
            )
            self._tasks[task_id] = task
            self._task_order.append(task_id)

            # 清理过旧的非运行历史任务
            while len(self._task_order) > self._MAX_HISTORY:
                removable = next(
                    (tid for tid in self._task_order if tid in self._tasks and not self._tasks[tid].running),
                    None,
                )
                if not removable:
                    break
                self._task_order.remove(removable)
                self._tasks.pop(removable, None)

        self._emit_task(task)
        t = threading.Thread(
            target=self._worker,
            args=(
                task,
                clean_name,
                gpu,
                high_mem,
                tpu,
                clean_rtype,
                clean_rver,
                total_attempts,
                delay_sec,
                mismatch_action,
                min_vram,
                auto_mount_drive,
                notify_on_success,
            ),
            daemon=True,
        )
        t.start()
        return self.snapshot(task_id)

    def _find_runtime(self, session_name: str) -> dict[str, Any] | None:
        try:
            for rt in colab_bridge.list_runtimes():
                if rt.get("session_name") == session_name:
                    return rt
        except Exception:
            pass
        return None

    def _finish_cancelled(self, task: ProvisionTask, cleanup_runtime: bool = False) -> None:
        if cleanup_runtime:
            colab_bridge.bind_cancel_event(None)
            try:
                if self._find_runtime(task.session_name):
                    self._log(task, f"检测到刚分配的残留实例 [{task.session_name}]，正在自动释放停止计费...")
                    colab_bridge.stop_runtime(task.session_name)
                    self._log(task, f"已释放实例 [{task.session_name}]。")
            except Exception as exc:
                self._log(task, f"[警告] 清理残留实例失败，请手动检查列表: {exc}")
        with self._lock:
            task.running = False
            task.status = "cancelled"
            task.error = "用户已取消申请"
            self.total_finished_seq += 1
            task.finished_seq = self.total_finished_seq
        self._log(task, "已取消运行时申请。")
        self._emit_task(task)

    def _worker(
        self,
        task: ProvisionTask,
        session_name: str,
        gpu: str | None,
        high_mem: bool,
        tpu: str | None,
        runtime_type: str,
        runtime_version: str,
        total_attempts: int,
        delay_sec: int,
        mismatch_action: str,
        min_vram_gb: int,
        auto_mount_drive: bool,
        notify_on_success: bool,
    ) -> None:
        colab_bridge.bind_cancel_event(task.cancel_event)
        try:
            self._run_worker_loop(
                task=task,
                session_name=session_name,
                gpu=gpu,
                high_mem=high_mem,
                tpu=tpu,
                runtime_type=runtime_type,
                runtime_version=runtime_version,
                total_attempts=total_attempts,
                delay_sec=delay_sec,
                mismatch_action=mismatch_action,
                min_vram_gb=min_vram_gb,
                auto_mount_drive=auto_mount_drive,
                notify_on_success=notify_on_success,
            )
        finally:
            colab_bridge.bind_cancel_event(None)

    def _run_worker_loop(
        self,
        task: ProvisionTask,
        session_name: str,
        gpu: str | None,
        high_mem: bool,
        tpu: str | None,
        runtime_type: str,
        runtime_version: str,
        total_attempts: int,
        delay_sec: int,
        mismatch_action: str,
        min_vram_gb: int,
        auto_mount_drive: bool,
        notify_on_success: bool,
    ) -> None:
        action_label = "自动释放并重试" if mismatch_action == "release_and_retry" else "按创建成功处理"
        self._log(
            task,
            f"开始申请运行时 [{session_name}] | 目标: {task.requested_spec} | 最多尝试: {total_attempts} 次 | 非目标策略: {action_label}",
        )
        last_reason = ""

        for idx in range(1, total_attempts + 1):
            if task.cancel_event.is_set():
                self._finish_cancelled(task, cleanup_runtime=False)
                return

            with self._lock:
                task.attempt = idx
            self._log(task, f"--- 第 {idx}/{total_attempts} 次尝试分配 ---")

            try:
                kwargs: dict[str, Any] = {
                    "session_name": session_name,
                    "gpu": gpu,
                    "high_mem": high_mem,
                    "tpu": tpu,
                }
                if runtime_version:
                    kwargs["runtime_version"] = runtime_version
                created = colab_bridge.create_runtime(**kwargs)
            except InterruptedError:
                self._finish_cancelled(task, cleanup_runtime=True)
                return
            except Exception as exc:
                if task.cancel_event.is_set():
                    self._finish_cancelled(task, cleanup_runtime=True)
                    return
                last_reason = str(exc)
                self._log(task, f"第 {idx} 次申请失败: {last_reason}")
                if idx < total_attempts and not task.cancel_event.is_set():
                    self._log(task, f"等待 {delay_sec} 秒后重试...")
                    if task.cancel_event.wait(delay_sec):
                        self._finish_cancelled(task, cleanup_runtime=False)
                        return
                continue

            if task.cancel_event.is_set():
                self._finish_cancelled(task, cleanup_runtime=True)
                return

            # 校验实际分配到的硬件规格（若列表有延迟先短重试一次）
            found_rt = self._find_runtime(session_name)
            if found_rt is None and not task.cancel_event.is_set():
                task.cancel_event.wait(0.3)
                found_rt = self._find_runtime(session_name)
            hw_verified = found_rt is not None
            if not hw_verified:
                self._log(task, f"[警告] 未能在服务端会话列表中核验 [{session_name}] 的实际硬件规格。")
            rt_info = found_rt or {
                "session_name": session_name,
                "hardware": gpu or tpu or "CPU",
                "shape": "High-RAM" if high_mem else "Standard",
                "variant": "GPU" if (gpu and gpu.upper() != "CPU") else "DEFAULT",
                "endpoint": "",
                "verified": False,
            }
            probed_vram = None
            if min_vram_gb > 0 and gpu and gpu.upper() != "CPU":
                self._log(task, f"正在校验实际显存（要求 >= {min_vram_gb} GB）...")
                probed_vram = _probe_vram_gb(session_name)
                if probed_vram is not None:
                    self._log(task, f"探测到实际显存: {probed_vram:.1f} GB")
                else:
                    self._log(task, "[警告] 显存探测无响应（可能是容器仍在冷启动中）。")

            if hw_verified:
                matched, reason = _matches_target(
                    runtime_info=rt_info,
                    requested_gpu=gpu,
                    requested_tpu=tpu,
                    requested_high_mem=high_mem,
                    min_vram_gb=min_vram_gb,
                    probed_vram_gb=probed_vram,
                )
            else:
                matched, reason = False, "未能从服务端核验实际硬件规格"

            actual_desc = f"{rt_info.get('hardware')} / {rt_info.get('shape')}"
            if not hw_verified:
                actual_desc += "（未核验）"
            if probed_vram is not None:
                actual_desc += f" ({probed_vram:.1f} GB)"

            if matched or mismatch_action == "accept":
                note = "匹配目标硬件" if matched else f"非目标运行时但按策略接受（{reason}）"
                self._log(task, f"创建成功！[{session_name}] 实际规格: {actual_desc} | {note}")
                drive_mounted: bool | None = None
                drive_note = ""
                if auto_mount_drive:
                    self._log(task, f"正在为 [{session_name}] 自动静默挂载 Google Drive...")
                    try:
                        colab_bridge.mount_drive(session_name)
                        drive_mounted = True
                        drive_note = "\n云盘状态: 已自动挂载 (/content/drive)"
                        self._log(task, "Google Drive 自动挂载成功 (/content/drive)。")
                    except Exception as drive_err:
                        drive_mounted = False
                        drive_note = f"\n云盘状态: 自动挂载失败 ({drive_err})"
                        self._log(task, f"[警告] 自动挂载 Google Drive 失败（实例已创建，可稍后手动挂载）: {drive_err}")

                if runtime_type and runtime_type != "python3":
                    self._log(task, f"正在切换运行时内核类型至 {runtime_type}...")
                    try:
                        colab_bridge.switch_runtime_kernel(session_name, runtime_type, runtime_version=runtime_version)
                        self._log(task, f"已启动 {runtime_type} 内核。")
                    except Exception as kern_err:
                        self._log(task, f"[警告] 切换内核 {runtime_type} 失败（实例已创建，默认保留 Python 3）: {kern_err}")

                res_obj = {
                    "session_name": session_name,
                    "endpoint": rt_info.get("endpoint", ""),
                    "hardware": rt_info.get("hardware", ""),
                    "shape": rt_info.get("shape", ""),
                    "runtime_type": runtime_type,
                    "runtime_version": runtime_version,
                    "probed_vram_gb": round(probed_vram, 1) if probed_vram is not None else None,
                    "matched_target": matched,
                    "verified": hw_verified,
                    "drive_mounted": drive_mounted,
                    "note": note,
                    "attempts": idx,
                    "raw_output": created.get("output", ""),
                }
                with self._lock:
                    task.running = False
                    task.status = "success"
                    task.result = res_obj
                    self.total_finished_seq += 1
                    task.finished_seq = self.total_finished_seq
                self._emit_task(task)
                if notify_on_success:
                    notify_user_success(
                        "Colab Station · 运行时创建成功",
                        f"会话 [{session_name}] 已就绪！\n实际规格: {actual_desc}\n尝试次数: {idx}/{total_attempts}\n说明: {note}{drive_note}",
                    )
                return

            # 分配到非目标运行时且策略为自动释放并重创
            last_reason = reason
            self._log(task, f"分配到非目标运行时（{reason}），正在自动释放以停止计费...")
            try:
                colab_bridge.stop_runtime(session_name)
                self._log(task, f"已释放非目标运行时 [{session_name}]。")
            except Exception as stop_err:
                self._log(task, f"[警告] 自动释放失败，请手动检查会话列表: {stop_err}")

            if idx < total_attempts and not task.cancel_event.is_set():
                self._log(task, f"等待 {delay_sec} 秒后进行下一次重试...")
                task.cancel_event.wait(delay_sec)

        with self._lock:
            task.running = False
            task.status = "cancelled" if task.cancel_event.is_set() else "error"
            self.total_finished_seq += 1
            task.finished_seq = self.total_finished_seq
            task.error = (
                "用户已取消申请"
                if task.cancel_event.is_set()
                else f"已重试 {total_attempts} 次仍未获得目标运行时：{last_reason}"
            )
        self._log(task, f"申请结束: {task.error}")
        self._emit_task(task)


provision_manager = ProvisionTaskManager()
