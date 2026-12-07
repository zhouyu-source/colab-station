# -*- coding: utf-8 -*-
"""本地脚本发现、配套 .py 自动识别、AST 参数解析与远端同步执行载荷构造。"""

from __future__ import annotations

import ast
import base64
import hashlib
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any, Callable

from .settings import APP_ROOT, BUILTIN_SCRIPTS_DIR

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_MAX_SCRIPT_BYTES = 5 * 1024 * 1024  # 单脚本最大 5 MiB，防止误选超大二进制文件
_SH_PY_REF_RE = re.compile(r"""(?:["']([^"'\n]*?\.py)["']|(?<!\S)([^\s"'`;&|<>]*?\.py)(?!\S))""")
_BUILTIN_PROJECT_PY = {"run.py", "setup.py", "conftest.py"}

_file_dialog_handler: Callable[[str, str], str | None] | None = None


def set_file_dialog_handler(handler: Callable[[str, str], str | None] | None) -> None:
    """可选注册桌面端（pywebview）原生文件选择对话框回调。"""
    global _file_dialog_handler
    _file_dialog_handler = handler


def _default_search_dirs() -> list[Path]:
    """返回默认扫描本地脚本的候选目录（优先内置 scripts、外部 scripts/dist 与应用根目录，去重保序）。"""
    dirs: list[Path] = []
    for cand in (BUILTIN_SCRIPTS_DIR, APP_ROOT / "scripts", APP_ROOT / "dist", APP_ROOT):
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in dirs:
            dirs.append(resolved)
    return dirs


def _resolve_script_file(raw_path: str) -> Path | None:
    """解析本地脚本路径；若不存在（如单文件 EXE 重启后旧 _MEIPASS 路径失效），自动回落到内置 scripts 目录。"""
    p = Path(raw_path).expanduser()
    if p.is_file():
        return p.resolve()
    name = p.name
    if name:
        builtin_cand = BUILTIN_SCRIPTS_DIR / name
        if builtin_cand.is_file():
            return builtin_cand.resolve()
    return None


def find_companion_py(sh_path: Path) -> Path | None:
    """根据 .sh 脚本内容或同目录同名规则，自动查找配套的本地 .py 文件。"""
    if sh_path.suffix.lower() != ".sh" or not sh_path.is_file():
        return None
    parent = sh_path.parent
    try:
        text = sh_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""

    # 1. 优先解析 .sh 中引用的 *.py 文件名，并在同目录或相对路径中定位
    for m in _SH_PY_REF_RE.finditer(text):
        raw_ref = (m.group(1) or m.group(2) or "").strip()
        if not raw_ref:
            continue
        ref_name = Path(raw_ref.replace("\\", "/")).name
        if ref_name:
            same_dir_cand = parent / ref_name
            if same_dir_cand.is_file():
                return same_dir_cand.resolve()
        rel_cand = parent / raw_ref
        if rel_cand.is_file():
            return rel_cand.resolve()

    # 2. 回退匹配同目录同名 .py（如 foo.sh -> foo.py）
    sibling = parent / f"{sh_path.stem}.py"
    if sibling.is_file():
        return sibling.resolve()
    return None


def _eval_ast_default(node: ast.AST | None) -> Any:
    """安全静态求值 argparse default 表达式（支持常量、os.environ.get 与 int/float/str 包装）。"""
    if node is None:
        return None
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        val = _eval_ast_default(node.operand)
        if isinstance(val, (int, float)):
            return -val if isinstance(node.op, ast.USub) else +val
        return None
    if isinstance(node, ast.List):
        return [_eval_ast_default(e) for e in node.elts]
    if isinstance(node, ast.Tuple):
        return [_eval_ast_default(e) for e in node.elts]
    if isinstance(node, ast.Compare):
        # 例如 os.environ.get("ENABLE_TUNNEL") == "1" 默认按 False 处理
        return False
    if isinstance(node, ast.Call):
        func_name = ""
        if isinstance(node.func, ast.Name):
            func_name = node.func.id
        elif isinstance(node.func, ast.Attribute):
            func_name = node.func.attr

        # os.environ.get("KEY", "DEFAULT") / os.getenv("KEY", "DEFAULT")
        if func_name in ("get", "getenv"):
            if len(node.args) >= 2:
                return _eval_ast_default(node.args[1])
            for kw in node.keywords:
                if kw.arg == "default":
                    return _eval_ast_default(kw.value)
            return None

        # int(...) / float(...) / str(...) / bool(...)
        if func_name in ("int", "float", "str", "bool") and node.args:
            inner = _eval_ast_default(node.args[0])
            if inner is None:
                return None
            try:
                if func_name == "int":
                    return int(inner)
                if func_name == "float":
                    return float(inner)
                if func_name == "str":
                    return str(inner)
                if func_name == "bool":
                    return bool(inner)
            except (TypeError, ValueError):
                return inner
    return None


