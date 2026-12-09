# Colab Station

<div align="center">

**Windows 桌面端 Google Colab 管理中控台**

基于 `Python FastAPI + pywebview (Windows Edge WebView2)` 与 `google-colab-cli` 构建的原生轻量级桌面应用，提供多账号切换、GPU/TPU 运行时调度、SSH 交互终端、Google Drive 静默挂载、端口转发与防休眠保活。

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?logo=windows&logoColor=white)](https://github.com/zhouyu-source/colab-station)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Releases](https://img.shields.io/github/v/release/zhouyu-source/colab-station?label=Download%20EXE&color=blue)](https://github.com/zhouyu-source/colab-station/releases)

</div>

---

## 目录

- [功能特性](#功能特性)
- [环境要求](#环境要求)
- [快速开始](#快速开始)
  - [方式一：直接下载桌面便携版（推荐）](#方式一直接下载桌面便携版推荐)
  - [方式二：从源码运行](#方式二从源码运行)
- [打包为单文件 EXE](#打包为单文件-exe)
- [项目结构](#项目结构)
- [配置与日志说明](#配置与日志说明)
- [测试](#测试)

---

## 功能特性

### 1. 运行时管理
- **账号配额与算力概览**：实时展示当前活跃 Google 账号、CCU 算力余额、当前每小时消耗速率与活跃分配数。
- **精细化运行时创建**：
  - 按当前账号实际可用权限动态过滤硬件加速器（`T4` / `L4` / `A100` / `H100` / `G4` / `TPU` 等）与 High-RAM 高内存可用状态。
  - 与 Colab 网页端同步运行时类型（`Python 3` / `R` / `Julia`）及运行时版本，选择硬件后自动生成 `<硬件>-XXXX` 会话名。
  - 针对 `A100` 提供“不要 40G 显存版本”筛选，支持**多任务并行申请**与**独立即时取消**、分配到非目标配置时的自动释放重试、创建成功后自动挂载 Google Drive 以及 Windows 桌面通知与提示音。
- **全生命周期会话操作与负载监视**：
  - **实时负载监视器**：每 5 秒自动探测已纳管运行时的 **CPU 利用率/核心数/负载/内存**、**GPU 核心利用率/显存占用/温度** 以及 **`/content` 硬盘空间占比**，基于持久 WebSocket 内核连接池极速采样并自动清理长期空闲的孤立冗余内核。
  - **单层异步 WS + AsyncSSH 端口转发与终端复用**：
    - 进程内通过单一 `/colab/ssh` 异步 WebSocket 与单层 `AsyncSSH` 连接原生多路复用全部本地端口转发与交互终端，彻底消除 `SSH-over-SSH` 双重嵌套、Windows 匿名管道瓶颈与 `HTTP 429` 并发冲突；遇 `HTTP 429` 或半死连接时自动通过 Jupyter 通道清理远端残留 `sshd:` 僵尸会话并重试恢复；
    - 针对大上下文 LLM API 场景默认开启 `zlib` 压缩、`8 MiB` SSH 窗口与 `1 MiB` 套接字缓冲，大幅降低长 Prompt 阻塞风险（也可通过 `COLAB_STATION_LEGACY_SSH=1` 切回 OpenSSH 兼容模式）；
    - 默认内置 `18080 -> 18080`（Qwen4 / PolyStrata）等常用转发预设，创建转发时列表即时展示“创建中”卡片，实例销毁或外部卸载时自动跟随关闭；
    - 一键唤起 Windows Terminal / PowerShell 交互终端，兼容修复 `google-colab-cli 0.8.0` 握手 `HTTP 403` 问题。
  - **Google Drive 挂载与安全清理**：支持一键静默挂载/卸载云盘与状态探测；提供**软重置运行时**（彻底清理 GPU 计算进程、残留 `sshd:` 子会话与外层后台服务并重置内核，严格保护系统守护进程）及**安全清空 `/content`**（执行前强制卸载云盘并保护挂载点）。
  - **防休眠保活**：后台定时发送保活心跳（间隔可在 `60 - 3600` 秒之间自定义）。
  - **CLI 与实时双向同步**：内置 `colab-station` 命令行接口及 SSE 事件推送，CLI 操作可毫秒级实时同步至桌面端界面。
  - 支持单个“销毁实例”、接管外部/网页实例及顶部一键“销毁所有实例”。

### 2. 控制台、本地脚本导入与内置部署脚本
- **持久 WebSocket 流式远程执行引擎**：向指定运行时的远程环境秒级投递 Bash 命令或 Python 脚本，支持实时流式日志输出、命令回显与历史结果保留（提供“自动清空结果”开关，默认保留历史）、手动中断、代理切换无损重连与 Cloudflare 隧道 URL 自动识别；日志输出框支持自由拖拽调整高度与鼠标框选复制。
- **本地脚本可视化导入与免上传执行**：自动发现本地 `.sh` / `.py` 脚本并智能配对配套 `.py` 文件，通过 Python AST 静态解析参数备注、默认值与快捷选项；填充到命令输入框后仍可直接手动修改参数并按修改后的命令同步执行。
- **开箱内置 `start_qwen4_l4_strata` 部署脚本**：已随源码与单文件 EXE 内置 Qwen4-35B-A3B（L4 GPU · PolyStrata CUDA 13 · 256K 上下文 · OpenAI/Anthropic 双协议）一键部署脚本，支持可视化配置 `--model`（默认 `UD-Q6_K_XL`，极速备选 `UD-IQ4_NL`）、`--ctx`（`128K` / `192K` / `256K`）、`--kv`（默认 `nvfp4`，可选 `q8_0` / `fp16`）、`--draft-opt`（默认 `on`，启用 106K 词表与 4-bit MTP Draft Head）、`--ple-direct`、`--hf-token`、`--api-key`、`--vision` 与 `--tunnel`。
- **自定义一键指令库**：支持新建、编辑、删除指令、将编辑器当前内容存为指令，以及 JSON 批量合并/覆盖导入与导出。

### 3. CLI 检测与一键安装
- **本地快速环境体检**：离线检查 `google-colab-cli`、`uv`、OpenSSH 客户端与 `~/.ssh/id_ed25519` SSH 密钥状态。
- **一键安装与密钥生成**：支持通过 `uv tool` 或 `pip --user` 在界面内安装/升级 `google-colab-cli` 并生成 Ed25519 SSH 密钥。

### 4. 多账号、安全边界与桌面交互体验
- **多账号管理**：支持添加新 Google 账号、切换活跃账号、重新授权与删除账号；过滤已清空账号后的空白占位状态；未登录时自动引导进入账号页并安全锁定依赖登录的操作按钮。
- **本地 API 安全加固**：服务启动时自动生成随机 `X-Colab-Token` 令牌（供桌面端与本机 CLI 自动认证），配合精准端口 `Origin` 校验与安全响应头，防止跨站或本机其他服务越权访问。
- **双色主题与托盘运行**：默认浅色模式，支持一键切换浅色/深色主题；窗口关闭时可选择最小化到系统托盘后台保留心跳与端口转发，或直接退出。

---

## 环境要求

- **操作系统**：Windows 10 / Windows 11（64 位），已安装 Microsoft Edge WebView2 运行时（Windows 11 默认内置）。
- **外部工具**（未安装时可在应用内“CLI 检测与安装”页面一键安装）：
  - `google-colab-cli`
  - OpenSSH 客户端（Windows 10/11 系统自带或可选功能）
- **源码运行 / 打包额外依赖**：Python `>= 3.11`。

---

## 快速开始

### 方式一：直接下载桌面便携版（推荐）

1. 前往 GitHub [Releases](https://github.com/zhouyu-source/colab-station/releases) 页面下载最新的 **`ColabStation.exe`**。
2. 双击运行即可打开桌面窗口（支持将其置于任意可写目录，配置 `config.json` 与运行日志 `app.log` 会保存在同级目录；若当前目录只读则自动回退到 `%LOCALAPPDATA%\ColabStation`）。
3. 命令行可选启动参数：

```powershell
# 默认端口（18765，冲突时自动分配可用端口）
.\ColabStation.exe

# 指定本地服务端口
.\ColabStation.exe --port 18800

# 仅启动本地后端服务并在默认浏览器中打开（不创建桌面窗口）
.\ColabStation.exe --web-only
```

### 方式二：从源码运行

1. 克隆仓库并安装依赖：

```powershell
git clone https://github.com/zhouyu-source/colab-station.git
cd colab-station

# 推荐使用 uv 创建虚拟环境并安装（或使用 pip）
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev,build]"
```

2. 启动应用：

```powershell
# 方式 A：直接双击或运行启动脚本（无控制台窗口）
.\start_colab_manager.bat

# 方式 B：命令行启动桌面窗口
.\.venv\Scripts\python.exe run.py

# 方式 C：仅在浏览器中打开
.\.venv\Scripts\python.exe run.py --web-only
```

---

## 打包为单文件 EXE

仓库已提供配置好的 PyInstaller 规格文件 [`ColabStation.spec`](ColabStation.spec)，安装 `pyinstaller` 后在项目根目录运行：

```powershell
.\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean ColabStation.spec
```

构建产物将输出在 `dist\ColabStation.exe`。

---

## 项目结构

```text
colab-station/
├── backend/
│   ├── __init__.py
│   ├── app_icon.py         # 闪电 SVG / 多尺寸 ICO 图标生成与解析
│   ├── async_ssh_tunnel.py # 单层异步 WebSocket + AsyncSSH 多路复用通道引擎
│   ├── cli.py              # colab-station 命令行接口与服务代理调度
│   ├── colab_bridge.py     # google-colab-cli 命令与远端配额/选项封装
│   ├── env_setup.py        # CLI、uv、OpenSSH 与本地账号状态检测及安装
│   ├── events.py           # SSE 实时事件广播器（CLI 与 UI 状态同步）
│   ├── keepalive.py        # 运行时防休眠后台心跳调度器
│   ├── local_scripts.py    # 本地/内置脚本发现、AST 参数解析与远端同步载荷构造
│   ├── provisioner.py      # 多任务并发申请、即时取消、规格校验与 Windows 通知
│   ├── safe_exec.py        # 持久 WebSocket 流式远程执行、软重置、清盘与负载采样
│   ├── server.py           # FastAPI REST API（含令牌鉴权）与前端静态资源服务
│   ├── settings.py         # 应用配置、路径（含 PyInstaller 冻结适配）与预设管理
│   ├── ssh_proxy_bridge.py # google-colab-cli SSH WebSocket 握手兼容桥接
│   └── tunnel_manager.py   # 端口转发与共享网关统一调度（优先单层 AsyncSSH，支持 OpenSSH 回退）
├── frontend/
│   ├── index.html          # 单页桌面控制台骨架与 SVG 图标库
│   ├── styles.css          # 浅色/深色双主题样式与自定义下拉组件
│   ├── app.js              # 前端交互状态机与生命周期控制
│   ├── favicon.ico         # 应用与窗口图标
│   └── favicon.svg         # 矢量闪电 Logo
├── scripts/
│   ├── start_qwen4_l4_strata.sh # 内置 Qwen4-35B-A3B (L4 · PolyStrata) 启动入口脚本
│   └── start_qwen4_l4_strata.py # 内置 Qwen4-35B-A3B 部署与推理服务拉起脚本
├── tests/
│   └── test_app.py         # 后端接口、配置迁移、调度器与前端约束单元测试
├── ColabStation.spec       # PyInstaller 单文件打包配置文件
├── pyproject.toml          # 项目元数据与依赖定义
├── run.py                  # 桌面端主入口（FastAPI + pywebview + pystray）
├── start_colab_manager.bat # Windows 源码一键静默启动脚本
└── .gitignore
```

---

## 配置与日志说明

- **`config.json`**：存储全局代理地址、自定义 `colab.exe` 路径、心跳间隔、主题偏好、关闭窗口动作、常用端口转发配置以及一键指令列表（首次修改设置或保存指令后在运行目录自动生成；文件损坏时自动备份为 `.corrupt.<ts>.bak` 并恢复默认配置）。
- **`.runtime_token`**：保存在 `%LOCALAPPDATA%\ColabStation\.runtime_token`，仅用于本机 CLI 自动认证当前运行中的本地后端服务。
- **`app.log`**：在无控制台模式下记录标准输出、错误流及启动异常详情。
- **Google 账号凭据**：全部由本机 `google-colab-cli` 管理（存储于用户目录 `~/.config/colab-cli/`），Colab Station 本身不持久化任何 OAuth Token 或密码。

---

## 测试

运行自动化单元测试套件（不触发真实云端分配）：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_app.py -q
```
