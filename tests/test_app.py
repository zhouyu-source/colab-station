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
    res_comfy = client.post("/api/comfy/sync-url", json={"url": "http://127.0.0.1:8188"})
    res_test_notify = client.post("/api/runtimes/test-notify")
    res_bg = client.post("/api/exec/background", json={"session_name": "x", "command": "ls"})
    res_tail = client.post("/api/exec/tail", json={"session_name": "x"})
    assert res_comfy.status_code == 404
    assert res_test_notify.status_code == 404
    assert res_bg.status_code == 404
    assert res_tail.status_code == 404


def test_adopt_runtime_endpoint_and_card_action():
    client = TestClient(app)
    bad = client.post("/api/runtimes/adopt", json={"session_name": "   ", "endpoint": "m-s-abc"})
    assert bad.status_code == 400

    with patch("backend.server.colab_bridge.adopt_runtime") as mock_adopt:
        mock_adopt.return_value = {
            "adopted": True,
            "session_name": "CPU-0VCJ",
            "endpoint": "m-s-usw3b6-2wj395fpw0vcj",
            "accelerator": "NONE",
            "shape": "STANDARD",
        }
        res = client.post(
            "/api/runtimes/adopt",
            json={"session_name": "CPU-0VCJ", "endpoint": "m-s-usw3b6-2wj395fpw0vcj", "gpu": "CPU"},
        )
    assert res.status_code == 200
    body = res.json()
    assert body["ok"] is True
    assert body["data"]["session_name"] == "CPU-0VCJ"
    mock_adopt.assert_called_once_with(session_name="CPU-0VCJ", endpoint="m-s-usw3b6-2wj395fpw0vcj", gpu="CPU")

    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "actionAdoptExternal" in js
    assert "接管实例" in js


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
    assert "/api/runtimes/adopt" in js
    assert "actionAdoptExternal" in js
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


def test_agent_cli_commands_json_and_errors(capsys):
    from backend import cli

    # --json 支持放在子命令之前或之后
    rc1 = cli.main(["schema", "--json"])
    out1 = json.loads(capsys.readouterr().out)
    assert rc1 == 0
    assert out1["ok"] is True
    assert any("metrics" in c["cmd"] for c in out1["data"]["commands"])

    rc2 = cli.main(["--json", "schema"])
    out2 = json.loads(capsys.readouterr().out)
    assert rc2 == 0 and out2["ok"] is True

    # 测试 runtimes list / adopt / metrics / exec JSON 结构化返回
    with patch("backend.cli.colab_bridge.list_runtimes", return_value=[{"session_name": "L4-ABCD", "hardware": "NVIDIA L4"}]):
        rc3 = cli.main(["runtimes", "list", "--json"])
    out3 = json.loads(capsys.readouterr().out)
    assert rc3 == 0 and out3["ok"] is True
    assert out3["data"][0]["session_name"] == "L4-ABCD"

    with (
        patch("backend.cli._is_server_alive", return_value=False),
        patch("backend.cli.colab_bridge.adopt_runtime", return_value={"adopted": True, "session_name": "CPU-0VCJ"}) as mock_adopt,
    ):
        rc4 = cli.main(["runtimes", "adopt", "--name", "CPU-0VCJ", "--endpoint", "m-s-0vcj", "--gpu", "CPU", "--json"])
    out4 = json.loads(capsys.readouterr().out)
    assert rc4 == 0 and out4["ok"] is True
    mock_adopt.assert_called_once_with(session_name="CPU-0VCJ", endpoint="m-s-0vcj", gpu="CPU")

    with (
        patch("backend.cli._is_server_alive", return_value=False),
        patch("backend.cli.safe_exec.collect_runtime_metrics", return_value={"session_name": "L4-ABCD", "cpu": {"percent": 15.0}}),
    ):
        rc5 = cli.main(["metrics", "L4-ABCD", "--json"])
    out5 = json.loads(capsys.readouterr().out)
    assert rc5 == 0 and out5["data"]["cpu"]["percent"] == 15.0

    # 执行失败时返回结构化 error JSON 与非 0 退出码
    with (
        patch("backend.cli._is_server_alive", return_value=False),
        patch("backend.cli.safe_exec.exec_safe", return_value={"ok": False, "returncode": 1, "stderr": "boom"}),
    ):
        rc_err = cli.main(["exec", "L4-ABCD", "-c", "false", "--json"])
    out_err = json.loads(capsys.readouterr().out)
    assert rc_err == 1
    assert out_err["ok"] is False
    assert "boom" in out_err["error"]


