#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Qwen4-35B-A3B Colab L4 (22.5 GiB) PolyStrata (strata-poly CUDA 13) 256K 极速一键启动脚本
[方案 2 极速版: uv pip 并发装依赖 + 直拉 CUDA 13 引擎 + 跳过 140s SHA-256 + 直写 JSON 启动]

实测指标 (NVIDIA L4 23,034 MiB + 52 GiB RAM):
  • UD-Q6_K_XL (默认，高精推荐) : 搭配 --kv nvfp4 --draft-opt on，Total ~1129 tok/s，Decode ~59 tok/s，AIME24 ~96.7%
  • UD-IQ4_NL (极速备选)       : 显存更宽松，Total ~1291 tok/s，Decode ~71 tok/s
  • 引擎/依赖准备阶段          : 全部与模型下载并行，额外耗时 ≈ 1 秒（彻底绕过 setup.py）
  • API 协议                   : OpenAI (/v1/chat/completions) + Anthropic (/v1/messages) 双协议

用法示例:
  bash /content/drive/MyDrive/AI_Workstation/start_qwen4_l4_strata.sh --tunnel
  bash /content/drive/MyDrive/AI_Workstation/start_qwen4_l4_strata.sh --model UD-IQ4_NL --tunnel
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

# 基础 Hugging Face 加速环境变量（并发数在解析 --hf-token 后动态设定）
os.environ.setdefault("HF_XET_HIGH_PERFORMANCE", "1")
os.environ.setdefault("HF_HUB_ENABLE_HF_TRANSFER", "1")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")

DRIVE_DIR = Path("/content/drive/MyDrive/AI_Workstation")
DRIVE_CLOUDFLARED_CACHE = DRIVE_DIR / "bin/cloudflared"
CLOUDFLARED_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64"
CLOUDFLARED_BIN = Path("/usr/local/bin/cloudflared")

POLY_DIR = Path("/content/PolyStrata")
POLY_TERM_DIR = POLY_DIR / "terminal"
POLY_VENV_DIR = POLY_DIR / ".venv"
POLY_VENV_PY = POLY_VENV_DIR / "bin/python"
ENGINE_POLY_DIR = POLY_TERM_DIR / "engine-poly"
STRATA_POLY_EXE = ENGINE_POLY_DIR / "strata-poly"
STRATA_VISION_EXE = ENGINE_POLY_DIR / "strata-vision"
PACKS_ROOT = Path("/content/PolyStrata-data/packs")
MODEL_BASE_DIR = Path("/content/models/qwen4-35b-a3b")

POLY_RELEASE_API = "https://api.github.com/repos/simplexai-labs/PolyStrata/releases/latest"
CUDA_WHEELS = ["nvidia-cublas==13.0.2.14", "nvidia-cuda-runtime==13.0.96"]

T_START = time.monotonic()
LOG_LOCK = threading.Lock()


def elapsed_sec() -> int:
    return int(time.monotonic() - T_START)


def log(msg: str) -> None:
    with LOG_LOCK:
        print(f"[{time.strftime('%H:%M:%S')} | +{elapsed_sec():>3d}s] {msg}", flush=True)


def dir_size_gb(path: Path) -> float:
    if not path.exists():
        return 0.0
    total = 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total / (1024 ** 3)


def query_gpu_mem() -> str:
    try:
        return subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader"],
            text=True,
            timeout=5,
        ).strip()
    except Exception:
        return "N/A"


