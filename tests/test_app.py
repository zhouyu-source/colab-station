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
    assert '"/api/events"' in js
    assert "new EventSource(" in js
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

    # 1. 默认配置包含 6 条常用端口配置（含默认 18080 -> 18080 与 8188 -> 18188）
    r_list = client.get("/api/forward-presets")
    assert r_list.status_code == 200
    items = r_list.json()["data"]
    assert len(items) == 6
    assert any(p["remote_port"] == 18080 and p["local_port"] == 18080 for p in items)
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
    assert "pendingForwards" in js
    assert "创建中..." in js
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

    tm = tunnel_manager.TunnelManager(prefer_async=False)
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
    assert 'compBtn("uv"' in js or "installEnvComponent('uv'" in js
    assert 'compBtn("colab"' in js or "installEnvComponent('colab'" in js
    assert 'compBtn("openssh"' in js or "installEnvComponent('openssh'" in js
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


def test_kernel_pool_skips_busy_kernel_isolates_metrics_and_disables_ws_ping(tmp_path: Path, monkeypatch):
    import sys
    from types import ModuleType
    from backend import safe_exec

    acc_dir = tmp_path / "accounts" / "zhouyu"
    acc_dir.mkdir(parents=True)
    rec = {
        "L4-BUSY": {
            "name": "L4-BUSY",
            "url": "https://example.colab.dev",
            "token": "tok-1",
            "endpoint": "ep-1",
            "token_expires_at": "2099-01-01T00:00:00Z",
            "kernel_id": "kid-busy",
            "session_id": None,
        }
    }
    (tmp_path / "sessions.json").write_text(json.dumps(rec), encoding="utf-8")
    (acc_dir / "sessions.json").write_text(json.dumps(rec), encoding="utf-8")

    monkeypatch.setattr(colab_bridge, "COLAB_CONFIG_ROOT", tmp_path)
    monkeypatch.setattr(safe_exec, "COLAB_CONFIG_ROOT", tmp_path)
    monkeypatch.setattr(colab_bridge, "_active_account_name", lambda: "zhouyu")

    connected_urls = []
    connect_kwargs_list = []

    class FakeWS:
        def __init__(self, fail_timeout=False, omit_idle=False):
            self.fail_timeout = fail_timeout
            self.omit_idle = omit_idle
            self.queue = []

        def send(self, text):
            req = json.loads(text)
            msg_id = req["header"]["msg_id"]
            if self.fail_timeout:
                return
            self.queue.append(json.dumps({"parent_header": {"msg_id": msg_id}, "msg_type": "stream", "content": {"name": "stdout", "text": "ok\n\n__COLAB_RC__:0\n"}}))
            if not self.omit_idle:
                self.queue.append(json.dumps({"parent_header": {"msg_id": msg_id}, "msg_type": "status", "content": {"execution_state": "idle"}}))
            self.queue.append(json.dumps({"parent_header": {"msg_id": msg_id}, "msg_type": "execute_reply", "content": {"status": "ok"}}))

        def recv(self, timeout=10):
            if self.fail_timeout or not self.queue:
                raise TimeoutError("远端执行超过 5s 超时")
            return self.queue.pop(0)

        def close(self):
            pass

    def fake_connect(url, **kwargs):
        connected_urls.append(url)
        connect_kwargs_list.append(kwargs)
        # 第一次连 kid-idle-1 时模拟中文超时，验证自动切换新内核
        if "/api/kernels/kid-idle-1/" in url and len(connected_urls) == 1:
            return FakeWS(fail_timeout=True)
        # 第三次连接（metrics 通道）模拟只返回 execute_reply 但不发 status:idle
        if len(connected_urls) == 3:
            return FakeWS(fail_timeout=False, omit_idle=True)
        return FakeWS(fail_timeout=False)

    class FakeResp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    created_new = []

    class FakeHttp:
        is_closed = False

        def get(self, url, headers=None):
            if url.endswith("/api/kernels"):
                return FakeResp(
                    200,
                    [
                        {"id": "kid-busy", "execution_state": "busy", "last_activity": "2099-01-01T00:00:02Z"},
                        {"id": "kid-idle-1", "execution_state": "idle", "last_activity": "2099-01-01T00:00:01Z"},
                        {"id": "kid-idle-2", "execution_state": "idle", "last_activity": "2099-01-01T00:00:00Z"},
                    ],
                )
            if url.endswith("/api/sessions"):
                return FakeResp(200, [])
            return FakeResp(200, {"id": "kid-new", "execution_state": "idle"})

        def post(self, url, headers=None, json=None):
            created_new.append(url)
            return FakeResp(201, {"id": "kid-new", "execution_state": "idle"})

        def close(self):
            self.is_closed = True

    fake_ws_mod = ModuleType("websockets.sync.client")
    fake_ws_mod.connect = fake_connect
    monkeypatch.setitem(sys.modules, "websockets.sync.client", fake_ws_mod)

    pool = safe_exec._PersistentKernelPool()
    monkeypatch.setattr(safe_exec, "kernel_pool", pool)
    monkeypatch.setattr(pool, "_get_http_client", lambda proxy_url: FakeHttp())

    # 1. default 通道应跳过 kid-busy，先选 kid-idle-1，超时后自动切到 kid-idle-2 并成功
    r1 = safe_exec.exec_safe("L4-BUSY", "echo ok", language="bash", timeout=5, retries=2, channel="default")
    assert r1["ok"] is True
    assert r1["attempts"] == 2
    assert not any("kid-busy" in u for u in connected_urls)
    assert any("kid-idle-1" in u for u in connected_urls)
    assert any("kid-idle-2" in u for u in connected_urls)

    # 2. metrics 通道与 default 通道隔离，避开 default 已占用的 kid-idle-2
    r2 = safe_exec.exec_safe("L4-BUSY", "echo ok", language="bash", timeout=5, retries=1, channel="metrics")
    assert r2["ok"] is True
    assert "/api/kernels/kid-idle-1/" in connected_urls[-1]

    # 3. 验证禁用 WS 客户端 ping 保活（防止 Colab 代理不回 Ping 触发 1011 断连）
    assert all(kw.get("ping_interval") is None and kw.get("ping_timeout") is None for kw in connect_kwargs_list)
    pool.close_all()


def test_exec_stream_sse_and_stop_endpoint():
    fake_events = [
        {"type": "chunk", "stream": "stdout", "text": "line 1\n"},
        {
            "type": "chunk",
            "stream": "stdout",
            "text": "tunnel ready: https://demo-abc123.trycloudflare.com\n",
            "detected_tunnel_url": "https://demo-abc123.trycloudflare.com",
        },
        {
            "type": "done",
            "ok": True,
            "returncode": 0,
            "cancelled": False,
            "elapsed_sec": 1.25,
            "detected_tunnel_url": "https://demo-abc123.trycloudflare.com",
        },
    ]

    client = TestClient(app)
    with patch("backend.server.safe_exec.exec_stream", return_value=iter(fake_events)):
        with client.stream(
            "POST",
            "/api/exec/stream",
            json={"session_name": "L4-TEST", "code": "echo hi", "language": "bash", "idle_timeout": 600},
        ) as resp:
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers.get("content-type", "")
            body = "".join(resp.iter_text())
    assert "event: started" in body
    assert "event: chunk" in body
    assert "demo-abc123.trycloudflare.com" in body
    assert "event: done" in body

    with patch("backend.server.safe_exec.interrupt_exec", return_value=True) as mock_int:
        r_stop = client.post("/api/exec/stop", json={"session_name": "L4-TEST"})
    assert r_stop.status_code == 200
    assert r_stop.json()["data"]["interrupted"] is True
    mock_int.assert_called_once_with("L4-TEST")

    html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    assert "btn-exec-stop" in html
    assert "btn-close-detected-tunnel" in html
    assert "/api/exec/stream" in js
    assert "/api/exec/stop" in js
    assert "stopConsoleExec" in js
    assert "clearDetectedTunnel" in js
    assert "function withBusyKey(" in js
    assert "busyActions: new Map()" in js
    assert "云盘：挂载中..." in js
    assert 'dismissProvisionBox(${tidArg}, this)">${icon("x")}关闭</button>' in js
    assert ".provision-card .runtime-card-top" in css
    assert ".btn.is-busy" in css