def test_state_revision_sync_mechanism():
    from backend.events import event_broker

    client = TestClient(app)
    q = event_broker.subscribe()
    try:
        r1 = client.get("/api/runtimes/provision-status").json()["data"]
        assert "state_revision" in r1
        rev1 = r1["state_revision"]

        with patch("backend.server.colab_bridge.stop_runtime", return_value={"stopped": True}):
            client.post("/api/runtimes/stop", json={"session_name": "CPU-TEST"}, headers={"X-Colab-Source": "cli"})
        r2 = client.get("/api/runtimes/provision-status").json()["data"]
        assert r2["state_revision"] > rev1

        ev = q.get(timeout=1.0)
        assert ev["type"] == "state_changed"
        assert ev["source"] == "cli"
        assert ev["data"]["action"] == "runtime_stop"
    finally:
        event_broker.unsubscribe(q)

    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "connectServerEvents" in js
    assert 'EventSource("/api/events")' in js
    assert "X-Colab-Source" in js
    assert "checkExternalServerSync" in js
    assert "lastStateRevision" in js


def test_cancel_provision_kills_running_subprocess_immediately():
    import os
    import sys

    started = time.monotonic()
    mgr = provisioner.ProvisionTaskManager()

    # 模拟一个会睡眠 30 秒的子进程，验证调用 cancel() 后会在 1~2 秒内立即被强杀取消
    def blocking_create(session_name, gpu="G4", high_mem=False, tpu=None):
        colab_bridge._run_cancellable_subprocess(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            env=dict(os.environ),
            timeout=60,
        )
        return {"created": True}

    with (
        patch("backend.provisioner.colab_bridge.create_runtime", side_effect=blocking_create),
        patch("backend.provisioner.colab_bridge.list_runtimes", return_value=[]),
    ):
        mgr.start(session_name="G4-CANCEL", gpu="G4", max_retries=3)
        time.sleep(0.35)
        mgr.cancel()
        for _ in range(60):
            st = mgr.snapshot()
            if not st["running"] and st["status"] != "idle":
                break
            time.sleep(0.05)

    elapsed = time.monotonic() - started
    final = mgr.snapshot()
    assert final["status"] == "cancelled"
    assert final["running"] is False
    assert elapsed < 5.0


def test_parallel_provision_tasks_and_independent_cancel():
    import os
    import sys

    mgr = provisioner.ProvisionTaskManager()

    def fake_create(session_name, gpu="L4", high_mem=False, tpu=None):
        if session_name == "G4-SLOW":
            colab_bridge._run_cancellable_subprocess(
                [sys.executable, "-c", "import time; time.sleep(20)"],
                env=dict(os.environ),
                timeout=30,
            )
        else:
            time.sleep(0.45)
        return {"created": True, "session_name": session_name, "output": "ok"}

    def fake_list():
        return [
            {
                "session_name": "CPU-FAST",
                "endpoint": "m-s-fast",
                "hardware": "CPU",
                "shape": "Standard",
                "variant": "DEFAULT",
                "status": "ONLINE",
            }
        ]

    with (
        patch("backend.provisioner.colab_bridge.create_runtime", side_effect=fake_create),
        patch("backend.provisioner.colab_bridge.list_runtimes", side_effect=fake_list),
    ):
        t_slow = mgr.start(session_name="G4-SLOW", gpu="G4", max_retries=2, notify_on_success=False)
        t_fast = mgr.start(session_name="CPU-FAST", gpu="CPU", max_retries=1, notify_on_success=False)
        assert t_slow["task_id"] != t_fast["task_id"]
        assert len(mgr.list_snapshots()) == 2

        # 同名会话仍在申请时禁止重复提交
        try:
            mgr.start(session_name="CPU-FAST", gpu="CPU", max_retries=1, notify_on_success=False)
            raise AssertionError("Expected duplicate session_name to raise RuntimeError")
        except RuntimeError:
            pass

        # 只取消 G4-SLOW，CPU-FAST 应完全不受影响并正常完成
        time.sleep(0.15)
        mgr.cancel(t_slow["task_id"])

        for _ in range(80):
            s_slow = mgr.snapshot(t_slow["task_id"])
            s_fast = mgr.snapshot(t_fast["task_id"])
            if not s_slow["running"] and not s_fast["running"]:
                break
            time.sleep(0.05)

    assert mgr.snapshot(t_slow["task_id"])["status"] == "cancelled"
    assert mgr.snapshot(t_fast["task_id"])["status"] == "success"

    # dismiss 关闭单张卡片
    res_dismiss = mgr.dismiss(t_slow["task_id"])
    assert res_dismiss["dismissed"] is True
    remaining_ids = {t["task_id"] for t in mgr.list_snapshots()}
    assert t_slow["task_id"] not in remaining_ids
    assert t_fast["task_id"] in remaining_ids


