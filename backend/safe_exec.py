# -*- coding: utf-8 -*-
"""超时防假死远程执行引擎与 nohup 后台任务日志追踪。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time
from typing import Any

from .colab_bridge import adopt_runtime, sync_session_files
from .settings import build_subprocess_env, resolve_colab_exe

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")


def _kill_proc_tree(proc: subprocess.Popen) -> None:
    try:
        proc.kill()
    except Exception:
        pass
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
        except Exception:
            pass


def exec_safe(
    session_name: str,
    code: str,
    language: str = "python",
    timeout: int = 35,
    retries: int = 3,
) -> dict[str, Any]:
    """
    通过 `colab exec -s <session> -f <tmp.py>` 执行短脚本，内置超时强杀与自动重试，
    彻底避免 google-colab-cli 0.8.0 WebSocket 非守护线程永久卡死。
    """
    colab_exe = resolve_colab_exe()
    if not colab_exe:
        raise RuntimeError("尚未安装 google-colab-cli (colab.exe)")

    sync_session_files(session_name)

    if language == "bash":
        py_payload = (
            "import subprocess, sys\n"
            f"cmd = {code!r}\n"
            "p = subprocess.run(cmd, shell=True, text=True, capture_output=True)\n"
            "if p.stdout:\n"
            "    print(p.stdout, end='')\n"
            "if p.stderr:\n"
            "    print(p.stderr, end='', file=sys.stderr)\n"
            "if p.returncode != 0:\n"
            "    sys.exit(p.returncode)\n"
        )
    else:
        py_payload = code

    with tempfile.NamedTemporaryFile("w", suffix=".py", encoding="utf-8", delete=False) as tf:
        tf.write(py_payload)
        tmp_path = tf.name

    env = build_subprocess_env()
    last_err = ""
    t0 = time.time()
    try:
        for attempt in range(1, max(1, retries) + 1):
            proc = subprocess.Popen(
                [colab_exe, "exec", "-s", session_name, "-f", tmp_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=CREATE_NO_WINDOW,
            )
            try:
                out, err = proc.communicate(timeout=timeout)
                rc = proc.returncode
                if rc == 0:
                    urls = _TUNNEL_URL_RE.findall(out + "\n" + err)
                    return {
                        "ok": True,
                        "returncode": 0,
                        "stdout": out,
                        "stderr": err,
                        "elapsed_sec": round(time.time() - t0, 2),
                        "attempts": attempt,
                        "detected_tunnel_url": urls[-1] if urls else None,
                    }
                last_err = (err or out or f"rc={rc}").strip()
                # 若遇到 401/连接中断，尝试自动刷新 Token 后再重试
                if attempt < retries and any(k in last_err for k in ("401", "Connection was lost", "SSL", "EOF")):
                    try:
                        adopt_runtime(session_name=session_name)
                    except Exception:
                        pass
            except subprocess.TimeoutExpired:
                _kill_proc_tree(proc)
                last_err = f"执行超过 {timeout}s 已强杀（防 CLI 假死）"
            if attempt < retries:
                time.sleep(2.0)

        return {
            "ok": False,
            "returncode": -1,
            "stdout": "",
            "stderr": last_err,
            "elapsed_sec": round(time.time() - t0, 2),
            "attempts": retries,
            "detected_tunnel_url": None,
        }
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass


def launch_background_task(
    session_name: str,
    bash_command: str,
    log_path: str = "/tmp/colab_station_task.log",
) -> dict[str, Any]:
    """通过 nohup 在远端脱机启动长耗时脚本，1~3 秒内立即返回，避免阻塞连接。"""
    py_code = f"""
import subprocess, time
cmd = {bash_command!r}
log_path = {log_path!r}
wrapped = f"nohup bash -lc {{cmd!r}} > {{log_path!r}} 2>&1 </dev/null & echo PID=$!"
p = subprocess.run(wrapped, shell=True, text=True, capture_output=True)
print(p.stdout.strip())
if p.stderr.strip():
    print(p.stderr.strip())
"""
    res = exec_safe(session_name, py_code, language="python", timeout=30, retries=3)
    pid = None
    m = re.search(r"PID=(\d+)", res.get("stdout", ""))
    if m:
        pid = int(m.group(1))
    res["pid"] = pid
    res["log_path"] = log_path
    return res


def tail_remote_log(
    session_name: str,
    log_path: str = "/tmp/colab_station_task.log",
    lines: int = 80,
) -> dict[str, Any]:
    """安全拉取远端日志末尾，并自动探测是否已生成 Cloudflare 隧道链接。"""
    py_code = f"""
import collections, os
p = {log_path!r}
n = {int(lines)}
if not os.path.exists(p):
    print("(日志文件尚未生成:", p, ")")