def _eval_ast_str(node: ast.AST | None) -> str:
    if node is None:
        return ""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _eval_ast_str(node.left) + _eval_ast_str(node.right)
    return ""


def _extract_suggestions(
    flag: str,
    kind: str,
    default_val: Any,
    help_text: str,
    docstring: str,
) -> list[dict[str, str]]:
    """从 help 文本、docstring 示例及常见上下文长度习惯中提取快捷选项建议。"""
    items: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(val: Any, label: str | None = None) -> None:
        sval = str(val).strip()
        if not sval or sval in seen:
            return
        seen.add(sval)
        items.append({"value": sval, "label": label or sval})

    if kind == "int" and ("ctx" in flag.lower() or "context" in flag.lower()):
        # 优先解析 help 文本中显式列出的上下文长度数值（>= 4096），否则使用默认常用档位
        help_nums = sorted({
            int(m.group(0))
            for m in re.finditer(r"\b\d{4,7}\b", help_text)
            if int(m.group(0)) >= 4096
        })
        presets = help_nums if len(help_nums) >= 2 else [131072, 196608, 262144]
        if isinstance(default_val, int) and default_val > 0 and default_val not in presets:
            presets.append(default_val)
            presets.sort()
        for v in presets:
            lbl = f"{v // 1024}K ({v})" if v % 1024 == 0 and v >= 1024 else str(v)
            _add(v, lbl)
        return items

    if kind in ("str", "int", "float"):
        if default_val not in (None, ""):
            _add(default_val)

        # 从 docstring 用法示例提取，例如 `--model UD-Q4_K_XL`
        esc_flag = re.escape(flag)
        for m in re.finditer(rf"{esc_flag}(?:\s+|=)([A-Za-z0-9_.:/@+-]+)", docstring + "\n" + help_text):
            cand = m.group(1).strip(".,;)")
            if cand and not cand.startswith("-"):
                _add(cand)

        # 从 help 文本提取常见量化/标识名（如默认 UD-IQ4_XS; 高精可选 UD-Q4_K_XL）
        for m in re.finditer(r"(?:可选|推荐|默认|例如|如|支持)[：:\s]*([A-Za-z0-9_./:+ -]{2,64})", help_text):
            seg = m.group(1)
            for tok in re.findall(r"\b[A-Za-z][A-Za-z0-9_.-]{2,}\b", seg):
                if tok.lower() in ("default", "true", "false", "none", "optional"):
                    continue
                _add(tok)

        # 扫描 docstring 独立列表行中的量化标识（例如行首 `• UD-IQ4_XS` / `- UD-Q4_K_XL`）
        if "model" in flag.lower() or "quant" in flag.lower():
            for m in re.finditer(r"(?m)^\s*[•*-]\s+([A-Za-z0-9]+-[A-Za-z0-9_.-]+)", docstring):
                _add(m.group(1))

    # 仅保留有意义的候选（至少 2 个选项才显示快捷芯片，避免单个默认值重复冗余）
    if len(items) < 2:
        return []
    return items[:12]