def test_log_windows_resizable_and_text_selectable():
    run_py = (PROJECT_ROOT / "run.py").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

    assert "text_select=True" in run_py
    assert "resize: vertical;" in css
    assert "user-select: text;" in css
    assert "max-height: 420px;" not in css
    assert "max-height: 160px;" not in js
    assert "provisionLogHeights" in js


def test_ssh_proxy_bridge_suppress_origin_and_tunnel_command(monkeypatch, tmp_path):
    import sys
    from types import ModuleType, SimpleNamespace
    from backend import ssh_proxy_bridge, tunnel_manager

    # 1. 验证 build_ssh_proxy_command 优先走 ssh_proxy_bridge.py，不可用时回退 colab.exe
    fake_uv_py = tmp_path / "uv_python.exe"
    fake_uv_py.write_text("", encoding="utf-8")
    with patch("backend.tunnel_manager.resolve_colab_uv_python", return_value=str(fake_uv_py)):
        cmd = tunnel_manager.build_ssh_proxy_command("L4-V3LK", colab_exe="C:/bin/colab.exe")
    assert "ssh_proxy_bridge.py" in cmd
    assert "--proxy-mode -s L4-V3LK" in cmd

    with patch("backend.tunnel_manager.resolve_colab_uv_python", return_value=None):
        fb_cmd = tunnel_manager.build_ssh_proxy_command("L4-V3LK", colab_exe="C:/bin/colab.exe")
    assert "colab.exe" in fb_cmd
    assert "ssh_proxy_bridge.py" not in fb_cmd

    # 2. 验证 install_ssh_compat_patches 仅对 /colab/ssh 注入 suppress_origin=True 并重写 _proxy_command
    calls = []

    class FakeWS:
        def connect(self, url, *args, **kwargs):
            calls.append((url, dict(kwargs)))

    fake_ws_mod = ModuleType("websocket")
    fake_ws_mod.WebSocket = FakeWS

    fake_ssh_mod = ModuleType("colab_cli.commands.ssh")
    fake_ssh_mod._proxy_command = lambda session, identity=None, mode="proxy": "orig"
    fake_auth_mod = ModuleType("colab_cli.auth")
    fake_auth_mod.AuthProvider = SimpleNamespace(OAUTH2="oauth2")
    fake_common_mod = ModuleType("colab_cli.common")
    fake_common_mod.state = SimpleNamespace(auth_provider="oauth2", config_path=None)

    monkeypatch.setitem(sys.modules, "websocket", fake_ws_mod)
    monkeypatch.setitem(sys.modules, "colab_cli", ModuleType("colab_cli"))
    monkeypatch.setitem(sys.modules, "colab_cli.commands", ModuleType("colab_cli.commands"))
    monkeypatch.setitem(sys.modules, "colab_cli.commands.ssh", fake_ssh_mod)
    monkeypatch.setitem(sys.modules, "colab_cli.auth", fake_auth_mod)
    monkeypatch.setitem(sys.modules, "colab_cli.common", fake_common_mod)

    ssh_proxy_bridge.install_ssh_compat_patches()
    ws = FakeWS()
    ws.connect("wss://8080-gpu-l4-s-test.prod.r.colab.dev/colab/ssh?token=x", header=[])
    ws.connect("wss://8080-gpu-l4-s-test.prod.r.colab.dev/api/kernels/1/channels")
    ws.connect("wss://8080-gpu-l4-s-test.prod.r.colab.dev/colab/ssh?token=x", suppress_origin=False)

    assert calls[0][1].get("suppress_origin") is True
    assert "suppress_origin" not in calls[1][1]
    assert calls[2][1].get("suppress_origin") is False

    proxy_cmd = fake_ssh_mod._proxy_command(SimpleNamespace(name="L4-V3LK"))
    assert "ssh_proxy_bridge.py" in proxy_cmd
    assert "--proxy-mode -s L4-V3LK" in proxy_cmd

    # 3. 验证 open_ssh_terminal 也通过 ssh_proxy_bridge.py 启动
    captured_popen = {}

    def fake_popen(popen_cmd, **kwargs):
        captured_popen["cmd"] = popen_cmd
        return SimpleNamespace(pid=1234)

    with (
        patch("backend.colab_bridge.sync_session_files"),
        patch("backend.colab_bridge._require_colab_exe", return_value="C:/bin/colab.exe"),
        patch("backend.colab_bridge.resolve_colab_uv_python", return_value=str(fake_uv_py)),
        patch("backend.colab_bridge.shutil.which", return_value=None),
        patch("backend.colab_bridge.subprocess.Popen", side_effect=fake_popen),
    ):
        res = colab_bridge.open_ssh_terminal("L4-V3LK")
    assert res["launched"] is True
    import base64
    encoded = captured_popen["cmd"][-1]
    decoded_ps = base64.b64decode(encoded).decode("utf-16-le")
    assert "ssh_proxy_bridge.py" in decoded_ps