def test_soft_reset_and_clear_content_protect_drive(tmp_path: Path, monkeypatch):
    from backend import safe_exec

    # 1. 真实验证清空脚本在本地临时目录中会删除普通文件与目录，但绝对保留 drive 目录及其文件
    fake_content = tmp_path / "content"
    fake_content.mkdir()
    (fake_content / "temp.txt").write_text("hello", encoding="utf-8")
    (fake_content / "models").mkdir()
    (fake_content / "models" / "a.bin").write_bytes(b"123456")
    drive_dir = fake_content / "drive"
    drive_dir.mkdir()
    (drive_dir / "important.txt").write_text("do not delete", encoding="utf-8")

    assert 'root = "/content"' in safe_exec._CLEAR_CONTENT_REMOTE_SCRIPT
    local_script = safe_exec._CLEAR_CONTENT_REMOTE_SCRIPT.replace('root = "/content"', f"root = {str(fake_content)!r}", 1)
    assert local_script != safe_exec._CLEAR_CONTENT_REMOTE_SCRIPT
    assert f"root = {str(fake_content)!r}" in local_script
    ns: dict = {}
    import io, contextlib

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(local_script, ns)
    out = buf.getvalue()
    assert "__CLEAR_JSON__:" in out
    parsed = json.loads(out.split("__CLEAR_JSON__:", 1)[1].strip())
    assert parsed["removed_count"] == 2
    assert "drive" in parsed["skipped"]
    assert not (fake_content / "temp.txt").exists()
    assert not (fake_content / "models").exists()
    assert (drive_dir / "important.txt").read_text(encoding="utf-8") == "do not delete"

    # 2. 验证 reset_runtime_soft 清理 GPU 进程、删除全部内核并失效本地缓存
    deleted_ids = []

    class FakeResp:
        def __init__(self, code, data=None):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeHttp:
        def get(self, url, headers=None):
            return FakeResp(200, [{"id": "k1"}, {"id": "k2"}])

        def delete(self, url, headers=None):
            deleted_ids.append(url.rsplit("/", 1)[-1])
            return FakeResp(204)

    monkeypatch.setattr(safe_exec, "exec_safe", lambda *a, **kw: {"ok": True, "stdout": '__RESET_JSON__:{"killed_gpu_pids":[1234]}\n'})
    monkeypatch.setattr(safe_exec.kernel_pool, "_ensure_fresh_session", lambda sn, force_refresh=False: {"url": "https://x.colab.dev", "token": "t1"})
    monkeypatch.setattr(safe_exec.kernel_pool, "_get_http_client", lambda proxy_url: FakeHttp())
    invalidated = []
    monkeypatch.setattr(safe_exec.kernel_pool, "invalidate", lambda sn: invalidated.append(sn))
    monkeypatch.setattr(safe_exec, "_save_session_kernel_state", lambda *a, **kw: None)
    monkeypatch.setattr(safe_exec, "prewarm_session", lambda sn: None)

    r_reset = safe_exec.reset_runtime_soft("L4-TEST")
    assert r_reset["killed_gpu_pids"] == [1234]
    assert r_reset["deleted_kernels"] == 2
    assert deleted_ids == ["k1", "k2"]
    assert invalidated == ["L4-TEST"]

    # 3. 验证 API 路由与前端双确认按钮
    client = TestClient(app)
    with patch("backend.server.safe_exec.reset_runtime_soft", return_value={"session_name": "L4-TEST", "killed_gpu_pids": [1], "deleted_kernels": 2}):
        res1 = client.post("/api/runtimes/reset", json={"session_name": "L4-TEST"})
        assert res1.status_code == 200
        assert res1.json()["data"]["deleted_kernels"] == 2

    with patch("backend.server.safe_exec.clear_content_dir", return_value={"session_name": "L4-TEST", "removed_count": 3, "freed_mb": 12.5, "skipped": ["drive"], "unmounted_drive": True}):
        res2 = client.post("/api/runtimes/clear-content", json={"session_name": "L4-TEST"})
        assert res2.status_code == 200
        assert res2.json()["data"]["skipped"] == ["drive"]
        assert res2.json()["data"]["unmounted_drive"] is True

    # 4. 验证 clear_content_dir 检测到已挂载云盘时先卸载云盘；卸载失败则中止绝不执行清空
    unmount_calls = []
    exec_calls = []
    monkeypatch.setattr(safe_exec, "_is_drive_mounted_fast", lambda sn: True)
    monkeypatch.setattr(colab_bridge, "unmount_drive", lambda sn: unmount_calls.append(sn) or {"unmounted": True})
    monkeypatch.setattr(
        safe_exec,
        "exec_safe",
        lambda *a, **kw: exec_calls.append(a[0]) or {"ok": True, "stdout": '__CLEAR_JSON__:{"removed_count":1,"freed_mb":2.0,"skipped":[],"errors":[]}\n', "elapsed_sec": 0.5},
    )
    r_clr = safe_exec.clear_content_dir("L4-TEST")
    assert unmount_calls == ["L4-TEST"]
    assert exec_calls == ["L4-TEST"]
    assert r_clr["unmounted_drive"] is True
    assert r_clr["drive_mounted"] is False

    exec_calls.clear()
    monkeypatch.setattr(colab_bridge, "unmount_drive", lambda sn: (_ for _ in ()).throw(RuntimeError("unmount failed")))
    try:
        safe_exec.clear_content_dir("L4-TEST")
        raise AssertionError("卸载云盘失败应中止清空")
    except RuntimeError as exc:
        assert "已中止清空" in str(exc)
    assert exec_calls == []

    # 5. 验证前端两排按钮无横向滚动、整卡锁定与卸载提示文案
    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    assert "runtime-actions-row-danger" in js
    assert "runtime-actions-row-danger" in css
    assert "cardLocked" in js
    assert "先自动卸载云盘" in js
    for fn_sig in ["async function actionResetRuntime(", "async function actionClearContent("]:
        idx = js.index(fn_sig)
        snippet = js[idx : idx + 1500]
        assert "confirmDialog(" in snippet
        assert "withBusyKey(" in snippet
        assert "fetchRuntimeMetrics(" in snippet