def parse_python_script_params(py_path: Path) -> tuple[list[dict[str, Any]], str]:
    """通过 Python AST 安全静态解析脚本中的 argparse 参数与简介（绝不执行脚本）。"""
    source = py_path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(source, filename=str(py_path))
    except SyntaxError:
        return [], ""

    docstring = ast.get_docstring(tree) or ""
    first_line = next((ln.strip() for ln in docstring.splitlines() if ln.strip()), "")
    params: list[dict[str, Any]] = []
    seen_flags: set[str] = set()

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not (isinstance(node.func, ast.Attribute) and node.func.attr == "add_argument"):
            continue

        flags: list[str] = []
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                flags.append(arg.value.strip())
        opt_flags = [f for f in flags if f.startswith("-")]
        if not opt_flags:
            continue
        # 优先取双横杠长选项（如 --model）
        primary = next((f for f in opt_flags if f.startswith("--")), opt_flags[0])
        if primary in seen_flags:
            continue
        seen_flags.add(primary)

        kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg}
        action_val = _eval_ast_default(kw_map.get("action"))
        action_name = str(action_val or "")
        if not action_name and kw_map.get("action") is not None:
            act_node = kw_map["action"]
            if isinstance(act_node, ast.Attribute):
                action_name = act_node.attr
            elif isinstance(act_node, ast.Name):
                action_name = act_node.id

        default_val = _eval_ast_default(kw_map.get("default"))
        help_text = _eval_ast_str(kw_map.get("help")).strip()
        required = bool(_eval_ast_default(kw_map.get("required")))

        raw_choices = _eval_ast_default(kw_map.get("choices"))
        choices: list[str] = []
        if isinstance(raw_choices, list):
            choices = [str(x) for x in raw_choices if x is not None]

        type_node = kw_map.get("type")
        type_name = ""
        if isinstance(type_node, ast.Name):
            type_name = type_node.id
        elif isinstance(type_node, ast.Attribute):
            type_name = type_node.attr

        kind = "str"
        if action_name in ("store_true", "store_false", "BooleanOptionalAction"):
            kind = "bool"
            if default_val is None:
                default_val = action_name == "store_false"
            else:
                default_val = bool(default_val)
        elif choices:
            kind = "choice"
        elif type_name == "int" or (isinstance(default_val, int) and not isinstance(default_val, bool)):
            kind = "int"
        elif type_name == "float" or isinstance(default_val, float):
            kind = "float"

        suggestions = [] if choices else _extract_suggestions(primary, kind, default_val, help_text, docstring)
        params.append(
            {
                "flag": primary,
                "aliases": opt_flags,
                "name": primary.lstrip("-"),
                "kind": kind,  # bool | choice | int | float | str
                "action": action_name,
                "default": default_val,
                "choices": choices,
                "suggestions": suggestions,
                "help": help_text,
                "required": required,
            }
        )

    return params, first_line


def parse_shell_script_params(sh_path: Path) -> list[dict[str, Any]]:
    """对纯 .sh 脚本做轻量静态参数扫描（匹配 case 分支里的 --flag）。"""
    try:
        text = sh_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    params: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in re.finditer(r"(?m)^\s*(--[a-zA-Z0-9][a-zA-Z0-9_-]*)(?:\|\-[a-zA-Z0-9])?\s*\)", text):
        flag = m.group(1)
        if flag in seen or flag in ("--help", "--version"):
            continue
        seen.add(flag)
        # 粗判该 case 分支是否消费下一个参数 $2 / shift 2
        tail = text[m.end() : m.end() + 180]
        takes_val = bool(re.search(r"\$2|\bshift\s+2\b", tail))
        params.append(
            {
                "flag": flag,
                "aliases": [flag],
                "name": flag.lstrip("-"),
                "kind": "str" if takes_val else "bool",
                "action": "" if takes_val else "store_true",
                "default": "" if takes_val else False,
                "choices": [],
                "suggestions": [],
                "help": "",
                "required": False,
            }
        )
    return params


def inspect_local_script(
    script_path: str,
    companion_py_path: str | None = None,
) -> dict[str, Any]:
    """校验本地脚本路径、自动识别配套 .py 并解析全部支持的 CLI 参数。"""
    raw = str(script_path or "").strip()
    if not raw:
        raise ValueError("本地脚本路径不能为空")
    resolved_p = _resolve_script_file(raw)
    if resolved_p is None:
        raise FileNotFoundError(f"未找到本地脚本文件: {raw}")
    p = resolved_p
    suffix = p.suffix.lower()
    if suffix not in (".sh", ".py"):
        raise ValueError("仅支持导入 .sh 或 .py 本地脚本文件")

    comp_path: Path | None = None
    raw_comp = str(companion_py_path or "").strip()
    if raw_comp:
        resolved_cp = _resolve_script_file(raw_comp)
        if resolved_cp is None:
            raise FileNotFoundError(f"未找到配套 Python 文件: {raw_comp}")
        if resolved_cp.suffix.lower() != ".py":
            raise ValueError("配套脚本必须为 .py 文件")
        comp_path = resolved_cp
    elif suffix == ".sh":
        comp_path = find_companion_py(p)

    params: list[dict[str, Any]] = []
    description = ""
    if suffix == ".py":
        params, description = parse_python_script_params(p)
    else:
        if comp_path is not None:
            params, description = parse_python_script_params(comp_path)
        sh_params = parse_shell_script_params(p)
        existing = {x["flag"] for x in params}
        for sp in sh_params:
            if sp["flag"] not in existing:
                params.append(sp)

    suggested_name = p.stem
    return {
        "script_path": str(p),
        "script_name": p.name,
        "script_type": "bash" if suffix == ".sh" else "python",
        "companion_py_path": str(comp_path) if comp_path else "",
        "companion_py_name": comp_path.name if comp_path else "",
        "suggested_name": suggested_name,
        "description": description,
        "params": params,
    }