def test_sync_preserves_kernel_id_and_fast_persistent_pool(monkeypatch, tmp_path):
    import json
    import sys
    from types import ModuleType, SimpleNamespace
    from backend import safe_exec

    cfg_dir = tmp_path / "colab-cli"
    (cfg_dir / "accounts" / "alice").mkdir(parents=True)
    (cfg_dir / "accounts.json").write_text(json.dumps({"active": "alice"}), encoding="utf-8")

    # 1. 验证 _active_account_name 直接读 accounts.json，不触发 colab account list
    monkeypatch.setattr(colab_bridge, "COLAB_CONFIG_ROOT", cfg_dir)
    monkeypatch.setattr(safe_exec, "COLAB_CONFIG_ROOT", cfg_dir)
    with patch("backend.colab_bridge.list_accounts", side_effect=AssertionError("should not spawn CLI")):
        assert colab_bridge._active_account_name() == "alice"

    # 2. 验证 sync_session_files 不会用缺失 kernel_id 的旧记录覆盖已有 kernel_id
    rec_root = {
        "L4-V3LK": {
            "name": "L4-V3LK",
            "token": "tok-1",
            "url": "https://8080-ep.prod.r.colab.dev",
            "endpoint": "ep-1",
            "token_expires_at": "2099-01-01T00:00:00Z",
            "kernel_id": None,
        }
    }
    rec_acct = {
        "L4-V3LK": {
            "name": "L4-V3LK",
            "token": "tok-1",
            "url": "https://8080-ep.prod.r.colab.dev",
            "endpoint": "ep-1",
            "token_expires_at": "2099-01-01T00:00:00Z",
            "kernel_id": "kid-123",
            "session_id": "sid-456",
        }
    }
    (cfg_dir / "sessions.json").write_text(json.dumps(rec_root), encoding="utf-8")
    (cfg_dir / "accounts" / "alice" / "sessions.json").write_text(json.dumps(rec_acct), encoding="utf-8")
    colab_bridge.sync_session_files("L4-V3LK")
    synced_root = json.loads((cfg_dir / "sessions.json").read_text(encoding="utf-8"))
    synced_acct = json.loads((cfg_dir / "accounts" / "alice" / "sessions.json").read_text(encoding="utf-8"))
    assert synced_root["L4-V3LK"]["kernel_id"] == "kid-123"
    assert synced_acct["L4-V3LK"]["kernel_id"] == "kid-123"

    # 3. 验证 _format_remote_error 剥离 Rich 框线与 Traceback
    rich_tb = (
        "╭─────────────────────────────── Traceback (most recent call last) ───────────────────────────────╮\n"
        "│ C:\\foo\\bar.py:12 │\n"
        "╰─────────────────────────────────────────────────────────────────────────────────────────────────╯\n"
        "HTTPError: 500 Server Error: Internal Server Error for url: https://example/api/kernels"
    )
    cleaned_err = safe_exec._format_remote_error(rich_tb)
    assert "╭" not in cleaned_err and "│" not in cleaned_err
    assert "HTTPError: 500 Server Error" in cleaned_err

    # 4. 验证 _PersistentKernelPool 复用单一 WS 与非零 bash 退出码
    connect_count = 0

    class FakeWS:
        def __init__(self):
            self.sent = []
            self.queue = []
            self.closed = False

        def send(self, text):
            req = json.loads(text)
            self.sent.append(req)
            msg_id = req["header"]["msg_id"]
            code = req["content"]["code"]
            if "exit 7" in code:
                self.queue.append(json.dumps({"parent_header": {"msg_id": msg_id}, "msg_type": "stream", "content": {"name": "stdout", "text": "out1\n\n__COLAB_RC__:7\n"}}))
                self.queue.append(json.dumps({"parent_header": {"msg_id": msg_id}, "msg_type": "stream", "content": {"name": "stderr", "text": "err1\n"}}))
            else:
                self.queue.append(json.dumps({"parent_header": {"msg_id": msg_id}, "msg_type": "stream", "content": {"name": "stdout", "text": "ok\n\n__COLAB_RC__:0\n"}}))
            self.queue.append(json.dumps({"parent_header": {"msg_id": msg_id}, "msg_type": "status", "content": {"execution_state": "idle"}}))
            self.queue.append(json.dumps({"parent_header": {"msg_id": msg_id}, "msg_type": "execute_reply", "content": {"status": "ok"}}))

        def recv(self, timeout=10):
            return self.queue.pop(0)

        def close(self):
            self.closed = True

    def fake_connect(*args, **kwargs):
        nonlocal connect_count
        connect_count += 1
        return FakeWS()

    class FakeHttpResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeHttpClient:
        is_closed = False

        def get(self, url, headers=None):
            if url.endswith("/api/kernels"):
                return FakeHttpResp(200, [{"id": "kid-123", "execution_state": "idle", "last_activity": "2099-01-01T00:00:00Z"}])
            if url.endswith("/api/sessions"):
                return FakeHttpResp(200, [])
            return FakeHttpResp(404, {})

        def post(self, *args, **kwargs):
            raise AssertionError("should reuse existing idle kernel, not start a new one")

        def close(self):
            self.is_closed = True

    fake_ws_sync = ModuleType("websockets.sync.client")
    fake_ws_sync.connect = fake_connect
    monkeypatch.setitem(sys.modules, "websockets.sync.client", fake_ws_sync)

    pool = safe_exec._PersistentKernelPool()
    monkeypatch.setattr(safe_exec, "kernel_pool", pool)
    monkeypatch.setattr(pool, "_get_http_client", lambda proxy_url: FakeHttpClient())

    r1 = safe_exec.exec_safe("L4-V3LK", "echo ok", language="bash", timeout=10, retries=1)
    r2 = safe_exec.exec_safe("L4-V3LK", "echo out1; exit 7", language="bash", timeout=10, retries=1)
    assert connect_count == 1
    assert r1["ok"] is True and r1["returncode"] == 0 and r1["stdout"] == "ok\n"
    assert r2["ok"] is False and r2["returncode"] == 7 and r2["stdout"] == "out1\n" and r2["stderr"] == "err1"
    pool.close_all()

    # 5. 验证前端监控卡片未连接与长报错样式修复
    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    assert "compactMetricError" in js
    assert "formatGpuSummary(data?.gpu, Boolean(data))" in js
    assert 'subText: "等待连接采样"' in js
    assert "text-overflow: ellipsis;" in css