def test_execute_stream_auto_reattaches_on_ws_drop(tmp_path: Path, monkeypatch):
    import sys
    from types import ModuleType
    from backend import safe_exec

    acc_dir = tmp_path / "accounts" / "zhouyu"
    acc_dir.mkdir(parents=True)
    rec = {
        "L4-DROP": {
            "name": "L4-DROP",
            "url": "https://example.colab.dev",
            "token": "tok-drop",
            "endpoint": "ep-drop",
            "token_expires_at": "2099-01-01T00:00:00Z",
            "kernel_id": "kid-stream-1",
            "session_id": None,
        }
    }
    (tmp_path / "sessions.json").write_text(json.dumps(rec), encoding="utf-8")
    (acc_dir / "sessions.json").write_text(json.dumps(rec), encoding="utf-8")

    monkeypatch.setattr(colab_bridge, "COLAB_CONFIG_ROOT", tmp_path)
    monkeypatch.setattr(safe_exec, "COLAB_CONFIG_ROOT", tmp_path)
    monkeypatch.setattr(colab_bridge, "_active_account_name", lambda: "zhouyu")

    captured_msg_id = {"id": None}
    ws_conn_urls = []

    class DropFirstWS:
        def __init__(self, idx):
            self.idx = idx
            self.step = 0

        def send(self, text):
            req = json.loads(text)
            captured_msg_id["id"] = req["header"]["msg_id"]

        def recv(self, timeout=1):
            mid = captured_msg_id["id"]
            self.step += 1
            if self.idx == 1:
                if self.step == 1:
                    return json.dumps({"parent_header": {"msg_id": mid}, "msg_type": "stream", "content": {"name": "stdout", "text": "part 1\n"}})
                raise RuntimeError("no close frame received or sent")
            if self.step == 1:
                return json.dumps({"parent_header": {"msg_id": mid}, "msg_type": "stream", "content": {"name": "stdout", "text": "part 2\n\n__COLAB_RC__:0\n"}})
            if self.step == 2:
                return json.dumps({"parent_header": {"msg_id": mid}, "msg_type": "status", "content": {"execution_state": "idle"}})
            return json.dumps({"parent_header": {"msg_id": mid}, "msg_type": "execute_reply", "content": {"status": "ok"}})

        def ping(self):
            pass

        def close(self):
            pass

    def fake_connect(url, **kwargs):
        ws_conn_urls.append(url)
        return DropFirstWS(len(ws_conn_urls))

    class FakeResp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data

        def json(self):
            return self._data

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeHttp:
        is_closed = False

        def get(self, url, headers=None):
            if url.endswith("/api/kernels"):
                return FakeResp(200, [{"id": "kid-stream-1", "execution_state": "idle", "last_activity": "2099-01-01T00:00:00Z"}])
            if url.endswith("/api/kernels/kid-stream-1"):
                return FakeResp(200, {"id": "kid-stream-1", "execution_state": "busy"})
            return FakeResp(404, {})

        def close(self):
            self.is_closed = True

    fake_ws_mod = ModuleType("websockets.sync.client")
    fake_ws_mod.connect = fake_connect
    monkeypatch.setitem(sys.modules, "websockets.sync.client", fake_ws_mod)

    pool = safe_exec._PersistentKernelPool()
    monkeypatch.setattr(safe_exec, "kernel_pool", pool)
    monkeypatch.setattr(pool, "_get_http_client", lambda proxy_url: FakeHttp())

    events = list(safe_exec.exec_stream("L4-DROP", "echo long", language="bash", idle_timeout=60))
    chunks = "".join(e.get("text", "") for e in events if e.get("type") == "chunk")
    done_ev = [e for e in events if e.get("type") == "done"]
    assert len(ws_conn_urls) == 2
    assert "/api/kernels/kid-stream-1/" in ws_conn_urls[0]
    assert "/api/kernels/kid-stream-1/" in ws_conn_urls[1]
    assert "part 1\n" in chunks
    assert "已自动无损重连" in chunks
    assert "part 2\n" in chunks
    assert len(done_ev) == 1 and done_ev[0]["ok"] is True
    pool.close_all()


def test_local_origin_guard_blocks_cross_origin_and_allows_local():
    client = TestClient(app)

    # 外部恶意站点 Origin 必须被 403 拦截
    r_evil = client.get("/api/settings", headers={"Origin": "https://evil.example"})
    assert r_evil.status_code == 403
    assert r_evil.headers.get("access-control-allow-origin") != "*"

    r_evil_post = client.post(
        "/api/settings",
        json={"updates": {"colab_exe": "C:\\Windows\\System32\\calc.exe"}},
        headers={"Origin": "https://attacker.test"},
    )
    assert r_evil_post.status_code == 403

    # 非本机 Host（DNS Rebinding）必须被 403 拦截
    r_host = client.get("/api/settings", headers={"Host": "evil.example:18765"})
    assert r_host.status_code == 403

    # 本机 Origin 与无 Origin（CLI）正常放行
    r_local = client.get("/api/settings", headers={"Origin": "http://127.0.0.1:18765"})
    assert r_local.status_code == 200
    assert r_local.headers.get("access-control-allow-origin") == "http://127.0.0.1:18765"

    r_cli = client.get("/api/settings")
    assert r_cli.status_code == 200


def test_powershell_injection_blocked_in_login_and_ssh_terminal(monkeypatch):
    import base64

    monkeypatch.setattr(env_setup, "resolve_colab_exe", lambda: r"C:\fake\colab.exe")
    monkeypatch.setattr(env_setup, "ensure_colab_ext", lambda colab_exe=None, allow_download=True: {"ok": True, "wired": True})

    # 含 PowerShell 子表达式注入的账号别名必须直接报错拒绝
    try:
        env_setup.launch_account_login_terminal("$(calc)", is_new=True)
        raise AssertionError("应拒绝非法账号别名")
    except ValueError as exc:
        assert "账号别名" in str(exc)

    # open_ssh_terminal 入口直接白名单拦截含 $() 注入的会话名，同时对合法名称使用单引号字面量
    try:
        colab_bridge.open_ssh_terminal("sess$(calc)")
        raise AssertionError("应拒绝非法会话名")
    except ValueError as exc:
        assert "会话名称" in str(exc)

    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        return object()

    with (
        patch("backend.colab_bridge.sync_session_files"),
        patch("backend.colab_bridge._require_colab_exe", return_value=r"C:\fake\colab.exe"),
        patch("backend.colab_bridge.resolve_colab_uv_python", return_value=None),
        patch("backend.colab_bridge.resolve_ssh_proxy_bridge", return_value=None),
        patch("backend.colab_bridge.shutil.which", return_value=None),
        patch("backend.colab_bridge.subprocess.Popen", side_effect=fake_popen),
    ):
        colab_bridge.open_ssh_terminal("L4-SAFE")

    decoded = base64.b64decode(captured["cmd"][-1]).decode("utf-16-le")
    assert "'L4-SAFE'" in decoded
    assert '"L4-SAFE"' not in decoded


def test_keepalive_uses_isolated_metrics_channel():
    from backend.keepalive import KeepaliveWorker

    called = {}

    def fake_exec_safe(session_name, code, **kwargs):
        called["session_name"] = session_name
        called["kwargs"] = kwargs
        return {"ok": True, "stdout": "COLAB_STATION_PING_OK 123\n", "stderr": ""}

    with patch("backend.keepalive.exec_safe", side_effect=fake_exec_safe):
        w = KeepaliveWorker("L4-KA", 120)
        st = w.ping_once()

    assert st["ok_count"] == 1
    assert called["kwargs"].get("channel") == "metrics"


def test_forwards_api_list_auto_port_timeout_and_cli_foreground_cleanup(monkeypatch):
    import io
    from backend import cli, tunnel_manager

    # 1. GET /api/forwards 与 POST /api/forwards/start（省略 local_port 自动分配）
    client = TestClient(app)
    with patch("backend.server.tunnel_manager.list_forwards", return_value=[{"local_port": 18188, "remote_port": 8188}]):
        r_list = client.get("/api/forwards")
        assert r_list.status_code == 200
        assert r_list.json()["data"][0]["local_port"] == 18188

    with patch(
        "backend.server.tunnel_manager.start_forward",
        return_value={"session_name": "L4-A", "remote_port": 8188, "local_port": 24567, "local_url": "http://127.0.0.1:24567"},
    ) as m_start:
        r_auto = client.post("/api/forwards/start", json={"session_name": "L4-A", "remote_port": 8188})
        assert r_auto.status_code == 200
        assert r_auto.json()["data"]["local_port"] == 24567
        m_start.assert_called_once_with("L4-A", 8188, None)

    # 2. start_forward 超时未就绪应自动终止进程并清理新建 mux；且 stdout 设为 DEVNULL、stderr 自动排空
    tm = tunnel_manager.TunnelManager(prefer_async=False)
    killed_procs = []
    popen_kwargs_list = []

    class HungProc:
        def __init__(self):
            self.pid = 9999
            self.returncode = None
            self.stderr = io.StringIO("warn line\n")

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0
            killed_procs.append(self)

        def wait(self, timeout=None):
            return 0

        def kill(self):
            self.terminate()

    def fake_popen(cmd, **kwargs):
        popen_kwargs_list.append(kwargs)
        return HungProc()

    mux_stopped = []
    monkeypatch.setattr(tm, "get_mux_port", lambda sn: None)
    monkeypatch.setattr(tm, "ensure_mux", lambda sn: 23456)
    monkeypatch.setattr(tm, "stop_mux", lambda sn: mux_stopped.append(sn) or True)

    fake_clock = {"t": 0.0}

    def fake_time():
        fake_clock["t"] += 6.0
        return fake_clock["t"]

    with (
        patch("backend.tunnel_manager.shutil.which", return_value="ssh.exe"),
        patch("backend.tunnel_manager._alloc_free_port", return_value=29999),
        patch("backend.tunnel_manager._port_open", return_value=False),
        patch("backend.tunnel_manager.subprocess.Popen", side_effect=fake_popen),
        patch("backend.tunnel_manager.time.time", side_effect=fake_time),
        patch("backend.tunnel_manager.time.sleep", return_value=None),
    ):
        try:
            tm.start_forward("L4-TIMEOUT", remote_port=8188, local_port=None)
            raise AssertionError("端口未就绪超时应抛出 RuntimeError")
        except RuntimeError as exc:
            assert "连接超时" in str(exc)

    assert len(killed_procs) == 1
    assert mux_stopped == ["L4-TIMEOUT"]
    assert popen_kwargs_list[0]["stdout"] == tunnel_manager.subprocess.DEVNULL

    # 3. CLI forward start --foreground 退出时应调用 stop_all() 同时释放共享 mux
    stop_all_called = []

    class FakeTM:
        def start_forward(self, sn, rp, lp):
            return {"local_port": lp or 25555, "local_url": f"http://127.0.0.1:{lp or 25555}"}

        def stop_all(self):
            stop_all_called.append(True)

    with (
        patch("backend.tunnel_manager.TunnelManager", return_value=FakeTM()),
        patch("backend.cli.time.sleep", side_effect=KeyboardInterrupt),
    ):
        rc = cli.main(["forward", "start", "L4-FG", "8188", "--foreground"])
    assert rc == 130
    assert stop_all_called == [True]