else:
    size = os.path.getsize(p)
    if size == 0:
        print("(日志文件已创建但暂无输出内容:", p, ")")
    else:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            tail_lines = list(collections.deque(f, maxlen=n))
        content = "".join(tail_lines)
        if not content.strip():
            print("(日志文件暂无可见文本内容，当前大小:", size, "字节)")
        else:
            print(content, end="" if content.endswith("\\n") else "\\n")
"""
    res = exec_safe(session_name, py_code, language="python", timeout=20, retries=2)
    res["log_path"] = log_path
    return res


_METRICS_REMOTE_SCRIPT = """
import json
import os
import shutil
import subprocess
import time

def read_cpu_times():
    with open("/proc/stat", "r", encoding="utf-8") as f:
        parts = f.readline().split()
    vals = [int(x) for x in parts[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    total = sum(vals)
    return idle, total

cpu_pct = 0.0
try:
    i1, t1 = read_cpu_times()
    time.sleep(0.3)
    i2, t2 = read_cpu_times()
    dt = t2 - t1
    di = i2 - i1
    if dt > 0:
        cpu_pct = max(0.0, min(100.0, (1.0 - (di / dt)) * 100.0))
except Exception:
    cpu_pct = 0.0

load_1m = 0.0
try:
    load_1m = round(os.getloadavg()[0], 2)
except Exception:
    load_1m = 0.0

cores = os.cpu_count() or 1

mem_total_gb = 0.0
mem_used_gb = 0.0
mem_pct = 0.0
try:
    info = {}
    with open("/proc/meminfo", "r", encoding="utf-8") as f:
        for line in f:
            if ":" in line:
                k, v = line.split(":", 1)
                info[k.strip()] = int(v.strip().split()[0])
    total_kb = info.get("MemTotal", 0)
    avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
    if total_kb > 0:
        used_kb = max(0, total_kb - avail_kb)
        mem_total_gb = round(total_kb / (1024 * 1024), 2)
        mem_used_gb = round(used_kb / (1024 * 1024), 2)
        mem_pct = round(used_kb * 100.0 / total_kb, 1)
except Exception:
    pass

mount_path = "/content" if os.path.exists("/content") else "/"
du = shutil.disk_usage(mount_path)
gb = 1024 ** 3
disk_total = round(du.total / gb, 2)
disk_used = round(du.used / gb, 2)
disk_free = round(du.free / gb, 2)
disk_pct = round((du.used * 100.0 / du.total) if du.total else 0.0, 1)

gpus = []
try:
    p = subprocess.run(
        [
            "nvidia-smi",
            "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
            "--format=csv,noheader,nounits",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if p.returncode == 0 and p.stdout.strip():
        for row in p.stdout.strip().splitlines():
            cols = [c.strip() for c in row.split(",")]
            if len(cols) >= 4:
                def _num(s):
                    try:
                        return float(s)
                    except Exception:
                        return 0.0
                m_used = _num(cols[2])
                m_total = _num(cols[3])
                m_pct = round((m_used * 100.0 / m_total) if m_total > 0 else 0.0, 1)
                temp = _num(cols[4]) if len(cols) >= 5 else None
                gpus.append({
                    "name": cols[0],
                    "util_pct": round(_num(cols[1]), 1),
                    "mem_used_mb": round(m_used, 1),
                    "mem_total_mb": round(m_total, 1),
                    "mem_pct": m_pct,
                    "temp_c": round(temp, 0) if temp is not None and temp > 0 else None,
                })
except Exception:
    pass

payload = {
    "collected_at": time.time(),
    "cpu": {"percent": round(cpu_pct, 1), "cores": cores, "load_1m": load_1m},
    "memory": {"used_gb": mem_used_gb, "total_gb": mem_total_gb, "percent": mem_pct},
    "gpu": {"available": bool(gpus), "items": gpus},
    "disk": {
        "mount": mount_path,
        "used_gb": disk_used,
        "total_gb": disk_total,
        "free_gb": disk_free,
        "percent": disk_pct,
    },
}
print("__METRICS_JSON__:" + json.dumps(payload, ensure_ascii=False))
""".strip()


def collect_runtime_metrics(session_name: str) -> dict[str, Any]:
    """实时采集指定 Colab 运行时的 CPU、GPU、内存与硬盘占用情况。"""
    clean = str(session_name or "").strip()
    if not clean:
        raise ValueError("session_name 不能为空")

    res = exec_safe(clean, _METRICS_REMOTE_SCRIPT, language="python", timeout=15, retries=1)
    if not res.get("ok"):
        raise RuntimeError(res.get("stderr") or "采集远端资源负载失败")

    stdout = res.get("stdout") or ""
    for line in reversed(stdout.splitlines()):
        s = line.strip()
        if s.startswith("__METRICS_JSON__:"):
            raw = s[len("__METRICS_JSON__:") :].strip()
            data = json.loads(raw)
            data["session_name"] = clean
            data["elapsed_sec"] = res.get("elapsed_sec")
            return data

    raise RuntimeError(f"未能解析远端资源采样结果: {stdout[:200]}")