def install_venv_and_deps() -> None:
    if not (POLY_VENV_PY.is_file() and (POLY_VENV_DIR / "bin/pip").is_file()):
        if POLY_VENV_DIR.exists():
            shutil.rmtree(POLY_VENV_DIR, ignore_errors=True)
        uv_bin = shutil.which("uv")
        py312 = shutil.which("python3.12")
        if uv_bin:
            cmd = [uv_bin, "venv", "--seed", "--python", py312, str(POLY_VENV_DIR)] if py312 else [uv_bin, "venv", "--seed", str(POLY_VENV_DIR)]
            log("[通道 1] 使用 uv 秒建虚拟环境 ...")
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        else:
            py_bin = py312 or sys.executable
            r = subprocess.run([py_bin, "-m", "venv", str(POLY_VENV_DIR)], capture_output=True)
            if r.returncode != 0:
                subprocess.run("apt-get update -qq && apt-get install -y -qq python3-venv", shell=True, check=True)
                subprocess.run([py_bin, "-m", "venv", str(POLY_VENV_DIR)], check=True)

    # 检测关键依赖与 cu13 库是否已安装
    chk = subprocess.run(
        [str(POLY_VENV_PY), "-c", "import numpy, jinja2, regex, yaml, requests, PIL, psutil, nvidia.cu13"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if chk.returncode == 0:
        log("[通道 1] Python 依赖与 CUDA 13 运行时库已就绪，跳过安装")
        return

    req_file = POLY_TERM_DIR / "requirements.txt"
    uv_bin = shutil.which("uv")
    t0 = time.monotonic()
    if uv_bin:
        log("[通道 1] 使用 uv pip 极速并发安装依赖 + CUDA 13 库 ...")
        cmd = [uv_bin, "pip", "install", "--python", str(POLY_VENV_PY), "--quiet", "-r", str(req_file), *CUDA_WHEELS]
    else:
        log("[通道 1] 使用 pip 安装依赖 + CUDA 13 库 ...")
        cmd = [str(POLY_VENV_PY), "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r", str(req_file), *CUDA_WHEELS]
    subprocess.run(cmd, check=True)
    log(f"[通道 1] ✅ 依赖与 CUDA 13 运行时安装完成 ({time.monotonic() - t0:.1f}s)")


def fetch_strata_poly_engine() -> None:
    if STRATA_POLY_EXE.is_file() and os.access(STRATA_POLY_EXE, os.X_OK):
        log(f"[通道 1] strata-poly 引擎已就绪: {STRATA_POLY_EXE}")
        return

    t0 = time.monotonic()
    log("[通道 1] 查询并流式拉取最新 strata-poly CUDA 13 预编译引擎 ...")
    req = urllib.request.Request(POLY_RELEASE_API, headers={"User-Agent": "colab-l4-strata/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        rel = json.loads(resp.read().decode("utf-8"))

    asset_url = ""
    asset_name = ""
    for a in rel.get("assets", []):
        name = a.get("name", "")
        if name.startswith("strata-poly-linux-x64-cuda13-") and name.endswith(".tar.gz"):
            asset_url = a.get("browser_download_url", "")
            asset_name = name
            break
    if not asset_url:
        raise RuntimeError("未在 PolyStrata 最新 Release 中找到 strata-poly-linux-x64-cuda13-*.tar.gz")

    ENGINE_POLY_DIR.mkdir(parents=True, exist_ok=True)
    dl_req = urllib.request.Request(asset_url, headers={"User-Agent": "colab-l4-strata/1.0"})
    with urllib.request.urlopen(dl_req, timeout=120) as resp:
        with tarfile.open(fileobj=resp, mode="r|gz") as tf:
            tf.extractall(path=ENGINE_POLY_DIR)

    for exe in (STRATA_POLY_EXE, STRATA_VISION_EXE):
        if exe.is_file():
            exe.chmod(0o755)
    if not STRATA_POLY_EXE.is_file():
        raise RuntimeError(f"解压后未找到 {STRATA_POLY_EXE}")
    log(f"[通道 1] ✅ 引擎流式拉取与解压完成: {asset_name} ({time.monotonic() - t0:.1f}s)")


def prepare_polystrata_runtime() -> None:
    if not POLY_DIR.is_dir():
        log("[通道 1] 克隆 PolyStrata 仓库 -> /content/PolyStrata ...")
        subprocess.run(
            ["git", "clone", "--depth", "1", "https://github.com/simplexai-labs/PolyStrata.git", str(POLY_DIR)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
    else:
        log("[通道 1] PolyStrata 仓库已存在")

    # 虚拟环境装依赖 与 拉取引擎二进制 二级并行！
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as sub_ex:
        f_dep = sub_ex.submit(install_venv_and_deps)
        f_eng = sub_ex.submit(fetch_strata_poly_engine)
        f_dep.result()
        f_eng.result()
    log("[通道 1] ✅ PolyStrata 完整运行时准备就绪")


def download_models(model_quant: str) -> Path:
    sub_dir = MODEL_BASE_DIR / model_quant
    sub_dir.mkdir(parents=True, exist_ok=True)
    f1 = f"{model_quant}/Qwen4-35B-A3B-{model_quant}-00001-of-00002.gguf"
    f2 = f"{model_quant}/Qwen4-35B-A3B-{model_quant}-00002-of-00002.gguf"
    mm = "mmproj-BF16.gguf"

    targets = [
        (f1, MODEL_BASE_DIR / f1),
        (f2, MODEL_BASE_DIR / f2),
        (mm, MODEL_BASE_DIR / mm),
    ]
    pending = [name for name, path in targets if not path.is_file()]
    if not pending:
        log(f"[通道 2] 本地 NVMe 模型 ({model_quant}) 已完整存在，跳过下载")
    else:
        try:
            from huggingface_hub import hf_hub_download  # noqa: F401
        except ImportError:
            subprocess.run(
                [sys.executable, "-m", "pip", "install", "-q", "-U", "huggingface_hub", "hf_transfer"],
                check=True,
            )
        from huggingface_hub import hf_hub_download

        has_tok = bool(os.environ.get("HF_TOKEN"))
        workers = min(len(pending), 3 if has_tok else 2)
        rng = os.environ.get("HF_XET_NUM_CONCURRENT_RANGE_GETS", "8")
        log(f"[通道 2] 启动 {workers} 路并发 Xet({rng}-range, {'已认证HF_TOKEN' if has_tok else '匿名防限速'}) -> {MODEL_BASE_DIR}")
        stop_hb = threading.Event()

        def hb() -> None:
            while not stop_hb.wait(5.0):
                log(f"[通道 2] 并发下载进行中 ... 本地已落盘: {dir_size_gb(MODEL_BASE_DIR):.2f} GiB")

        hb_th = threading.Thread(target=hb, daemon=True)
        hb_th.start()

        def dl_one(fname: str) -> None:
            t0 = time.monotonic()
            log(f"[通道 2] -> 开始下载: {fname}")
            hf_hub_download(repo_id="unsloth/Qwen4-35B-A3B-GGUF", filename=fname, local_dir=str(MODEL_BASE_DIR))
            log(f"[通道 2] -> 下载完成: {fname} ({time.monotonic() - t0:.1f}s)")

        try:
            t0 = time.monotonic()
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(dl_one, f) for f in pending]
                for fut in concurrent.futures.as_completed(futs):
                    fut.result()
            log(f"[通道 2] ✅ 全部模型下载完成 ({time.monotonic() - t0:.1f}s)")
        finally:
            stop_hb.set()
            hb_th.join(timeout=1.0)

    mm_link = sub_dir / "mmproj-BF16.gguf"
    if not mm_link.exists():
        os.symlink(MODEL_BASE_DIR / mm, mm_link)
    return sub_dir


def prepare_and_start_tunnel(host: str, port: int, tunnel_log: Path) -> int:
    cf_bin = shutil.which("cloudflared")
    if cf_bin:
        cf_path = Path(cf_bin)
    elif CLOUDFLARED_BIN.is_file() and os.access(CLOUDFLARED_BIN, os.X_OK):
        cf_path = CLOUDFLARED_BIN
    elif DRIVE_CLOUDFLARED_CACHE.is_file():
        log("[通道 3] 从云盘缓存秒级恢复 cloudflared ...")
        shutil.copy2(DRIVE_CLOUDFLARED_CACHE, CLOUDFLARED_BIN)
        CLOUDFLARED_BIN.chmod(0o755)
        cf_path = CLOUDFLARED_BIN
    else:
        log("[通道 3] 下载官方 cloudflared 二进制 ...")
        urllib.request.urlretrieve(CLOUDFLARED_URL, CLOUDFLARED_BIN)
        CLOUDFLARED_BIN.chmod(0o755)
        cf_path = CLOUDFLARED_BIN

    subprocess.run(f"pkill -f 'cloudflared.*{host}:{port}' || true", shell=True)
    time.sleep(0.4)
    log(f"[通道 3] 前置拉起 cloudflared 公网隧道 -> http://{host}:{port} ...")
    with open(tunnel_log, "wb") as lf:
        proc = subprocess.Popen(
            [str(cf_path), "tunnel", "--no-autoupdate", "--url", f"http://{host}:{port}"],
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    return proc.pid


def prewarm_file(path: Path) -> None:
    if not path.is_file():
        return
    with open(path, "rb") as f:
        while f.read(64 * 1024 * 1024):
            pass


def find_cu13_lib_dir() -> str:
    cands = list(POLY_VENV_DIR.glob("lib/python*/site-packages/nvidia/cu13/lib"))
    if cands:
        return str(cands[0])
    return "/usr/local/cuda/lib64"


def probe_strata_poly_flags() -> str:
    """探测当前 strata-poly 二进制 --help 输出以安全适配新版本参数。"""
    env = dict(os.environ)
    cu13 = find_cu13_lib_dir()
    old_ld = env.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = f"{cu13}:{old_ld}" if old_ld else cu13
    try:
        res = subprocess.run(
            [str(STRATA_POLY_EXE), "--help"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env,
        )
        return (res.stdout or "") + "\n" + (res.stderr or "")
    except Exception:
        return ""


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Qwen4-35B-A3B Colab L4 PolyStrata 一键启动脚本"
    )
    parser.add_argument(
        "--tunnel",
        action="store_true",
        default=os.environ.get("ENABLE_TUNNEL") == "1",
        help="同步开启 cloudflared 公网隧道并打印公网 /v1 地址（默认关闭）",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("MODEL_QUANT", "UD-Q6_K_XL"),
        help="量化版本，默认 UD-Q6_K_XL（高精推荐，搭配 --kv nvfp4 Decode ~59 tok/s），可选 UD-IQ4_NL（极速 ~71 tok/s）",
    )
    parser.add_argument(
        "--ctx",
        type=int,
        default=int(os.environ.get("CTX", "262144")),
        help="上下文长度 (默认 262144 = 256K，可自己填写其他长度)",
    )
    parser.add_argument(
        "--hf-token",
        default=os.environ.get("HF_TOKEN", ""),
        help="Hugging Face 访问令牌 (传入可以防止触发限速)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("API_KEY", ""),
        help="API 访问密钥 (传入则使用指定密钥鉴权；留空则本次自动生成随机密钥)",
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("HOST", "127.0.0.1"),
        help="服务监听主机地址 (默认 127.0.0.1，仅本机与隧道访问；如需局域网直连可改 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", "18080")),
        help="服务监听端口号 (默认 18080，配合 SSH 端口转发或公网隧道使用)",
    )
    parser.add_argument(
        "--vram-reserve-mib",
        type=int,
        default=int(os.environ.get("VRAM_RESERVE_MIB", "768")),
        help="预留显存缓冲大小，单位 MiB (默认 768，显存紧张或 OOM 时可适当调高如 1024)",
    )
    parser.add_argument(
        "--vision",
        default=os.environ.get("VISION", "cpu"),
        choices=["cpu", "gpu", "no"],
        help="多模态视觉看图模块运行方式 (cpu: 默认跑在 CPU 不占显存; gpu: GPU 加速看图但占显存; no: 关闭看图仅纯文本)",
    )
    parser.add_argument(
        "--kv",
        default=os.environ.get("KV_CACHE", "nvfp4"),
        choices=["nvfp4", "q8_0", "fp16"],
        help="KV Cache 精度 (默认 nvfp4 省 45%% 显存，大幅缓解长上下文掉速; 可选 q8_0 或 fp16)",
    )
    parser.add_argument(
        "--draft-opt",
        default=os.environ.get("DRAFT_OPT", "on"),
        choices=["on", "off"],
        help="开启 Qwen4 106K 中英词表与 4-bit MTP Draft Head (on: 默认开启，省显存且中文提速 ~41%%; off: 关闭)",
    )
    parser.add_argument(
        "--ple-direct",
        action="store_true",
        default=os.environ.get("PLE_DIRECT") == "1",
        help="开启 --ple-direct 直接从磁盘读取 PLE(Engram) 表并移出显存预留（极端省内存时启用，默认关闭）",
    )
    args = parser.parse_args()

    # 统一应用 --hf-token 参数并按认证状态配置下载并发数
    clean_hf_token = str(args.hf_token or "").strip()
    if clean_hf_token:
        os.environ["HF_TOKEN"] = clean_hf_token
    os.environ.setdefault("HF_XET_NUM_CONCURRENT_RANGE_GETS", "32" if os.environ.get("HF_TOKEN") else "8")

    srv_log = Path(os.environ.get("LOG_FILE", "/tmp/polystrata_srv.log"))
    tunnel_log = Path(os.environ.get("TUNNEL_LOG", "/tmp/qwen4_l4_tunnel.log"))

    print("=" * 68, flush=True)
    log(f"🚀 Qwen4-35B-A3B ({args.model}) PolyStrata {args.ctx // 1024}K 极速版部署启动 ...")
    print("=" * 68, flush=True)

    # 清理占用端口与显存的旧服务（SIGTERM 后补 SIGKILL，防止 serve/server.py 残留占端口）
    subprocess.run(
        f"pkill -f 'llama-server.*{args.port}' || true; pkill -f 'serve/server.py' || true; pkill -f 'strata-poly' || true; "
        f"sleep 0.6; pkill -9 -f 'serve/server.py' || true; pkill -9 -f 'strata-poly' || true",
        shell=True,
    )
    time.sleep(0.5)

    api_key = str(args.api_key or "").strip() or ("sk-qwen4-" + secrets.token_urlsafe(24))
    tunnel_pid: int | None = None

    # 阶段 A: 三路并发 (PolyStrata运行时+uv装依赖+拉引擎 || 并发下载模型 || 前置拉起cloudflared)
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
        fut_rt = ex.submit(prepare_polystrata_runtime)
        fut_dl = ex.submit(download_models, args.model)
        fut_tun = ex.submit(prepare_and_start_tunnel, args.host, args.port, tunnel_log) if args.tunnel else None

        fut_rt.result()
        gguf_dir = fut_dl.result()
        if fut_tun is not None:
            tunnel_pid = fut_tun.result()

    # 阶段 B: 并行生成 tokenizer (~1s) + 强制预热 Engram 表进 52 GiB RAM (~4s)
    slug = args.model.lower()
    pack_dir = PACKS_ROOT / f"qwen4-{slug}"
    pack_dir.mkdir(parents=True, exist_ok=True)
    main_gguf = gguf_dir / f"Qwen4-35B-A3B-{args.model}-00001-of-00002.gguf"
    engram_gguf = gguf_dir / f"Qwen4-35B-A3B-{args.model}-00002-of-00002.gguf"
    mmproj_gguf = gguf_dir / "mmproj-BF16.gguf"

    def ensure_tokenizer() -> None:
        if (pack_dir / "tokenizer").is_dir():
            return
        log("[准备阶段] 极速提取 Qwen4 Tokenizer (~1s) ...")
        subprocess.run(
            [str(POLY_VENV_PY), str(POLY_TERM_DIR / "tools/strata_tokenizer.py"), "--gguf", str(main_gguf), "--out", str(pack_dir)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )

    log("[准备阶段] 并行提取 Tokenizer + 预热 10.73 GiB Engram 表至 RAM (MAJFL=+0) ...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f_tok = ex.submit(ensure_tokenizer)
        f_pw = ex.submit(prewarm_file, engram_gguf)
        f_tok.result()
        f_pw.result()
    log("[准备阶段] ✅ Tokenizer 与 Engram 内存预热完成")

    # 阶段 C: 直写 strata-qwen4-<slug>.json 并后台拉起 serve/server.py
    model_id = f"qwen4-35b-a3b-{slug}"
    cfg_path = POLY_TERM_DIR / f"strata-qwen4-{slug}.json"
    eng_log = POLY_TERM_DIR / f"strata-qwen4-{slug}.log"
    help_text = probe_strata_poly_flags()
    engine_args = [
        "--model", str(main_gguf),
        "--max-context", str(args.ctx),
        "--expert-profile", str(pack_dir / "expert-profile.txt"),
        "--conversation-cache-mib", "auto",
        "--vram-reserve-mib", str(args.vram_reserve_mib),
    ]
    enabled_opts: list[str] = []
    if args.kv != "fp16":
        if (not help_text) or ("--kv" in help_text):
            engine_args.extend(["--kv", args.kv])
            enabled_opts.append(f"kv={args.kv}")
        else:
            log(f"[启动阶段] ⚠️ 当前 strata-poly 版本不支持 --kv，已跳过 {args.kv}")
    if args.draft_opt == "on":
        draft_vocab = POLY_TERM_DIR / "data/draft_vocab.bin"
        if draft_vocab.is_file() and ((not help_text) or ("--draft-vocab-file" in help_text)):
            engine_args.extend(["--draft-vocab-file", str(draft_vocab)])
            enabled_opts.append("draft_vocab=106K")
        if (not help_text) or ("--draft-head-q4" in help_text):
            engine_args.append("--draft-head-q4")
            enabled_opts.append("draft_head=q4")
    if args.ple_direct:
        if (not help_text) or ("--ple-direct" in help_text):
            engine_args.append("--ple-direct")
            enabled_opts.append("ple_direct=on")
        else:
            log("[启动阶段] ⚠️ 当前 strata-poly 版本不支持 --ple-direct，已跳过")
    cfg: dict = {
        "exe": str(STRATA_POLY_EXE),
        "args": engine_args,
        "cwd": str(POLY_TERM_DIR),
        "tokenizer": str(pack_dir / "tokenizer"),
        "model_name": model_id,
        "display_name": f"Qwen4-35B-A3B {args.model}",
        "arch": "qwen4exp",
        "log": str(eng_log),
        "lib_dirs": [find_cu13_lib_dir()],
        "port": args.port,
        "gpu": 0,
        "gpus_asked": True,
        "host": args.host,
        "api_key": api_key,
        "open_browser": False,
        "parallel": 1,
        "args_written": list(engine_args),
    }
    if args.vision != "no" and STRATA_VISION_EXE.is_file() and mmproj_gguf.exists():
        cfg["vision"] = {
            "exe": str(STRATA_VISION_EXE),
            "mmproj": str(mmproj_gguf),
            "model": str(main_gguf),
            "gpu": args.vision == "gpu",
            "max_tokens": 300,
            "threads": 6,
        }

    cfg_path.write_text(json.dumps(cfg, indent=1), encoding="utf-8")

    opt_summary = f", {', '.join(enabled_opts)}" if enabled_opts else ""
    log(f"[启动阶段] 拉起 PolyStrata 服务 ({model_id}, ctx={args.ctx}, reserve={args.vram_reserve_mib}MiB{opt_summary}) ...")
    with open(srv_log, "wb") as lf:
        srv_proc = subprocess.Popen(
            [
                str(POLY_VENV_PY),
                str(POLY_TERM_DIR / "serve/server.py"),
                "--engine", "strata",
                "--config", str(cfg_path),
                "--port", str(args.port),
            ],
            cwd=str(POLY_TERM_DIR),
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )

    # 轮询 /health，每 4 秒打印显存加载心跳
    ready = False
    for i in range(1, 120):
        if srv_proc.poll() is not None:
            log("❌ PolyStrata 启动异常退出，最后 30 行日志:")
            print("\n".join(srv_log.read_text(errors="replace").splitlines()[-30:]), flush=True)
            sys.exit(1)
        code = 0
        try:
            with urllib.request.urlopen(f"http://{args.host}:{args.port}/health", timeout=2) as r:
                code = r.status
                if code == 200:
                    ready = True
                    break
        except Exception as e:
            code = getattr(e, "code", 0)
        if i % 2 == 1:
            log(f"[加载阶段] strata-poly 加载权重至 L4 VRAM 中: {query_gpu_mem()} (HTTP {code}) ...")
        time.sleep(2)

    if not ready:
        log(f"⚠️ 等待就绪超时 (240s)，请检查日志: {srv_log}")
        sys.exit(1)

    # 读取前置隧道公网地址
    public_url = ""
    if args.tunnel:
        for _ in range(20):
            if tunnel_log.is_file():
                m = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", tunnel_log.read_text(errors="replace"))
                if m:
                    public_url = m.group(0)
                    break
            time.sleep(1)

    total_s = elapsed_sec()
    ctx_k = args.ctx // 1024

    print("=" * 68, flush=True)
    print("✅ Qwen4-35B-A3B (PolyStrata CUDA 13 极速版) 部署完成并已就绪！", flush=True)
    print("-" * 68, flush=True)
    print(f"⏱  本次部署总耗时 : {total_s // 60} 分 {total_s % 60} 秒 ({total_s}s)", flush=True)
    print(f"🖥  进程与显存状态 : PID={srv_proc.pid} | GPU={query_gpu_mem()} | 日志={srv_log}", flush=True)
    print("-" * 68, flush=True)
    print("🔌 Agent 接入参数清单 (直接复制到客户端即可):", flush=True)
    print(f"  • 本地地址端口  : http://{args.host}:{args.port}/v1  (Colab Station SSH 转发后本地同地址)", flush=True)
    if args.tunnel:
        if public_url:
            print(f"  • 公网隧道地址  : {public_url}/v1  (PID={tunnel_pid}, 日志={tunnel_log})", flush=True)
        else:
            print(f"  • 公网隧道地址  : ⚠️ 暂未获取到 URL，请检查日志: {tunnel_log}", flush=True)
    else:
        print("  • 公网隧道地址  : 未开启 (如需公网访问请追加 --tunnel 参数)", flush=True)
    print("  • API 协议      : OpenAI (/v1/chat/completions) + Anthropic (/v1/messages) 原生双协议", flush=True)
    print(f"  • 模型名称      : {model_id}", flush=True)
    kv_desc = "NVFP4-G16 KV" if args.kv == "nvfp4" else ("Q8_0 KV" if args.kv == "q8_0" else "无损 FP16 KV")
    print(f"  • 上下文长度    : {args.ctx} ({ctx_k}K tokens，{kv_desc} + 8 GiB RAM 多对话缓存)", flush=True)
    print(f"  • API Key       : {api_key or '<未启用鉴权>'}", flush=True)
    print('  • 思考档位      : 原生支持思考模式；API 按次可调 reasoning_effort: "off" | "low" | "high" | "xhigh"', flush=True)
    print("=" * 68 + "\n", flush=True)


if __name__ == "__main__":
    main()