def test_exec_stream_split_rc_marker_future_import_and_idle_disconnect(tmp_path: Path, monkeypatch):
    from backend import safe_exec

    # 1. 验证含 from __future__ import 的首次执行脚本通过语法编译校验
    wrapped = safe_exec._wrap_cwd_init_code("from __future__ import annotations\nx: int = 1\n")
    compile(wrapped, "<test>", "exec")

    # 2. 验证多位数退出码 __COLAB_RC__:12 跨多个 chunk 拆分仍可精准提取退出码且不泄露原始标记
    fake_stream = [
        {"type": "chunk", "stream": "stdout", "text": "hello world\n__COLAB_"},
        {"type": "chunk", "stream": "stdout", "text": "RC__:1"},
        {"type": "chunk", "stream": "stdout", "text": "2\n"},
        {"type": "done", "ok": True, "returncode": 0, "cancelled": False, "elapsed_sec": 0.4, "error": ""},
    ]
    with patch.object(safe_exec.kernel_pool, "execute_stream", return_value=iter(fake_stream)):
        evs = list(safe_exec.exec_stream("L4-SPLIT", "exit 12", language="bash"))

    chunks = "".join(e.get("text", "") for e in evs if e.get("type") == "chunk")
    done_ev = [e for e in evs if e.get("type") == "done"][0]
    assert chunks == "hello world"
    assert "__COLAB_RC__" not in chunks
    assert done_ev["returncode"] == 12
    assert done_ev["ok"] is False

    # 3. 验证重连发现 kernel 已 idle 且未捕获退出码时不再静默返回 ok=True
    fake_idle_stream = [
        {"type": "chunk", "stream": "stderr", "text": "\n[连接保活] 代理切换期间远端任务已结束\n"},
        {
            "type": "done",
            "ok": False,
            "returncode": -3,
            "cancelled": False,
            "disconnected_while_finishing": True,
            "elapsed_sec": 1.2,
            "error": "代理切换期间远端任务已结束，无法确认真实退出码",
        },
    ]
    with patch.object(safe_exec.kernel_pool, "execute_stream", return_value=iter(fake_idle_stream)):
        evs_idle = list(safe_exec.exec_stream("L4-IDLE", "sleep 1", language="bash"))
    done_idle = [e for e in evs_idle if e.get("type") == "done"][0]
    assert done_idle["ok"] is False
    assert done_idle["returncode"] == -3


def test_atomic_config_save_and_frozen_pip_python_resolution(tmp_path: Path, monkeypatch):
    import sys
    import threading

    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(settings, "CONFIG_PATH", cfg_path)

    errors = []

    def _worker(i: int) -> None:
        try:
            settings.save_config({"keepalive_interval_sec": 600 + i})
            loaded = settings.load_config()
            assert isinstance(loaded, dict)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert cfg_path.is_file()
    assert json.loads(cfg_path.read_text(encoding="utf-8"))["keepalive_interval_sec"] >= 600

    # PyInstaller 冻结环境下 _resolve_system_python_cmd 绝不返回 sys.executable
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    with patch("backend.env_setup.shutil.which", side_effect=lambda name: r"C:\Python312\python.exe" if name == "python" else None):
        cmd = env_setup._resolve_system_python_cmd()
    assert cmd == [r"C:\Python312\python.exe"]