def test_custom_forward_presets_crud_and_ui(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "CONFIG_PATH", tmp_path / "config.json")
    client = TestClient(app)

    # 1. 默认配置包含 5 条常用端口配置
    r_list = client.get("/api/forward-presets")
    assert r_list.status_code == 200
    items = r_list.json()["data"]
    assert len(items) == 5
    assert any(p["remote_port"] == 8188 and p["local_port"] == 18188 for p in items)

    # 2. 添加自定义端口转发配置（备注、远端端口、本地端口）
    r_add = client.post(
        "/api/forward-presets",
        json={"note": "Qwen4 llama-server", "remote_port": 18080, "local_port": 18180},
        headers={"X-Colab-Source": "ui"},
    )
    assert r_add.status_code == 200
    saved = r_add.json()["data"]
    custom = [p for p in saved if p["remote_port"] == 18080 and p["local_port"] == 18180]
    assert len(custom) == 1
    assert custom[0]["note"] == "Qwen4 llama-server"
    custom_id = custom[0]["id"]

    # 3. 端口超出范围应拒绝 (422)
    r_bad = client.post(
        "/api/forward-presets",
        json={"note": "bad", "remote_port": 70000, "local_port": 18180},
    )
    assert r_bad.status_code == 422

    # 4. 删除自定义配置后持久化生效
    r_del = client.delete(f"/api/forward-presets/{custom_id}", headers={"X-Colab-Source": "ui"})
    assert r_del.status_code == 200
    remaining = r_del.json()["data"]
    assert all(p["id"] != custom_id for p in remaining)

    # 5. 检查前端 DOM、样式与交互逻辑完整存在
    html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    for dom_id in (
        "btn-toggle-add-fw-preset",
        "fw-quick-ports",
        "fw-add-preset-box",
        "fw-preset-note",
        "fw-preset-remote",
        "fw-preset-local",
        "btn-save-fw-preset",
    ):
        assert dom_id in html
        assert dom_id in js
    assert "/api/forward-presets" in js
    assert ".quick-port-chip" in css