def discover_local_scripts() -> list[dict[str, Any]]:
    """自动扫描内置 scripts、应用目录与 dist 目录中的本地 .sh / .py 脚本并智能配对（同名优先内置）。"""
    found: list[dict[str, Any]] = []
    seen_files: set[Path] = set()
    seen_names: set[str] = set()
    paired_pys: set[Path] = set()
    builtin_root = BUILTIN_SCRIPTS_DIR.resolve() if BUILTIN_SCRIPTS_DIR.is_dir() else None

    for base_dir in _default_search_dirs():
        # 第一轮优先收集 .sh 并配对同目录 .py
        for sh_file in sorted(base_dir.glob("*.sh")):
            r_sh = sh_file.resolve()
            if r_sh in seen_files or r_sh.name.lower() in seen_names:
                continue
            seen_files.add(r_sh)
            seen_names.add(r_sh.name.lower())
            comp = find_companion_py(r_sh)
            if comp is not None:
                paired_pys.add(comp)
                seen_names.add(comp.name.lower())
            try:
                info = inspect_local_script(str(r_sh), str(comp) if comp else None)
                info["param_count"] = len(info.get("params") or [])
                info["builtin"] = bool(builtin_root and r_sh.is_relative_to(builtin_root))
                found.append(info)
            except Exception:
                continue

        # 第二轮收集独立的 .py 脚本（排除已配对的和项目入口文件）
        for py_file in sorted(base_dir.glob("*.py")):
            r_py = py_file.resolve()
            if (
                r_py in seen_files
                or r_py in paired_pys
                or r_py.name.lower() in _BUILTIN_PROJECT_PY
                or r_py.name.lower() in seen_names
            ):
                continue
            seen_files.add(r_py)
            seen_names.add(r_py.name.lower())
            try:
                info = inspect_local_script(str(r_py))
                info["param_count"] = len(info.get("params") or [])
                info["builtin"] = bool(builtin_root and r_py.is_relative_to(builtin_root))
                found.append(info)
            except Exception:
                continue

    return found


def browse_local_script_file(kind: str = "script") -> dict[str, Any]:
    """弹出 Windows 原生文件选择对话框，返回用户选中的本地脚本绝对路径。"""
    clean_kind = "python" if str(kind).lower() == "python" else "script"
    initial_dirs = _default_search_dirs()
    initial_dir = str(initial_dirs[0]) if initial_dirs else str(Path.home())

    if _file_dialog_handler is not None:
        try:
            picked = _file_dialog_handler(clean_kind, initial_dir)
            return {"cancelled": not bool(picked), "path": picked or ""}
        except Exception:
            pass

    if os.name != "nt":
        raise RuntimeError("原生文件选择器仅支持在 Windows 环境下弹出，请直接输入本地脚本路径。")

    filter_str = (
        "Python 脚本 (*.py)|*.py|所有文件 (*.*)|*.*"
        if clean_kind == "python"
        else "本地脚本 (*.sh;*.py)|*.sh;*.py|Shell 脚本 (*.sh)|*.sh|Python 脚本 (*.py)|*.py|所有文件 (*.*)|*.*"
    )
    title_str = "选择配套 Python (.py) 脚本" if clean_kind == "python" else "选择本地脚本 (.sh / .py)"
    ps_init = initial_dir.replace("'", "''")
    ps_filter = filter_str.replace("'", "''")
    ps_title = title_str.replace("'", "''")

    ps_script = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8\n"
        "Add-Type -AssemblyName System.Windows.Forms\n"
        "$owner = New-Object System.Windows.Forms.Form\n"
        "$owner.TopMost = $true\n"
        "$owner.StartPosition = 'CenterScreen'\n"
        "$dlg = New-Object System.Windows.Forms.OpenFileDialog\n"
        f"$dlg.Title = '{ps_title}'\n"
        f"$dlg.Filter = '{ps_filter}'\n"
        f"$dlg.InitialDirectory = '{ps_init}'\n"
        "$dlg.Multiselect = $false\n"
        "if ($dlg.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {\n"
        "  Write-Output $dlg.FileName\n"
        "}\n"
        "$owner.Dispose()\n"
    )
    encoded = base64.b64encode(ps_script.encode("utf-16-le")).decode("ascii")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-STA", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        creationflags=CREATE_NO_WINDOW,
    )
    picked = (proc.stdout or "").strip()
    if proc.returncode != 0 and not picked:
        err = (proc.stderr or "").strip()
        raise RuntimeError(f"打开文件选择器失败: {err or f'exit={proc.returncode}'}")
    return {"cancelled": not bool(picked), "path": picked}