def test_local_script_discover_inspect_payload_and_api(tmp_path: Path, monkeypatch):
    from backend import local_scripts

    builtin_sh = PROJECT_ROOT / "scripts" / "start_qwen4_l4_strata.sh"
    builtin_py = PROJECT_ROOT / "scripts" / "start_qwen4_l4_strata.py"

    # 验证项目内置脚本解析结果
    if builtin_sh.is_file() and builtin_py.is_file():
        info_real = local_scripts.inspect_local_script(str(builtin_sh))
        assert Path(info_real["companion_py_path"]).resolve() == builtin_py.resolve()
        by_flag = {p["flag"]: p for p in info_real["params"]}
        for expected_flag in (
            "--tunnel", "--model", "--ctx", "--host", "--port",
            "--vram-reserve-mib", "--vision", "--kv", "--draft-opt", "--ple-direct",
        ):
            assert expected_flag in by_flag
        assert by_flag["--tunnel"]["kind"] == "bool"
        assert by_flag["--tunnel"]["default"] is False
        assert by_flag["--model"]["default"] == "UD-Q6_K_XL"
        model_sugg = [s["value"] for s in by_flag["--model"]["suggestions"]]
        assert model_sugg == ["UD-Q6_K_XL", "UD-IQ4_NL"]
        assert "35B-A3B" not in model_sugg
        assert by_flag["--ctx"]["kind"] == "int"
        assert by_flag["--ctx"]["default"] == 262144
        ctx_sugg = [s["value"] for s in by_flag["--ctx"]["suggestions"]]
        assert ctx_sugg == ["131072", "196608", "262144"]
        assert by_flag["--port"]["default"] == 18080
        assert by_flag["--vram-reserve-mib"]["default"] == 768
        assert by_flag["--vision"]["kind"] == "choice"
        assert by_flag["--vision"]["choices"] == ["cpu", "gpu", "no"]
        assert by_flag["--vision"]["default"] == "cpu"

    # 在隔离临时目录中构造同类 .sh + .py 校验路径重写、远端载荷与不改动原文件
    work_dir = tmp_path / "dist"
    work_dir.mkdir()
    sh_file = work_dir / "demo_launch.sh"
    py_file = work_dir / "demo_launch.py"
    orig_sh_text = '#!/usr/bin/env bash\nset -euo pipefail\nexec python3 -u "/content/drive/MyDrive/AI_Workstation/demo_launch.py" "$@"\n'
    sh_file.write_text(orig_sh_text, encoding="utf-8")
    py_file.write_text(
        '"""示例部署脚本"""\n'
        "import argparse, os\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--tunnel', action='store_true', default=os.environ.get('ENABLE_TUNNEL') == '1')\n"
        "p.add_argument('--model', default=os.environ.get('MODEL_QUANT', 'UD-IQ4_XS'), help='可选 UD-Q4_K_XL')\n"
        "p.add_argument('--ctx', type=int, default=int(os.environ.get('CTX', '262144')))\n"
        "p.add_argument('--vision', default='cpu', choices=['cpu', 'gpu', 'no'])\n",
        encoding="utf-8",
    )

    built = local_scripts.build_local_script_exec_payload(
        str(sh_file),
        script_args={"--model": "UD-Q4_K_XL", "--ctx": "524288", "--tunnel": True, "--vision": "cpu"},
        extra_args="--verbose",
    )
    assert built["cli_args"] == ["--tunnel", "--model", "UD-Q4_K_XL", "--ctx", "524288", "--verbose"]
    assert set(built["synced_files"]) == {"demo_launch.sh", "demo_launch.py"}
    # 原文件不被修改
    assert sh_file.read_text(encoding="utf-8") == orig_sh_text

    # 校验传入远端的载荷中 .sh 副本已重写为远端 /tmp/.../demo_launch.py
    ns: dict = {}
    exec(built["py_payload"].split("print(f\"[本地脚本同步]", 1)[0], ns)
    assert "/tmp/colab_station_scripts/" in built["remote_dir"]
    import base64 as _b64

    rewritten_sh = _b64.b64decode(ns["_files_b64"]["demo_launch.sh"]).decode("utf-8")
    assert f"{built['remote_dir']}/demo_launch.py" in rewritten_sh
    assert "/content/drive/MyDrive" not in rewritten_sh

    # 验证 API: /api/local-scripts/discover, /api/local-scripts/inspect, /api/presets, /api/exec/stream
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(settings, "CONFIG_PATH", cfg_path)
    monkeypatch.setattr(local_scripts, "_default_search_dirs", lambda: [work_dir])

    client = TestClient(app)
    r_disc = client.get("/api/local-scripts/discover")
    assert r_disc.status_code == 200
    items = r_disc.json()["data"]
    assert len(items) == 1
    assert items[0]["script_name"] == "demo_launch.sh"
    assert items[0]["companion_py_name"] == "demo_launch.py"

    r_insp = client.post("/api/local-scripts/inspect", json={"script_path": str(sh_file)})
    assert r_insp.status_code == 200
    assert len(r_insp.json()["data"]["params"]) == 4

    r_preset = client.post(
        "/api/presets",
        json={
            "id": "local_demo",
            "name": "本地启动演示",
            "description": "测试本地脚本预设",
            "language": "bash",
            "command": built["preview_cmd"],
            "source_type": "local_script",
            "local_script_path": str(sh_file),
            "companion_py_path": str(py_file),
            "script_args": {"--model": "UD-Q4_K_XL", "--ctx": 524288, "--tunnel": True},
            "extra_args": "",
        },
    )
    assert r_preset.status_code == 200
    saved_p = next(p for p in r_preset.json()["data"] if p["id"] == "local_demo")
    assert saved_p["source_type"] == "local_script"
    assert saved_p["script_args"]["--model"] == "UD-Q4_K_XL"

    fake_events = [
        {"type": "chunk", "stream": "stdout", "text": "[本地脚本同步] ok\n"},
        {"type": "done", "ok": True, "returncode": 0, "cancelled": False, "elapsed_sec": 0.3},
    ]
    with patch("backend.server.safe_exec.exec_local_script_stream", return_value=iter(fake_events)) as m_stream:
        with client.stream(
            "POST",
            "/api/exec/stream",
            json={
                "session_name": "L4-LOCAL",
                "code": "",
                "language": "bash",
                "local_script": {
                    "script_path": str(sh_file),
                    "companion_py_path": str(py_file),
                    "script_args": {"--tunnel": True},
                    "extra_args": "",
                },
            },
        ) as resp:
            assert resp.status_code == 200
            body = "".join(resp.iter_text())
    assert "[本地脚本同步] ok" in body
    assert m_stream.called


def test_soft_reset_kills_outer_server_py_and_protects_system_daemons(tmp_path: Path):
    import contextlib
    import io
    from backend import safe_exec

    # 1. 验证远端软重置脚本本身语法合法
    compile(safe_exec._SOFT_RESET_REMOTE_SCRIPT, "<soft_reset>", "exec")

    # 2. 在本地模拟 Linux /proc 树，验证非 GPU 外层 serve/server.py(1596) + cloudflared(1700) + GPU 进程(1601) 全部被清理，
    #    同时 sshd(500)、jupyter-server(200)、drivefs(300) 与自身内核(999) 受到严格保护
    fake_proc = {
        1: (0, 1, "/sbin/init", "/"),
        200: (1, 200, "/usr/local/bin/jupyter-server --port=8080", "/"),
        300: (1, 300, "/opt/google/drive/drivefs --mount=/content/drive", "/"),
        500: (1, 500, "/usr/sbin/sshd -D -p 2222", "/"),
        999: (200, 999, "/usr/bin/python3 -m colab_kernel_launcher", "/content"),
        1596: (1, 1596, "/content/PolyStrata/.venv/bin/python /content/PolyStrata/terminal/serve/server.py --port 18080", "/content/PolyStrata/terminal"),
        1601: (1596, 1596, "/content/PolyStrata/terminal/engine-poly/strata-poly --port 18080", "/content/PolyStrata/terminal"),
        1700: (1, 1700, "/usr/local/bin/cloudflared tunnel --url http://127.0.0.1:18080", "/content"),
    }
    killed_signals = []
    killed_pgids = []

    class FakeOS:
        @staticmethod
        def getpid():
            return 999

        @staticmethod
        def listdir(path):
            assert path == "/proc"
            return [str(p) for p in fake_proc]

        @staticmethod
        def readlink(path):
            pid = int(path.split("/")[2])
            return fake_proc[pid][3]

        @staticmethod
        def kill(pid, sig):
            killed_signals.append((pid, sig))

        @staticmethod
        def killpg(pgid, sig):
            killed_pgids.append((pgid, sig))

    class FakeSubproc:
        @staticmethod
        def run(cmd, **kwargs):
            class R:
                returncode = 0
                stdout = "1601\n"

            return R()

    def fake_open(path, mode="r", **kwargs):
        pid = int(str(path).split("/")[2])
        ppid, pgid, cmdline, _ = fake_proc[pid]
        if str(path).endswith("/stat"):
            return io.StringIO(f"{pid} (proc) S {ppid} {pgid} {pgid} 0 -1\n")
        if str(path).endswith("/cmdline"):
            return io.BytesIO(cmdline.encode("utf-8").replace(b" ", b"\x00"))
        raise FileNotFoundError(path)

    class FakeSignal:
        SIGTERM = 15
        SIGKILL = 9

    class FakeTime:
        @staticmethod
        def sleep(_s):
            pass

    # 替换脚本内 import 后的对象引用，执行并捕获 __RESET_JSON__
    patched_script = (
        safe_exec._SOFT_RESET_REMOTE_SCRIPT
        .replace("import os\n", "os = _fake_os\n")
        .replace("import signal\n", "signal = _fake_signal\n")
        .replace("import subprocess\n", "subprocess = _fake_subproc\n")
        .replace("import time\n", "time = _fake_time\n")
    )
    ns = {
        "_fake_os": FakeOS,
        "_fake_signal": FakeSignal,
        "_fake_subproc": FakeSubproc,
        "_fake_time": FakeTime,
        "open": fake_open,
    }
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        exec(patched_script, ns)
    out = buf.getvalue()
    assert "__RESET_JSON__:" in out
    parsed = json.loads(out.split("__RESET_JSON__:", 1)[1].strip())
    assert parsed["killed_gpu_pids"] == [1601]
    assert 1596 in parsed["killed_bg_pids"]
    assert 1700 in parsed["killed_bg_pids"]
    # 确认系统基础设施零误杀
    all_hit_pids = {p for p, _ in killed_signals} | {g for g, _ in killed_pgids}
    assert not ({1, 200, 300, 500, 999} & all_hit_pids)
    # 确认 serve/server.py(1596) 与 cloudflared(1700) 进程组均收到 SIGTERM 与 SIGKILL
    assert (1596, 15) in killed_pgids and (1596, 9) in killed_pgids
    assert (1700, 15) in killed_pgids and (1700, 9) in killed_pgids


