# Colab Station — Windows 桌面端 Google Colab 管理中控台

基于 `Python FastAPI + pywebview (Windows WebView2)` 构建，原生直连 `google-colab-cli`，提供轻量、通用的多账号与多运行时桌面管理体验。

## 核心能力
- **毫秒级 CLI 环境检测与一键安装/升级**：通过本地 `uv tool` 元数据与账号配置离线秒级检测 `google-colab-cli`、`uv`、OpenSSH 与 SSH 密钥状态，支持界面内一键安装/升级及生成 `~/.ssh/id_ed25519` 密钥。
- **多账号与运行时调度**：支持添加、切换、重新授权与删除 Google 账号；支持按显卡型号创建运行时、配置重试次数、处理非目标显卡策略（自动释放重分配或保留）以及创建成功后桌面弹窗+提示音提醒；支持幽灵实例一键清零。
- **一键直连运行时**：
  - **网页直连**：调用 `colab url -s <name> --open` 直接在浏览器附着并打开对应运行时。
  - **本地 SSH 终端**：一键拉起 Windows Terminal / PowerShell 进入 `colab ssh -s <name>` 交互终端。
  - **原生 SSH 端口转发**：通过 `colab ssh --proxy-mode` 直接把远端端口映射到本机 `127.0.0.1:<local_port>`，无需 WSL。
- **控制台与自定义快捷指令**：内置 35 秒超时防假死引擎与 `nohup` 后台脱机启动及日志轮询；支持对快捷指令进行新增、编辑、删除及 JSON 批量导入/导出。
- **深浅双色主题切换**：支持全局深色模式与浅色模式一键切换并自动持久化。

## 快速启动
- **双击启动桌面窗口**：运行 `start_colab_manager.bat`
- **命令行启动桌面窗口**：
  ```powershell
  .\.venv\Scripts\python.exe run.py
  ```
- **仅浏览器模式**：
  ```powershell
  .\.venv\Scripts\python.exe run.py --web-only
  ```