def build_cli_args(
    params_schema: list[dict[str, Any]],
    script_args: dict[str, Any] | None = None,
    extra_args: str = "",
) -> list[str]:
    """根据参数 schema、用户表单值及额外附加参数构造安全的 argv 列表。"""
    values = script_args if isinstance(script_args, dict) else {}
    argv: list[str] = []

    for p in params_schema:
        flag = str(p.get("flag") or "").strip()
        if not flag or flag not in values:
            continue
        kind = p.get("kind") or "str"
        val = values.get(flag)
        default_val = p.get("default")
        action = str(p.get("action") or "")

        if kind == "bool":
            bval = bool(val)
            if action == "store_false":
                if not bval:
                    argv.append(flag)
            elif action == "BooleanOptionalAction":
                if bval != bool(default_val):
                    argv.append(flag if bval else f"--no-{flag.lstrip('-')}")
            else:
                if bval:
                    argv.append(flag)
            continue

        if val is None or str(val).strip() == "":
            continue
        sval = str(val).strip()
        # 与默认值完全一致时跳过冗余传参，保持命令简洁（required 参数始终传递）
        if not p.get("required") and default_val is not None and str(default_val) == sval:
            continue
        argv.extend([flag, sval])

    clean_extra = str(extra_args or "").strip()
    if clean_extra:
        try:
            # Windows 下使用 posix=False 保留路径反斜杠，再剥离成对外层引号
            raw_tokens = shlex.split(clean_extra, posix=(os.name != "nt"))
            for tok in raw_tokens:
                if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ("'", '"'):
                    argv.append(tok[1:-1])
                else:
                    argv.append(tok)
        except ValueError:
            argv.extend(clean_extra.split())
    return argv


def _rewrite_sh_companion_path(sh_content: str, py_name: str, remote_py_path: str) -> str:
    """将 .sh 副本中对配套 .py 的路径引用重定向到本次上传的远端路径（不修改本地原文件）。"""
    esc_name = re.escape(py_name)

    def _repl(match: re.Match[str]) -> str:
        quoted = match.group(1)
        bare = match.group(2)
        if quoted is not None:
            qchar = match.group(0)[0]
            if Path(quoted.replace("\\", "/")).name == py_name:
                return f"{qchar}{remote_py_path}{qchar}"
            return match.group(0)
        if bare is not None and Path(bare.replace("\\", "/")).name == py_name:
            return remote_py_path
        return match.group(0)

    pattern = re.compile(
        rf"""(?:["']([^"'\n]*?{esc_name})["']|(?<!\S)([^\s"'`;&|<>]*?{esc_name})(?!\S))"""
    )
    return pattern.sub(_repl, sh_content)


def extract_override_cli_args(override_command: str, script_name: str) -> list[str] | None:
    """从用户手动编辑后的控制台命令行中提取紧跟在脚本文件名后的 CLI 参数列表。"""
    clean_cmd = str(override_command or "").strip()
    if not clean_cmd or not script_name:
        return None
    try:
        tokens = shlex.split(clean_cmd, posix=True)
    except ValueError:
        tokens = clean_cmd.split()
    target = script_name.lower()
    for idx, tok in enumerate(tokens):
        if Path(tok.replace("\\", "/")).name.lower() == target:
            return tokens[idx + 1 :]
    return None