def test_code_review_hardening_fixes(tmp_path: Path, monkeypatch):
    from backend import keepalive, local_scripts, safe_exec, server

    # 1. keepalive 遇到异常自愈，不导致线程死亡与永久假活
    with patch("backend.keepalive.exec_safe", side_effect=RuntimeError("boom")):
        w = keepalive.KeepaliveWorker("L4-KA-ERR", 60)
        st = w.ping_once()
        assert st["fail_count"] == 1
        assert "boom" in st["last_status"]

    # 2. stop_runtime 同时删除根与账户侧 sessions.json，sync_session_files 不会把死会话复活
    monkeypatch.setattr(colab_bridge, "COLAB_CONFIG_ROOT", tmp_path)
    monkeypatch.setattr(colab_bridge, "_active_account_name", lambda: "acct1")
    acct_dir = tmp_path / "accounts" / "acct1"
    acct_dir.mkdir(parents=True)
    rec = {"L4-DEAD": {"endpoint": "ep-dead", "token": "t1"}, "L4-ALIVE": {"endpoint": "ep-alive", "token": "t2"}}
    (tmp_path / "sessions.json").write_text(json.dumps(rec), encoding="utf-8")
    (acct_dir / "sessions.json").write_text(json.dumps(rec), encoding="utf-8")
    with patch("backend.colab_bridge._run_colab", return_value=(0, "stopped", "")):
        colab_bridge.stop_runtime("L4-DEAD")
    colab_bridge.sync_session_files()
    assert "L4-DEAD" not in json.loads((tmp_path / "sessions.json").read_text(encoding="utf-8"))
    assert "L4-DEAD" not in json.loads((acct_dir / "sessions.json").read_text(encoding="utf-8"))

    # 3. _select_or_start_kernel 清理孤立内核时绝不误删 busy 内核
    pool = safe_exec._PersistentKernelPool()
    cleaned_ids = []

    class FakeResp:
        def __init__(self, data):
            self.status_code = 200
            self._data = data

        def json(self):
            return self._data

        def raise_for_status(self):
            pass

    class FakeHttp:
        def get(self, url, headers=None):
            return FakeResp(
                [
                    {"id": "k-chosen", "execution_state": "idle", "last_activity": "2099-01-01T00:00:05Z"},
                    {"id": "k-busy-web", "execution_state": "busy", "last_activity": "2099-01-01T00:00:04Z"},
                    {"id": "k-idle-recent", "execution_state": "idle", "last_activity": "2099-01-01T00:00:04Z"},
                    {"id": "k-idle-1", "execution_state": "idle", "last_activity": "2020-01-01T00:00:01Z"},
                    {"id": "k-idle-2", "execution_state": "idle", "last_activity": "2020-01-01T00:00:02Z"},
                    {"id": "k-idle-3", "execution_state": "idle", "last_activity": "2020-01-01T00:00:03Z"},
                ]
            )

    monkeypatch.setattr(pool, "_get_http_client", lambda proxy_url: FakeHttp())
    monkeypatch.setattr(pool, "_cleanup_orphan_kernels_bg", lambda _u, _h, ids, _p: cleaned_ids.extend(ids))
    monkeypatch.setattr(safe_exec, "_save_session_kernel_state", lambda *a, **kw: None)
    ent = pool._entry("L4-ORPHAN", "default")
    kid = pool._select_or_start_kernel(ent, {"url": "https://x.colab.dev", "token": "t"}, None)
    assert kid == "k-chosen"
    assert "k-busy-web" not in cleaned_ids
    assert "k-idle-recent" not in cleaned_ids
    assert set(cleaned_ids) == {"k-idle-1", "k-idle-2", "k-idle-3"}

    # 4. execute_stream 消费者提前弃用（GeneratorExit）时自动 interrupt + 关闭 WS
    interrupted = []
    closed_ws = []

    class YieldOnceWS:
        def __init__(self):
            self.mid = ""

        def send(self, text):
            self.mid = json.loads(text)["header"]["msg_id"]

        def recv(self, timeout=1):
            return json.dumps({"parent_header": {"msg_id": self.mid}, "msg_type": "stream", "content": {"name": "stdout", "text": "hi\n"}})

        def close(self):
            closed_ws.append(True)

    ent2 = pool._entry("L4-ABANDON", "default")
    ent2.ws = YieldOnceWS()
    ent2.url = "https://x.colab.dev"
    ent2.token = "tok"
    ent2.kernel_id = "k1"
    monkeypatch.setattr(pool, "_connect_ws", lambda *a, **kw: None)
    monkeypatch.setattr(pool, "interrupt", lambda sn, channel="default": interrupted.append((sn, channel)) or True)
    gen = pool.execute_stream("L4-ABANDON", "print('hi')")
    first = next(gen)
    assert first["type"] == "chunk"
    gen.close()
    assert interrupted == [("L4-ABANDON", "default")]
    assert closed_ws == [True]

    # 5. _stop_runtime_and_resources 即使 stop_runtime 失败仍清理端口转发
    fw_closed = []
    with (
        patch("backend.server.keepalive_manager.stop"),
        patch("backend.server.safe_exec.invalidate_session"),
        patch("backend.server.colab_bridge.stop_runtime", side_effect=RuntimeError("remote fail")),
        patch("backend.server.tunnel_manager.stop_session_forwards", side_effect=lambda sn: fw_closed.append(sn) or [18188]),
    ):
        try:
            server._stop_runtime_and_resources("L4-FAILSTOP")
            raise AssertionError("应透传 stop_runtime 异常")
        except RuntimeError:
            pass
    assert fw_closed == ["L4-FAILSTOP"]

    # 6. local_scripts.build_cli_args 保留 Windows 反斜杠路径
    argv = local_scripts.build_cli_args([], {}, extra_args=r'--path "C:\Users\demo\model.gguf"')
    assert argv == ["--path", r"C:\Users\demo\model.gguf"]