def test_runtime_stop_and_overview_auto_close_forwards(monkeypatch):
    import time
    from types import SimpleNamespace
    from backend import server, tunnel_manager

    tm = tunnel_manager.TunnelManager()

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid
            self.terminated = False
            self.stderr = None
            self.returncode = None

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True
            self.returncode = 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.terminated = True
            self.returncode = -9

    p_l4_a = FakeProc(1001)
    p_l4_b = FakeProc(1002)
    p_g4 = FakeProc(1003)

    tm._forwards[18180] = tunnel_manager.ForwardRecord("L4-V3LK", 18080, 18180, p_l4_a, time.time())
    tm._forwards[18888] = tunnel_manager.ForwardRecord("L4-V3LK", 8888, 18888, p_l4_b, time.time())
    tm._forwards[18188] = tunnel_manager.ForwardRecord("G4-KEEP", 8188, 18188, p_g4, time.time())

    monkeypatch.setattr(server, "tunnel_manager", tm)
    client = TestClient(app)

    # 1. 销毁 L4-V3LK 时自动关闭其全部端口转发，且保留 G4-KEEP 的转发
    with patch("backend.server.colab_bridge.stop_runtime", return_value={"stopped": True, "session_name": "L4-V3LK"}):
        resp = client.post("/api/runtimes/stop", json={"session_name": "L4-V3LK"}, headers={"X-Colab-Source": "ui"})
    assert resp.status_code == 200
    assert sorted(resp.json()["data"]["closed_forwards"]) == [18180, 18888]
    assert p_l4_a.terminated is True and p_l4_b.terminated is True
    assert p_g4.terminated is False
    assert [f["session_name"] for f in tm.list_forwards()] == ["G4-KEEP"]

    # 2. 若外部/网页端卸载了 G4-KEEP，概览刷新发现实例已消失后自动清理残留转发
    with (
        patch("backend.server.env_setup.inspect_environment", return_value={"colab_installed": True}),
        patch("backend.server.colab_bridge.fetch_web_runtime_options", return_value={}),
        patch("backend.server.colab_bridge.list_accounts", return_value=[]),
        patch("backend.server.colab_bridge.get_usage", return_value=None),
        patch("backend.server.colab_bridge.list_runtimes", return_value=[]),
    ):
        ov = client.get("/api/overview")
    assert ov.status_code == 200
    assert p_g4.terminated is True
    assert ov.json()["data"]["forwards"] == []


def test_ssh_mux_gateway_shares_single_proxy_across_forwards_and_terminal(monkeypatch):
    import base64
    from backend import tunnel_manager

    tm = tunnel_manager.TunnelManager()
    spawned = []
    open_ports = set()

    class FakeSSHProc:
        def __init__(self, cmd, bound_port):
            self.cmd = cmd
            self.bound_port = bound_port
            self.pid = 2000 + len(spawned)
            self.terminated = False
            self.stderr = None
            self.returncode = None

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self):
            self.terminated = True
            self.returncode = 0
            open_ports.discard(self.bound_port)

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.terminate()
            self.returncode = -9

    def fake_popen(cmd, **kwargs):
        cmd_str = " ".join(str(x) for x in cmd)
        bound = None
        for idx, arg in enumerate(cmd):
            if arg == "-L" and idx + 1 < len(cmd):
                parts = str(cmd[idx + 1]).split(":")
                if len(parts) >= 2 and parts[1].isdigit():
                    bound = int(parts[1])
        if bound:
            open_ports.add(bound)
        p = FakeSSHProc(cmd, bound)
        spawned.append((cmd_str, p))
        return p

    with (
        patch("backend.tunnel_manager.shutil.which", return_value="C:/Windows/System32/OpenSSH/ssh.EXE"),
        patch("backend.tunnel_manager.resolve_colab_exe", return_value="C:/bin/colab.exe"),
        patch("backend.tunnel_manager.sync_session_files"),
        patch("backend.tunnel_manager.build_ssh_proxy_command", return_value='"colab" ssh --proxy-mode -s CPU-MUX'),
        patch("backend.tunnel_manager._alloc_free_port", return_value=23456),
        patch("backend.tunnel_manager._port_open", side_effect=lambda p: p in open_ports),
        patch("backend.tunnel_manager.subprocess.Popen", side_effect=fake_popen),
    ):
        f1 = tm.start_forward("CPU-MUX", remote_port=8188, local_port=18188)
        f2 = tm.start_forward("CPU-MUX", remote_port=8888, local_port=18888)
        assert f1["local_port"] == 18188 and f2["local_port"] == 18888

        # 应仅启动 1 条经 ProxyCommand 的共享网关 + 2 条轻量本地回环转发
        proxy_procs = [s for s in spawned if "ProxyCommand=" in s[0]]
        mux_child_procs = [s for s in spawned if "-p 23456" in s[0] and "root@127.0.0.1" in s[0]]
        assert len(proxy_procs) == 1
        assert len(mux_child_procs) == 2

        # 再通过 open_ssh_terminal 打开 SSH 终端，应直接复用 mux_port 23456，不再新建 ProxyCommand
        captured_term = {}

        def fake_term_popen(cmd, **kwargs):
            captured_term["cmd"] = cmd
            return FakeSSHProc(cmd, None)

        with (
            patch("backend.colab_bridge.sync_session_files"),
            patch("backend.colab_bridge._require_colab_exe", return_value="C:/bin/colab.exe"),
            patch("backend.colab_bridge.shutil.which", side_effect=lambda n: None if n == "wt" else "C:/Windows/System32/OpenSSH/ssh.EXE"),
            patch("backend.tunnel_manager.tunnel_manager", tm),
            patch("backend.colab_bridge.subprocess.Popen", side_effect=fake_term_popen),
        ):
            term_res = colab_bridge.open_ssh_terminal("CPU-MUX")

        assert term_res["launched"] is True
        assert len([s for s in spawned if "ProxyCommand=" in s[0]]) == 1
        decoded = base64.b64decode(captured_term["cmd"][-1]).decode("utf-16-le")
        assert "-p 23456" in decoded
        assert "root@127.0.0.1" in decoded

        # 关闭单条转发 18188 时，18888 与共享网关均保持存活
        tm.stop_forward(18188)
        assert tm.get_mux_port("CPU-MUX") == 23456
        assert [x["local_port"] for x in tm.list_forwards()] == [18888]

        # 卸载会话全部转发时，剩余转发与共享网关一并终止
        closed = tm.stop_session_forwards("CPU-MUX")
        assert closed == [18888]
        assert tm.get_mux_port("CPU-MUX") is None
        assert proxy_procs[0][1].terminated is True