def build_local_script_exec_payload(
    local_script_path: str,
    companion_py_path: str | None = None,
    script_args: dict[str, Any] | None = None,
    extra_args: str = "",
    override_command: str = "",
) -> dict[str, Any]:
    """
    读取本地 .sh / .py 脚本并生成远端同步落盘 + 流式执行的 Python 代码。
    通过现有 WebSocket 通道直传，零额外 SSH 连接占用、零依赖 Google Drive 挂载。
    """
    info = inspect_local_script(local_script_path, companion_py_path)
    main_path = Path(info["script_path"])
    comp_path = Path(info["companion_py_path"]) if info["companion_py_path"] else None

    for check_p in [main_path, *([comp_path] if comp_path else [])]:
        size = check_p.stat().st_size
        if size > _MAX_SCRIPT_BYTES:
            raise ValueError(f"本地脚本 {check_p.name} 体积过大 ({size} 字节)，上限为 5 MB")

    override_argv = extract_override_cli_args(override_command, main_path.name) if override_command else None
    if override_argv is not None:
        cli_args = override_argv
    else:
        cli_args = build_cli_args(info["params"], script_args=script_args, extra_args=extra_args)

    digest = hashlib.sha1(str(main_path).encode("utf-8")).hexdigest()[:8]
    safe_stem = re.sub(r"[^A-Za-z0-9_.-]", "_", main_path.stem)[:40] or "script"
    remote_dir = f"/tmp/colab_station_scripts/{safe_stem}_{digest}"

    files_b64: dict[str, str] = {}
    synced_names: list[str] = []

    if comp_path is not None:
        py_bytes = comp_path.read_bytes()
        remote_py_path = f"{remote_dir}/{comp_path.name}"
        files_b64[comp_path.name] = base64.b64encode(py_bytes).decode("ascii")
        synced_names.append(comp_path.name)
    else:
        remote_py_path = ""

    if info["script_type"] == "bash":
        sh_text = main_path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
        if comp_path is not None and remote_py_path:
            sh_text = _rewrite_sh_companion_path(sh_text, comp_path.name, remote_py_path)
        files_b64[main_path.name] = base64.b64encode(sh_text.encode("utf-8")).decode("ascii")
        synced_names.insert(0, main_path.name)
        remote_entry = f"{remote_dir}/{main_path.name}"
        exec_argv = ["bash", remote_entry, *cli_args]
    else:
        py_bytes = main_path.read_bytes()
        files_b64[main_path.name] = base64.b64encode(py_bytes).decode("ascii")
        synced_names.insert(0, main_path.name)
        remote_entry = f"{remote_dir}/{main_path.name}"
        exec_argv = ["python3", "-u", remote_entry, *cli_args]

    launcher_label = "bash" if info["script_type"] == "bash" else "python3 -u"
    preview_cmd = " ".join([launcher_label, shlex.quote(main_path.name), *(shlex.quote(a) for a in cli_args)])

    py_payload = (
        "import base64, os, shlex, subprocess, sys\n"
        f"_remote_dir = {remote_dir!r}\n"
        f"_files_b64 = {files_b64!r}\n"
        f"_exec_argv = {exec_argv!r}\n"
        f"_synced = {synced_names!r}\n"
        "os.makedirs(_remote_dir, exist_ok=True)\n"
        "for _fname, _b64 in _files_b64.items():\n"
        "    _dst = os.path.join(_remote_dir, _fname)\n"
        "    with open(_dst, 'wb') as _fp:\n"
        "        _fp.write(base64.b64decode(_b64))\n"
        "    try:\n"
        "        os.chmod(_dst, 0o755)\n"
        "    except OSError:\n"
        "        pass\n"
        "print(f\"[本地脚本同步] 已上传 {', '.join(_synced)} -> {_remote_dir}\", flush=True)\n"
        "print(f\"[本地脚本执行] $ {' '.join(shlex.quote(x) for x in _exec_argv)}\", flush=True)\n"
        "_env = os.environ.copy()\n"
        "_env['PYTHONUNBUFFERED'] = '1'\n"
        "_p = subprocess.Popen(_exec_argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, errors='replace', env=_env)\n"
        "try:\n"
        "    for _line in iter(_p.stdout.readline, ''):\n"
        "        sys.stdout.write(_line)\n"
        "        sys.stdout.flush()\n"
        "finally:\n"
        "    if _p.stdout:\n"
        "        _p.stdout.close()\n"
        "_rc = _p.wait()\n"
        "print(f'\\n__COLAB_RC__:{_rc}', flush=True)\n"
    )
    return {
        "py_payload": py_payload,
        "remote_dir": remote_dir,
        "remote_entry": remote_entry,
        "exec_argv": exec_argv,
        "cli_args": cli_args,
        "synced_files": synced_names,
        "preview_cmd": preview_cmd,
        "info": info,
    }