def test_second_round_code_review_security_and_stability_fixes(tmp_path: Path, monkeypatch):
    import pytest
    from backend import cli, provisioner, safe_exec, server, tunnel_manager

    # C-1: 本地随机令牌鉴权 + 同端口 Origin 校验 + 安全响应头 + 首页 meta 注入
    server.configure_runtime_security(port=18765, api_token="sec-tok-123")
    try:
        client = TestClient(app)
        assert client.get("/api/settings").status_code == 401
        assert client.get("/api/settings", headers={"X-Colab-Token": "wrong"}).status_code == 401
        assert client.get(
            "/api/settings",
            headers={"X-Colab-Token": "sec-tok-123", "Origin": "http://127.0.0.1:9999"},
        ).status_code == 403

        r_ok = client.get(
            "/api/settings",
            headers={"X-Colab-Token": "sec-tok-123", "Origin": "http://127.0.0.1:18765"},
        )
        assert r_ok.status_code == 200
        assert r_ok.headers.get("x-content-type-options") == "nosniff"
        assert r_ok.headers.get("x-frame-options") == "DENY"

        r_idx = client.get("/")
        assert r_idx.status_code == 200
        assert 'meta name="colab-station-token" content="sec-tok-123"' in r_idx.text
        assert "no-store" in (r_idx.headers.get("cache-control") or "")
    finally:
        server.configure_runtime_security(port=None, api_token=None)

    # H-1 & H-3: session_name 命令注入与 account_name 路径遍历拦截
    with pytest.raises(ValueError):
        settings.validate_session_name("L4 & calc.exe")
    with pytest.raises(ValueError):
        tunnel_manager.build_ssh_proxy_command("L4|whoami")
    with pytest.raises(ValueError):
        colab_bridge._account_sessions_file("../../etc")

    # H-4: adopt_runtime 指定 endpoint 不存在时必须报错，禁止回落绑定其他实例
    captured_code = []
    monkeypatch.setattr(colab_bridge, "_active_account_name", lambda: "acct1")
    with patch("backend.colab_bridge._run_uv_colab_python", side_effect=lambda code, **kw: captured_code.append(code) or {"adopted": True}):
        with patch("backend.colab_bridge.sync_session_files"):
            colab_bridge.adopt_runtime(session_name="L4-SPEC", endpoint="ep-target")
    assert "服务端未找到指定 endpoint" in captured_code[0]

    # H-5: provisioner 未查到真实硬件时不伪造 matched_target=True
    mgr = provisioner.ProvisionTaskManager()
    with (
        patch("backend.provisioner.colab_bridge.create_runtime", return_value={"created": True, "session_name": "L4-UNVERIFIED"}),
        patch("backend.provisioner.colab_bridge.list_runtimes", return_value=[]),
        patch("backend.provisioner.time.sleep", return_value=None),
    ):
        snap = mgr.start(
            session_name="L4-UNVERIFIED",
            gpu="L4",
            max_retries=1,
            mismatch_action="accept",
            notify_on_success=False,
        )
        tid = snap["task_id"]
        deadline = time.time() + 5
        while time.time() < deadline:
            cur = mgr.snapshot(tid)
            if not cur["running"]:
                break
            time.sleep(0.05)
    assert cur["status"] == "success"
    assert cur["result"]["matched_target"] is False
    assert cur["result"]["verified"] is False

    # H-6: invalidate 在 ent.lock 被占用时不阻塞，立即设置 closing 并触发 interrupt
    pool = safe_exec._PersistentKernelPool()
    ent = pool._entry("L4-BUSY-LOCK", "default")
    interrupted = []
    monkeypatch.setattr(pool, "interrupt", lambda sn, channel="default": interrupted.append((sn, channel)) or True)
    ent.lock.acquire()
    try:
        t0 = time.monotonic()
        pool.invalidate("L4-BUSY-LOCK")
        assert time.monotonic() - t0 < 0.5
        assert ent.closing.is_set()
        assert interrupted == [("L4-BUSY-LOCK", "default")]
    finally:
        ent.lock.release()

    # M-2: CLI 参数值中含 "--json" 不应误判全局 JSON 模式
    parsed = cli.build_parser().parse_args(["exec", "L4-1", "-c", "echo --json"])
    assert not getattr(parsed, "json", False)

    # M-6: CLI 读取 GBK 编码本地脚本
    gbk_script = tmp_path / "cn_gbk.sh"
    gbk_script.write_bytes("echo 你好世界\n".encode("gb18030"))
    assert "你好世界" in cli._read_text_auto(gbk_script)

    # M-8: config.json 损坏时自动备份为 .corrupt.*.bak 并返回默认配置
    bad_cfg = tmp_path / "broken_config.json"
    bad_cfg.write_text("{broken json", encoding="utf-8")
    monkeypatch.setattr(settings, "CONFIG_PATH", bad_cfg)
    loaded = settings.load_config()
    assert isinstance(loaded, dict)
    baks = list(tmp_path.glob("broken_config.json.corrupt.*.bak"))
    assert len(baks) == 1


def test_builtin_qwen4_strata_script_bundled_and_fallback():
    from backend import local_scripts

    builtin_sh = settings.BUILTIN_SCRIPTS_DIR / "start_qwen4_l4_strata.sh"
    builtin_py = settings.BUILTIN_SCRIPTS_DIR / "start_qwen4_l4_strata.py"
    assert builtin_sh.is_file()
    assert builtin_py.is_file()

    # 1. 自动发现包含内置脚本且不会因 dist 同名文件重复列出
    discovered = local_scripts.discover_local_scripts()
    matches = [d for d in discovered if d["script_name"] == "start_qwen4_l4_strata.sh"]
    assert len(matches) == 1
    assert matches[0]["builtin"] is True
    assert matches[0]["companion_py_name"] == "start_qwen4_l4_strata.py"

    # 2. 模拟单文件 EXE 重启后旧 _MEIPASS 路径失效，应自动回退至当前 BUILTIN_SCRIPTS_DIR
    stale_sh = r"C:\Users\demo\AppData\Local\Temp\_MEI99999\scripts\start_qwen4_l4_strata.sh"
    stale_py = r"C:\Users\demo\AppData\Local\Temp\_MEI99999\scripts\start_qwen4_l4_strata.py"
    info = local_scripts.inspect_local_script(stale_sh, stale_py)
    assert Path(info["script_path"]).resolve() == builtin_sh.resolve()
    assert Path(info["companion_py_path"]).resolve() == builtin_py.resolve()
    flags = {p["flag"] for p in info["params"]}
    assert {"--model", "--ctx", "--tunnel", "--vision", "--hf-token", "--api-key"}.issubset(flags)

    # 3. 默认预设中包含内置 Qwen4 脚本条目
    ids = {p["id"] for p in settings.DEFAULT_PRESET_SCRIPTS}
    assert "preset_qwen4_l4_strata" in ids


def test_local_script_override_command_respects_console_edits():
    from backend import local_scripts

    builtin_sh = settings.BUILTIN_SCRIPTS_DIR / "start_qwen4_l4_strata.sh"
    built = local_scripts.build_local_script_exec_payload(
        str(builtin_sh),
        script_args={"--model": "UD-Q6_K", "--hf-token": "hf_demo", "--api-key": "sk-demo"},
        override_command="bash start_qwen4_l4_strata.sh --model UD-IQ4_XS --hf-token hf_demo --api-key sk-demo",
    )
    assert built["cli_args"] == ["--model", "UD-IQ4_XS", "--hf-token", "hf_demo", "--api-key", "sk-demo"]
    assert "UD-IQ4_XS" in built["py_payload"]
    assert "UD-Q6_K" not in built["py_payload"]

    # 用户把命令删空参数只保留脚本名时，同样应覆盖掉旧的 script_args
    built_bare = local_scripts.build_local_script_exec_payload(
        str(builtin_sh),
        script_args={"--model": "UD-Q6_K"},
        override_command="bash start_qwen4_l4_strata.sh",
    )
    assert built_bare["cli_args"] == []


def test_async_ssh_single_layer_tunnel_url_bridge_and_multiplex(monkeypatch):
    import asyncio
    import socket
    from backend import async_ssh_tunnel, tunnel_manager

    assert async_ssh_tunnel.is_async_ssh_available() is True

    # 1. 验证 /colab/ssh WS URL 构造与私钥/公钥生成
    ws_url = async_ssh_tunnel.build_colab_ssh_ws_url("https://demo.colab.googleusercontent.com/", "tok-xyz")
    assert ws_url.startswith("wss://demo.colab.googleusercontent.com/colab/ssh?")
    assert "colab-runtime-proxy-token=tok-xyz" in ws_url
    assert "colab-client-agent=ssh-mode-proxy" in ws_url

    key, pubkey = async_ssh_tunnel.load_or_generate_ssh_key()
    assert key is not None
    assert pubkey.startswith(("ssh-ed25519 ", "ecdsa-sha2-"))

    # 2. 验证 _WsSocketBridge 全双工传输 256 KiB 大包无损且不阻塞
    async def _run_bridge_roundtrip() -> bytes:
        q_in: asyncio.Queue[bytes | None] = asyncio.Queue()
        sent_chunks: list[bytes] = []

        class EchoFakeWS:
            async def send(self, data: bytes) -> None:
                sent_chunks.append(bytes(data))
                await q_in.put(bytes(data))

            async def close(self) -> None:
                await q_in.put(None)

            def __aiter__(self):
                return self

            async def __anext__(self) -> bytes:
                item = await q_in.get()
                if item is None:
                    raise StopAsyncIteration
                return item

        s_peer, s_ws = socket.socketpair()
        s_peer.setblocking(False)
        s_ws.setblocking(False)
        bridge = async_ssh_tunnel._WsSocketBridge(EchoFakeWS(), s_ws)
        await bridge.start()
        reader, writer = await asyncio.open_connection(sock=s_peer)
        payload = (b"QWEN4-256K-CONTEXT-" * 14000)[: 256 * 1024]
        writer.write(payload)
        await writer.drain()
        received = await asyncio.wait_for(reader.readexactly(len(payload)), timeout=5.0)
        writer.close()
        await bridge.close()
        assert b"".join(sent_chunks) == payload
        return received

    got = asyncio.run(_run_bridge_roundtrip())
    assert len(got) == 256 * 1024

    # 3. 验证 TunnelManager 默认走单层 AsyncSSH 多路复用：多端口转发 + mux 共享 1 条连接
    tm = tunnel_manager.TunnelManager()
    assert tm._use_async_engine() is True

    connect_count = []
    closed_listeners = []

    class FakeListener:
        def __init__(self, port: int):
            self._port = port

        def get_port(self) -> int:
            return self._port

        def close(self) -> None:
            closed_listeners.append(self._port)

    class FakeConn:
        def __init__(self):
            self._closed = False

        def is_closed(self) -> bool:
            return self._closed

        def close(self) -> None:
            self._closed = True

        async def forward_local_port(self, _lh, lport, _rh, _rport):
            return FakeListener(lport or 34567)

    class FakeBridge:
        closed = False
        last_error = None

        async def close(self) -> None:
            self.closed = True

    async def fake_connect_session(sn: str):
        connect_count.append(sn)
        return async_ssh_tunnel._SessionTunnel(session_name=sn, conn=FakeConn(), bridge=FakeBridge())

    monkeypatch.setattr(tm._async_engine, "_connect_session", fake_connect_session)
    with patch("backend.tunnel_manager._port_open", return_value=False):
        f1 = tm.start_forward("L4-SINGLE", remote_port=18080, local_port=18080)
        f2 = tm.start_forward("L4-SINGLE", remote_port=8188, local_port=18188)
        mux_p = tm.ensure_mux("L4-SINGLE")

    assert f1["transport"] == "asyncssh" and f1["local_port"] == 18080
    assert f2["transport"] == "asyncssh" and f2["local_port"] == 18188
    assert mux_p == 34567
    # 关键断言：2 个端口转发 + 1 个交互终端 mux 仅建立 1 条底层 WS+SSH 连接
    assert connect_count == ["L4-SINGLE"]
    assert len(tm.list_forwards()) == 2

    closed = tm.stop_session_forwards("L4-SINGLE")
    assert set(closed) == {18080, 18188}
    assert tm.list_forwards() == []
    assert 34567 in closed_listeners


