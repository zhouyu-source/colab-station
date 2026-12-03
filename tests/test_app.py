from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend import colab_bridge, env_setup, provisioner, settings
from backend.server import app

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def test_config_theme_persistence_and_sanitization(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(settings, "CONFIG_PATH", cfg_path)

    loaded = settings.load_config()
    assert loaded["theme"] == "light"
    assert loaded["close_action"] == "ask"
    assert "comfyui_workflow_path" not in loaded
    assert "comfyui_nodes_path" not in loaded

    updated = settings.save_config({"theme": "dark", "close_action": "tray"})
    assert updated["theme"] == "dark"
    assert updated["close_action"] == "tray"
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["theme"] == "dark"

    # 非法主题与关闭动作值应回落到默认 light / ask
    fallback = settings.save_config({"theme": "invalid-theme", "close_action": "bad"})
    assert fallback["theme"] == "light"
    assert fallback["close_action"] == "ask"


def test_preset_crud_and_import_modes(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(settings, "CONFIG_PATH", cfg_path)

    client = TestClient(app)

    res = client.get("/api/presets")
    assert res.status_code == 200
    initial_presets = res.json()["data"]
    assert len(initial_presets) >= 2
    assert all("MiniMax" not in p["name"] for p in initial_presets)

    # 新增预设指令
    created = client.post(
        "/api/presets",
        json={
            "id": "custom_test",
            "name": "查看 CUDA 版本",
            "description": "检查编译器与 GPU",
            "language": "bash",
            "log_path": "/tmp/cuda.log",
            "command": "nvcc --version",
            "mount_drive_first": False,
        },
    )
    assert created.status_code == 200
    assert any(p["id"] == "custom_test" for p in created.json()["data"])

    # 合并导入
    merged = client.post(
        "/api/presets/import",
        json={
            "mode": "merge",
            "items": [
                {
                    "id": "imported_one",
                    "name": "磁盘空间",
                    "language": "bash",
                    "log_path": "/tmp/df.log",
                    "command": "df -h",
                }
            ],
        },
    )
    assert merged.status_code == 200
    ids_after_merge = {p["id"] for p in merged.json()["data"]}
    assert {"custom_test", "imported_one"}.issubset(ids_after_merge)

    # 删除指令
    deleted = client.delete("/api/presets/custom_test")
    assert deleted.status_code == 200
    assert all(p["id"] != "custom_test" for p in deleted.json()["data"])

    # 覆盖导入
    replaced = client.post(
        "/api/presets/import",
        json={
            "mode": "replace",
            "items": [
                {
                    "id": "only_one",
                    "name": "唯一指令",
                    "language": "python",
                    "log_path": "/tmp/py.log",
                    "command": "print('ok')",
                }
            ],
        },
    )
    assert replaced.status_code == 200
    assert [p["id"] for p in replaced.json()["data"]] == ["only_one"]


def test_account_remove_endpoint_calls_cli_with_force():
    client = TestClient(app)
    with patch("backend.server.colab_bridge.remove_account") as mock_rm:
        mock_rm.return_value = {"removed": True, "account": "spare", "output": "Removed spare"}
        res = client.post("/api/accounts/remove", json={"account_name": "spare"})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["data"]["account"] == "spare"
    mock_rm.assert_called_once_with("spare", True)


def test_remove_account_executes_force_flag():
    with patch("backend.colab_bridge._run_colab") as mock_run:
        mock_run.return_value = (0, "Removed spare", "")
        result = colab_bridge.remove_account("spare", force=True)
    assert result["removed"] is True
    assert result["account"] == "spare"
    mock_run.assert_called_once()
    assert mock_run.call_args[0][0] == ["account", "remove", "spare", "--force"]


def test_removed_endpoints_return_404():
    client = TestClient(app)
    res_adopt = client.post("/api/runtimes/adopt", json={"session_name": "x", "endpoint": "e"})
    res_comfy = client.post("/api/comfy/sync-url", json={"url": "http://127.0.0.1:8188"})
    res_test_notify = client.post("/api/runtimes/test-notify")
    res_bg = client.post("/api/exec/background", json={"session_name": "x", "command": "ls"})
    res_tail = client.post("/api/exec/tail", json={"session_name": "x"})
    assert res_adopt.status_code == 404
    assert res_comfy.status_code == 404
    assert res_test_notify.status_code == 404
    assert res_bg.status_code == 404
    assert res_tail.status_code == 404


def test_windows_notification_has_default_sound():
    import base64

    ps_cmds = []

    class FakeProc:
        returncode = 0

    def fake_run(cmd, **kwargs):
        ps_cmds.append(cmd)
        return FakeProc()

    provisioner_src = (PROJECT_ROOT / "backend" / "provisioner.py").read_text(encoding="utf-8")
    assert "import winsound" not in provisioner_src
    assert "MessageBoxW" not in provisioner_src

    with patch("backend.provisioner.subprocess.run", side_effect=fake_run):
        provisioner.notify_user_success("Colab Station", "L4-ABCD 已就绪")
        for _ in range(50):
            if ps_cmds:
                break
            time.sleep(0.02)
    assert len(ps_cmds) == 1
    assert ps_cmds[0][0] == "powershell"
    decoded_ps = base64.b64decode(ps_cmds[0][-1]).decode("utf-16-le")
    assert 'ms-winsoundevent:Notification.Default' in decoded_ps
    assert 'silent="true"' not in decoded_ps
    assert "ToastNotificationManager" in decoded_ps


def test_browser_url_attaches_numeric_authuser_only(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(settings, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(colab_bridge, "load_config", settings.load_config)

    raw_url = "https://colab.research.google.com/notebooks/empty.ipynb?dbu=%2Ftun%2Fm%2Fep123#datalabBackendUrl=https://colab.research.google.com/tun/m/ep123"
    with (
        patch("backend.colab_bridge.sync_session_files"),
        patch("backend.colab_bridge._run_colab", return_value=(0, raw_url, "")),
    ):
        # 未配置序号时不注入 authuser（不传邮箱）
        default_url = colab_bridge.get_browser_url("L4-ABCD")
        assert "authuser=" not in default_url
        assert default_url == raw_url

        # 显式配置数字序号 2 时仅注入数字 authuser=2
        settings.save_config({"browser_authuser": "2"})
        idx_url = colab_bridge.get_browser_url("L4-ABCD")
        assert "authuser=2" in idx_url
        assert "@" not in idx_url
        assert "dbu=%2Ftun%2Fm%2Fep123" in idx_url
        assert idx_url.endswith("#datalabBackendUrl=https://colab.research.google.com/tun/m/ep123")


def test_drive_mount_unmount_and_status_cache(tmp_path: Path, monkeypatch):
    cfg_dir = tmp_path / ".config" / "colab-cli"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "sessions.json").write_text(json.dumps({"L4-ABCD": {"endpoint": "ep-999"}}), encoding="utf-8")
    monkeypatch.setattr(colab_bridge, "COLAB_CONFIG_ROOT", cfg_dir)
    colab_bridge._DRIVE_MOUNT_CACHE.clear()

    client = TestClient(app)
    with (
        patch("backend.colab_bridge.sync_session_files"),
        patch("backend.colab_bridge._run_colab", return_value=(0, "MOUNTED at /content/drive", "")),
    ):
        st = client.post("/api/runtimes/drive-status", json={"session_name": "L4-ABCD"})
        assert st.status_code == 200
        assert st.json()["data"]["mounted"] is True

    with (
        patch("backend.colab_bridge.sync_session_files"),
        patch("backend.colab_bridge._run_colab", return_value=(0, "Unmounted", "")),
    ):
        um = client.post("/api/runtimes/unmount-drive", json={"session_name": "L4-ABCD"})
        assert um.status_code == 200
        assert um.json()["data"]["mounted"] is False
        assert colab_bridge._DRIVE_MOUNT_CACHE.get("ep-999") is False


def test_inspect_environment_is_fast_offline(tmp_path: Path, monkeypatch):
    env_setup.clear_env_cache()
    fake_cli_root = tmp_path / "uv" / "tools" / "google-colab-cli"
    site_dist = fake_cli_root / "Lib" / "site-packages" / "google_colab_cli-0.9.1.dist-info"
    site_dist.mkdir(parents=True)
    (site_dist / "METADATA").write_text("Name: google-colab-cli\nVersion: 0.9.1\n", encoding="utf-8")
    fake_scripts = fake_cli_root / "Scripts"
    fake_scripts.mkdir(parents=True)
    fake_colab = fake_scripts / "colab.exe"
    fake_colab.write_text("", encoding="utf-8")
    fake_py = fake_scripts / "python.exe"
    fake_py.write_text("", encoding="utf-8")

    fake_home = tmp_path / "home"
    cfg_dir = fake_home / ".config" / "colab-cli"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "accounts.json").write_text(
        json.dumps({"active": "default", "accounts": {"default": {"email": "u@example.com"}}}),
        encoding="utf-8",
    )

    monkeypatch.setattr(env_setup, "resolve_colab_exe", lambda cfg=None: str(fake_colab))
    monkeypatch.setattr(env_setup, "resolve_colab_uv_python", lambda: str(fake_py))
    monkeypatch.setattr(env_setup, "resolve_uv_exe", lambda: None)
    monkeypatch.setattr(env_setup, "COLAB_CONFIG_ROOT", cfg_dir)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    info = env_setup.inspect_environment(check_update=False, force=True)
    assert info["colab_installed"] is True
    assert info["colab_version"] == "0.9.1"
    assert info["accounts_configured"] is True
    assert info["elapsed_ms"] < 500


def test_frontend_removed_comfy_and_adopt_and_supports_light_theme():
    html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")

    assert "认领" not in html
    assert "认领" not in js
    assert "ComfyUI" not in html
    assert "comfy" not in js.lower()
    assert "/api/runtimes/adopt" not in js
    assert "/api/comfy/" not in js
    assert "openAdoptModal" not in html and "openAdoptModal" not in js
    assert "btn-test-notify" not in html and "btn-test-notify" not in js
    assert "测试提醒" not in html
    assert "new-min-vram" not in html and "new-min-vram" not in js
    assert "new-a100-only-group" in html
    assert "new-avoid-a100-40g" in html
    assert "不要40G显存版本" in html
    assert "buildHardwareSessionName" in js
    assert 'data-theme="light"' in html
    assert "btn-exec-bg" not in html and "btn-exec-bg" not in js
    assert "chk-mount-before-bg" not in html and "chk-mount-before-bg" not in js
    assert "preset-edit-mount" not in html and "preset-edit-mount" not in js
    assert "editor-label-row" in html
    assert "set-close-action" in html
    assert "set-browser-authuser" in html
    assert "set-theme" not in html and "set-theme" not in js
    assert "btn-login-default" not in html and "btn-login-default" not in js
    assert ">登录 Google 账号<" not in html
    assert "missing-account-banner" in html
    assert "运行时管理" in html
    assert "运行时与直连" not in html
    assert "applyAuthLockState" in js
    assert "didAutoRouteUnauth" in js
    assert "gpu-eligibility-hint" in html
    assert "buildEligibleAcceleratorList" in js
    assert "--term-bg: #f8fafc" in css
    assert "--term-head: #eef2f7" in css
    assert "--term-text: #1e293b" in css
    assert "toggleMountDrive" in js
    assert "modal-close-confirm" in html
    assert "openCloseConfirmModal" in js
    assert "favicon.ico" in html and "favicon.svg" in html
    assert "new-auto-mount-drive" in html and "new-auto-mount-drive" in js
    assert "new-notify-on-success" in html and "new-notify-on-success" in js
    assert "new-runtime-type" in html and "new-runtime-version" in html
    assert "switch-row" not in html
    assert "自动挂载云盘" in html
    assert "销毁所有实例" in html and "销毁所有实例" in js
    assert "幽灵实例清零" not in html and "幽灵实例清零" not in js
    assert "btn-tail-log" not in html and "btn-tail-log" not in js
    assert "console-log-path" not in html and "console-log-path" not in js
    assert "chk-auto-tail" not in html and "chk-auto-tail" not in js
    assert "syncHighMemAvailability" in js
    assert "销毁实例" in js
    assert ">停止计费<" not in js
    assert "网页直连</button>" not in js
    assert "复制直连 URL</button>" not in js
    assert "flex-wrap: nowrap" in css
    assert "color-scheme: light" in css
    run_py = (PROJECT_ROOT / "run.py").read_text(encoding="utf-8")
    assert "openCloseConfirmModal" in run_py
    assert 'icon=str(ico_path)' in run_py
    assert "0x00041023" not in run_py
    assert "云盘：已挂载" in js
    assert "心跳：已开启" in js
    assert "心跳：已关闭" in js
    assert '[data-theme="light"]' in css
    assert "toggleTheme" in js
    assert "confirmImportPresets" in js
    assert "removeAccount" in js


def test_fetch_web_runtime_options_parses_html_and_fallbacks():
    fake_html = r'var flags = "{\x22runtime_version_names\x22: \x5b\x222026.11\x22, \x222026.07\x22\x5d}";'

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return fake_html.encode("utf-8")

    colab_bridge._WEB_OPTS_CACHE = None
    with patch("backend.colab_bridge.urllib.request.urlopen", return_value=FakeResp()):
        opts = colab_bridge.fetch_web_runtime_options(force=True)
    assert [v["value"] for v in opts["runtime_versions"]] == ["", "2026.11", "2026.07"]
    assert [t["value"] for t in opts["runtime_types"]] == ["python3", "ir", "julia"]
    assert "L4" in opts["high_mem_fixed_accelerators"]
    assert "A100" in opts["high_mem_selectable_accelerators"]


def test_get_usage_extracts_eligible_accelerators_and_fallback():
    mock_payload = {
        "currentBalance": 120.5,
        "consumptionRateHourly": 5.32,
        "assignmentsCount": 1,
        "eligibleGpus": ["L4", "T4", "A100"],
        "ineligibleGpus": ["H100", "G4"],
        "eligibleTpus": ["V5E1"],
    }
    with patch("backend.colab_bridge._run_uv_colab_python", return_value=mock_payload):
        res = colab_bridge.get_usage()
    assert res["balance_cu"] == 120.5
    assert res["usage_rate_hr"] == 5.32
    assert res["active_assignments"] == 1
    assert res["eligible_gpus"] == ["L4", "T4", "A100"]
    assert res["ineligible_gpus"] == ["H100", "G4"]
    assert res["eligible_tpus"] == ["V5E1"]

    # 回落到 CLI 输出时依然稳定返回
    cli_text = "Current balance: 88.00 compute units\nUsage rate: 0.00/hr\nActive assignments: 0"
    with (
        patch("backend.colab_bridge._run_uv_colab_python", side_effect=RuntimeError("no uv")),
        patch("backend.colab_bridge._run_colab", return_value=(0, cli_text, "")),
    ):
        fb = colab_bridge.get_usage()
    assert fb["balance_cu"] == 88.0
    assert fb["eligible_gpus"] is None


def test_window_action_and_lightning_icons(tmp_path: Path, monkeypatch):
    from backend import app_icon, server

    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(settings, "CONFIG_PATH", cfg_path)

    ico, svg = app_icon.ensure_app_icons()
    assert ico.is_file() and ico.stat().st_size > 1000
    assert svg.is_file() and "M13 2 3 14h9l-1 8 10-12h-9l1-8z" in svg.read_text(encoding="utf-8")

    actions = []
    server.set_window_action_handler(lambda act: actions.append(act))
    try:
        client = TestClient(app)
        resp = client.post("/api/app/window-action", json={"action": "tray", "remember": True})
        assert resp.status_code == 200
        assert resp.json()["data"]["action"] == "tray"
        assert settings.load_config()["close_action"] == "tray"
        for _ in range(30):
            if actions:
                break
            time.sleep(0.02)
        assert actions == ["tray"]
    finally:
        server.set_window_action_handler(None)


def test_provisioner_retry_and_mismatch_release():
    call_count = 0

    def fake_create(session_name, gpu="L4", high_mem=False, tpu=None):
        nonlocal call_count
        call_count += 1
        return {"created": True, "session_name": session_name, "output": f"created-{call_count}"}

    def fake_list():
        if call_count == 1:
            return [
                {
                    "session_name": "l4",
                    "endpoint": "m-s-wrong",
                    "hardware": "Tesla T4",
                    "shape": "Standard",
                    "variant": "GPU",
                    "status": "ONLINE",
                }
            ]
        return [
            {
                "session_name": "l4",
                "endpoint": "m-s-right",
                "hardware": "NVIDIA L4",
                "shape": "Standard",
                "variant": "GPU",
                "status": "ONLINE",
            }
        ]

    mgr = provisioner.ProvisionTaskManager()
    with (
        patch("backend.provisioner.colab_bridge.create_runtime", side_effect=fake_create),
        patch("backend.provisioner.colab_bridge.stop_runtime") as mock_stop,
        patch("backend.provisioner.colab_bridge.list_runtimes", side_effect=fake_list),
        patch("backend.provisioner.notify_user_success") as mock_notify,
        patch.object(mgr._cancel_event, "wait", return_value=False),
    ):
        mgr.start(
            session_name="l4",
            gpu="L4",
            high_mem=False,
            max_retries=3,
            retry_delay_sec=1,
            mismatch_action="release_and_retry",
            notify_on_success=True,
        )
        for _ in range(100):
            st = mgr.snapshot()
            if not st["running"] and st["status"] != "idle":
                break
            time.sleep(0.02)

    final_state = mgr.snapshot()
    assert final_state["status"] == "success"
    assert final_state["attempt"] == 2
    mock_stop.assert_called_once_with("l4")
    mock_notify.assert_called_once()


def test_a100_avoid_40g_rejects_40gb_and_accepts_80gb():
    call_count = 0

    def fake_create(session_name, gpu="A100", high_mem=False, tpu=None):
        nonlocal call_count
        call_count += 1
        return {"created": True, "session_name": session_name, "output": f"ok-{call_count}"}

    def fake_list():
        return [
            {
                "session_name": "A100-ABCD",
                "endpoint": f"m-s-a100-{call_count}",
                "hardware": "NVIDIA A100",
                "shape": "High-RAM",
                "variant": "GPU",
                "status": "ONLINE",
            }
        ]

    def fake_probe(_session_name):
        return 40.0 if call_count == 1 else 80.0

    mgr = provisioner.ProvisionTaskManager()
    with (
        patch("backend.provisioner.colab_bridge.create_runtime", side_effect=fake_create),
        patch("backend.provisioner.colab_bridge.stop_runtime") as mock_stop,
        patch("backend.provisioner.colab_bridge.list_runtimes", side_effect=fake_list),
        patch("backend.provisioner._probe_vram_gb", side_effect=fake_probe),
        patch("backend.provisioner.notify_user_success") as mock_notify,
        patch.object(mgr._cancel_event, "wait", return_value=False),
    ):
        mgr.start(
            session_name="A100-ABCD",
            gpu="A100",
            high_mem=True,
            max_retries=3,
            retry_delay_sec=1,
            mismatch_action="release_and_retry",
            avoid_40g=True,
            notify_on_success=True,
        )
        for _ in range(100):
            st = mgr.snapshot()
            if not st["running"] and st["status"] != "idle":
                break
            time.sleep(0.02)

    final_state = mgr.snapshot()
    assert final_state["status"] == "success"
    assert final_state["attempt"] == 2
    assert final_state["result"]["probed_vram_gb"] == 80.0
    mock_stop.assert_called_once_with("A100-ABCD")
    mock_notify.assert_called_once()


def test_provisioner_auto_mount_drive_only_on_accepted_runtime():
    call_count = 0

    def fake_create(session_name, gpu="L4", high_mem=False, tpu=None):
        nonlocal call_count
        call_count += 1
        return {"created": True, "session_name": session_name, "output": f"ok-{call_count}"}

    def fake_list():
        hw = "Tesla T4" if call_count == 1 else "NVIDIA L4"
        return [
            {
                "session_name": "L4-ABCD",
                "endpoint": f"m-s-{call_count}",
                "hardware": hw,
                "shape": "High-RAM",
                "variant": "GPU",
                "status": "ONLINE",
            }
        ]

    mgr = provisioner.ProvisionTaskManager()
    with (
        patch("backend.provisioner.colab_bridge.create_runtime", side_effect=fake_create),
        patch("backend.provisioner.colab_bridge.stop_runtime") as mock_stop,
        patch("backend.provisioner.colab_bridge.list_runtimes", side_effect=fake_list),
        patch("backend.provisioner.colab_bridge.mount_drive", return_value={"mounted": True}) as mock_mount,
        patch("backend.provisioner.notify_user_success") as mock_notify,
        patch.object(mgr._cancel_event, "wait", return_value=False),
    ):
        mgr.start(
            session_name="L4-ABCD",
            gpu="L4",
            high_mem=False,
            max_retries=3,
            retry_delay_sec=1,
            mismatch_action="release_and_retry",
            auto_mount_drive=True,
            notify_on_success=True,
        )
        for _ in range(100):
            st = mgr.snapshot()
            if not st["running"] and st["status"] != "idle":
                break
            time.sleep(0.02)

    final_state = mgr.snapshot()
    assert final_state["status"] == "success"
    assert final_state["result"]["drive_mounted"] is True
    mock_stop.assert_called_once_with("L4-ABCD")
    # 仅在第二次分配匹配成功后挂载一次，绝不在第一次非目标实例上触发挂载
    mock_mount.assert_called_once_with("L4-ABCD")
    mock_notify.assert_called_once()


def test_list_accounts_filters_empty_default_placeholder(tmp_path: Path, monkeypatch):
    sample_out = (
        "* default        | email: -                          | colab: missing (oauth2)       | drive: missing            | sessions: 0\n"
    )
    with patch("backend.colab_bridge._run_colab", return_value=(0, sample_out, "")):
        assert colab_bridge.list_accounts() == []

    sample_real = (
        "* default        | email: user@example.com           | colab: ready (oauth2)         | drive: missing            | sessions: 1\n"
    )
    with patch("backend.colab_bridge._run_colab", return_value=(0, sample_real, "")):
        items = colab_bridge.list_accounts()
        assert len(items) == 1
        assert items[0]["email"] == "user@example.com"

    # 离线账号检测也应过滤空白 default 占位
    monkeypatch.setattr(env_setup, "COLAB_CONFIG_ROOT", tmp_path)
    (tmp_path / "accounts.json").write_text(
        json.dumps(
            {
                "version": 1,
                "active": "default",
                "accounts": {
                    "default": {
                        "email": None,
                        "user_id": None,
                        "auth_provider": "oauth2",
                        "adc_credentials_file": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    ok, _ = env_setup._check_accounts_offline()
    assert ok is False


def test_collect_runtime_metrics_and_endpoint():
    from backend import safe_exec

    sample_payload = {
        "collected_at": 1796281587.12,
        "cpu": {"percent": 28.4, "cores": 2, "load_1m": 0.65},
        "memory": {"used_gb": 4.2, "total_gb": 12.7, "percent": 33.1},
        "gpu": {
            "available": True,
            "items": [
                {
                    "name": "NVIDIA L4",
                    "util_pct": 64.0,
                    "mem_used_mb": 6144.0,
                    "mem_total_mb": 23034.0,
                    "mem_pct": 26.7,
                    "temp_c": 52,
                }
            ],
        },
        "disk": {"mount": "/content", "used_gb": 29.5, "total_gb": 78.2, "free_gb": 48.7, "percent": 37.7},
    }
    fake_exec_res = {
        "ok": True,
        "returncode": 0,
        "stdout": f"__METRICS_JSON__:{json.dumps(sample_payload)}\n",
        "stderr": "",
        "elapsed_sec": 1.18,
        "attempts": 1,
    }
    with patch("backend.safe_exec.exec_safe", return_value=fake_exec_res) as mock_exec:
        parsed = safe_exec.collect_runtime_metrics("L4-TEST")
    assert parsed["session_name"] == "L4-TEST"
    assert parsed["cpu"]["percent"] == 28.4
    assert parsed["gpu"]["items"][0]["util_pct"] == 64.0
    assert parsed["disk"]["percent"] == 37.7
    mock_exec.assert_called_once()

    client = TestClient(app)
    with patch("backend.server.safe_exec.collect_runtime_metrics", return_value=parsed):
        res = client.post("/api/runtimes/metrics", json={"session_name": "L4-TEST"})
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["data"]["disk"]["mount"] == "/content"

    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    assert "/api/runtimes/metrics" in js
    assert "renderRuntimeMetricsInner" in js
    assert "pollAllRuntimeMetrics" in js
    assert ".runtime-metrics" in css
    assert ".metrics-grid" in css