def test_env_colab_ext_wiring_and_component_install_layout(tmp_path: Path, monkeypatch):
    # 1. 验证 ensure_colab_ext 在本地存在 ~/.colab-ext 时可自动将 colab_ext.pth 写入 site-packages
    fake_home = tmp_path / "home"
    ext_pkg = fake_home / ".colab-ext" / "colab_ext"
    ext_pkg.mkdir(parents=True)
    (fake_home / ".colab-ext" / "colab_ext_loader.py").write_text("# loader\n", encoding="utf-8")
    (ext_pkg / "inject.py").write_text(
        "from pathlib import Path\n"
        "def ensure(site_dir=None, copy_source=True, quiet=False):\n"
        "    p = Path(site_dir) / 'colab_ext.pth'\n"
        "    p.write_text('import colab_ext_loader\\n', encoding='utf-8')\n"
        "    return {'changed': True, 'pth': str(p)}\n",
        encoding="utf-8",
    )

    fake_cli_root = tmp_path / "uv" / "tools" / "google-colab-cli"
    site_dir = fake_cli_root / "Lib" / "site-packages"
    (site_dir / "colab_cli").mkdir(parents=True)
    fake_py = fake_cli_root / "Scripts" / "python.exe"
    fake_py.parent.mkdir(parents=True)
    fake_py.write_text("", encoding="utf-8")

    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr(env_setup, "resolve_colab_uv_python", lambda: str(fake_py))

    res = env_setup.ensure_colab_ext(allow_download=False)
    assert res["ok"] is True
    assert res["wired"] is True
    assert (site_dir / "colab_ext.pth").is_file()

    # 2. 验证 /api/env/install-component 路由支持 uv / colab / openssh 并拒绝未知组件
    client = TestClient(app)
    with patch("backend.server.install_manager.start_component_task", return_value={"started": True, "component": "uv", "message": "ok"}) as m_comp:
        r_ok = client.post("/api/env/install-component", json={"component": "uv"})
        assert r_ok.status_code == 200
        assert r_ok.json()["data"]["component"] == "uv"
        m_comp.assert_called_once_with(component="uv", method="auto", upgrade=True)

    r_bad = client.post("/api/env/install-component", json={"component": "unknown"})
    assert r_bad.status_code == 422

    # 3. 验证前端页面移除下方按钮栏并按依赖顺序渲染卡片内操作按钮
    html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "btn-install-cli" not in html
    assert "install-method" not in html
    assert "btn-gen-ssh-key" not in html
    assert "install-log-output" in html

    idx_uv = js.index("1. uv 包管理器")
    idx_cli = js.index("2. google-colab-cli")
    idx_ssh = js.index("3. Windows OpenSSH")
    idx_key = js.index("4. SSH 公钥")
    idx_auth = js.index("5. Google 账号授权")
    idx_wt = js.index("6. Windows Terminal")
    assert idx_uv < idx_cli < idx_ssh < idx_key < idx_auth < idx_wt
    assert "installEnvComponent('uv'" in js
    assert "installEnvComponent('colab'" in js
    assert "installEnvComponent('openssh'" in js
    assert "generateSshKeyFromCard(" in js
    assert "renderEnvChecks(snap.environment)" in js
    css = (PROJECT_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    assert "justify-content: flex-end;" in css


def test_account_consistency_filters_default_and_unauthed_shells(tmp_path: Path, monkeypatch):
    # 1. 无邮箱 default 即便 keyring 残留旧 token 也必须被过滤，不自动加上 default 账号
    sample_keyring_default = (
        "* default        | email: -                          | colab: ok (keyring)           | drive: missing            | sessions: 0\n"
        "  zhouyu         | email: -                          | colab: missing (oauth2)       | drive: missing            | sessions: 0\n"
    )
    with patch("backend.colab_bridge._run_colab", return_value=(0, sample_keyring_default, "")):
        items = colab_bridge.list_accounts()
        assert len(items) == 1
        assert items[0]["name"] == "zhouyu"

    # 2. 离线环境检测同样忽略无邮箱 default 与未授权空壳账号（zhouyu），避免环境卡片误显示“已配置”
    monkeypatch.setattr(env_setup, "COLAB_CONFIG_ROOT", tmp_path)
    (tmp_path / "accounts.json").write_text(
        json.dumps(
            {
                "version": 1,
                "active": "default",
                "accounts": {
                    "default": {"email": None, "user_id": None, "auth_provider": "oauth2", "adc_credentials_file": None},
                    "zhouyu": {"email": None, "user_id": None, "auth_provider": "oauth2", "adc_credentials_file": None},
                },
            }
        ),
        encoding="utf-8",
    )
    ok, _ = env_setup._check_accounts_offline()
    assert ok is False

    # 3. 当账号具备真实邮箱授权后，离线检测返回 True 且摘要指向该账号
    (tmp_path / "accounts.json").write_text(
        json.dumps(
            {
                "version": 1,
                "active": "zhouyu",
                "accounts": {
                    "default": {"email": None, "user_id": None, "auth_provider": "oauth2", "adc_credentials_file": None},
                    "zhouyu": {"email": "zhouyu@example.com", "user_id": "u123", "auth_provider": "oauth2", "adc_credentials_file": None},
                },
            }
        ),
        encoding="utf-8",
    )
    ok2, summary2 = env_setup._check_accounts_offline()
    assert ok2 is True
    assert "zhouyu@example.com" in summary2


def test_launch_account_login_uses_url_only_and_browser_open(monkeypatch):
    import base64
    import os
    import subprocess

    monkeypatch.setattr(env_setup, "resolve_colab_exe", lambda: r"C:\fake\colab.exe")
    monkeypatch.setattr(env_setup, "ensure_colab_ext", lambda colab_exe=None, allow_download=True: {"ok": True, "wired": True})
    monkeypatch.setattr(env_setup.shutil, "which", lambda name: None)

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return object()

    with patch("backend.env_setup.subprocess.Popen", side_effect=fake_popen):
        res = env_setup.launch_account_login_terminal("zhouyu", is_new=True)

    assert res["launched"] is True
    cmd = captured["cmd"]
    enc_idx = cmd.index("-EncodedCommand") + 1
    content = base64.b64decode(cmd[enc_idx]).decode("utf-16-le")
    assert "--url-only" in content
    assert "Start-Process $authUrl" in content
    assert "--code $code --with-drive" in content

    # 用本机 PowerShell AST 解析器真实验证脚本零语法错误
    check_ps = (
        "$b64 = [Environment]::GetEnvironmentVariable('TEST_PS_B64');"
        "$src = [Text.Encoding]::Unicode.GetString([Convert]::FromBase64String($b64));"
        "$tokens = $null; $errs = $null;"
        "[void][System.Management.Automation.Language.Parser]::ParseInput($src, [ref]$tokens, [ref]$errs);"
        "if ($errs.Count -gt 0) { $errs | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", check_ps],
        env={**os.environ, "TEST_PS_B64": cmd[enc_idx]},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"PowerShell 语法校验失败: {proc.stderr}"


def test_frontend_optimistic_updates_and_env_auth_sync():
    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    assert "function syncEnvAuthCardFromAccounts(" in js
    assert "function refreshOverviewBackground(" in js

    for fn_sig in [
        "async function removeAccount(",
        "async function switchAccount(",
        "async function stopForward(",
        "async function actionStopRuntime(",
        "async function toggleKeepalive(",
    ]:
        start = js.index(fn_sig)
        snippet = js[start : start + 1600]
        assert "await refreshOverview(" not in snippet, f"{fn_sig} 不应阻塞等待全局刷新"
        assert "refreshOverviewBackground(" in snippet, f"{fn_sig} 应触发后台静默校准"