def test_async_ssh_tunnel_cleanup_and_429_retry(monkeypatch):
    import asyncio
    import socket
    from types import SimpleNamespace
    from websockets.exceptions import InvalidStatus
    from backend import async_ssh_tunnel, tunnel_manager

    # 1. 验证 _WsSocketBridge.close() 在 ws.close() 异常时仍强制关闭底层 transport
    transport_closed = []

    class FakeTransport:
        def close(self) -> None:
            transport_closed.append(True)

    class BrokenWS:
        transport = FakeTransport()

        async def close(self) -> None:
            raise RuntimeError("half-open close failed")

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(30)
            return b""

    async def _test_bridge_force_close():
        s_peer, s_ws = socket.socketpair()
        s_peer.setblocking(False)
        s_ws.setblocking(False)
        bridge = async_ssh_tunnel._WsSocketBridge(BrokenWS(), s_ws)
        await bridge.start()
        await bridge.close()
        s_peer.close()
        assert bridge.closed is True

    asyncio.run(_test_bridge_force_close())
    assert transport_closed == [True]

    # 2. 验证 stop_forward 移除最后一个转发（且无 mux_listener）时主动释放底层会话
    tm = tunnel_manager.TunnelManager()
    bridge_closed = []

    class FakeListener:
        def __init__(self, port: int):
            self._port = port

        def get_port(self) -> int:
            return self._port

        def close(self) -> None:
            pass

    class FakeConn:
        def __init__(self):
            self._closed = False

        def is_closed(self) -> bool:
            return self._closed

        def close(self) -> None:
            self._closed = True

        async def wait_closed(self) -> None:
            return None

        async def forward_local_port(self, _lh, lport, _rh, _rport):
            return FakeListener(lport or 34568)

    class FakeBridge:
        closed = False
        last_error = None

        async def close(self) -> None:
            self.closed = True
            bridge_closed.append(True)

    async def fake_connect(sn: str):
        return async_ssh_tunnel._SessionTunnel(session_name=sn, conn=FakeConn(), bridge=FakeBridge())

    monkeypatch.setattr(tm._async_engine, "_connect_session", fake_connect)
    with patch("backend.tunnel_manager._port_open", return_value=False):
        tm.start_forward("L4-IDLE", remote_port=18080, local_port=18180)
    assert tm._async_engine.has_session("L4-IDLE") is True
    tm.stop_forward(18180)
    assert tm._async_engine.has_session("L4-IDLE") is False
    assert bridge_closed == [True]

    # 3. 验证 _open_ws 遇到短暂 HTTP 429 自动触发远端僵尸 sshd 清理并退避重试成功
    attempts = []
    cleaned_sessions = []
    fake_ws = object()

    async def fake_ws_connect(*_args, **_kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            raise InvalidStatus(SimpleNamespace(status_code=429, body=b"too many ssh sessions"))
        return fake_ws

    async def fake_sleep(_sec: float) -> None:
        return None

    def fake_cleanup_zombie(sn: str) -> int:
        cleaned_sessions.append(sn)
        return 1

    async def _test_429_retry():
        engine = async_ssh_tunnel.AsyncSSHTunnelEngine()
        with (
            patch("websockets.asyncio.client.connect", side_effect=fake_ws_connect),
            patch("backend.safe_exec._effective_proxy_url", return_value=""),
            patch(
                "backend.safe_exec.kernel_pool._ensure_fresh_session",
                return_value={"url": "https://example.colab.google", "token": "tok"},
            ),
            patch("backend.async_ssh_tunnel.cleanup_remote_zombie_sshd", side_effect=fake_cleanup_zombie),
            patch("backend.async_ssh_tunnel.asyncio.sleep", side_effect=fake_sleep),
        ):
            ws = await engine._open_ws("L4-RETRY", "ssh-ed25519 AAAA")
            assert ws is fake_ws

    asyncio.run(_test_429_retry())
    assert len(attempts) == 2
    assert cleaned_sessions == ["L4-RETRY"]


def test_console_auto_clear_checkbox_and_command_echo_ui():
    html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    css = (PROJECT_ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
    js = (PROJECT_ROOT / "frontend" / "app.js").read_text(encoding="utf-8")

    # 1. 复选框位于终端顶栏、状态标签左侧且默认不勾选
    cb_idx = html.find('id="console-auto-clear"')
    st_idx = html.find('id="console-status"')
    assert cb_idx != -1 and st_idx != -1 and cb_idx < st_idx
    cb_tag = html[max(0, cb_idx - 40) : cb_idx + 40]
    assert "checked" not in cb_tag

    # 2. 样式与历史保留/命令回显逻辑存在
    assert ".term-auto-clear" in css
    assert "CONSOLE_AUTO_CLEAR_KEY" in js
    assert "prepareConsoleOutputForCommand" in js
    assert "initConsoleAutoClearToggle()" in js


def test_qwen4_script_exposes_polystrata_poly12_options():
    from backend import local_scripts

    builtin_sh = PROJECT_ROOT / "scripts" / "start_qwen4_l4_strata.sh"
    info = local_scripts.inspect_local_script(str(builtin_sh))
    by_flag = {p["flag"]: p for p in info["params"]}

    assert by_flag["--kv"]["kind"] == "choice"
    assert by_flag["--kv"]["default"] == "nvfp4"
    assert by_flag["--kv"]["choices"] == ["nvfp4", "q8_0", "fp16"]
    assert by_flag["--draft-opt"]["kind"] == "choice"
    assert by_flag["--draft-opt"]["default"] == "on"
    assert by_flag["--draft-opt"]["choices"] == ["on", "off"]
    assert by_flag["--ple-direct"]["kind"] == "bool"
    assert by_flag["--ple-direct"]["default"] is False
    model_vals = [s["value"] for s in by_flag["--model"].get("suggestions", [])]
    assert "UD-IQ4_NL" in model_vals
    assert "UD-Q6_K_XL" in model_vals
















