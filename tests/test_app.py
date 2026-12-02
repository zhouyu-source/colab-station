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
    assert res_adopt.status_code == 404
    assert res_comfy.status_code == 404
    assert res_test_notify.status_code == 404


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
    assert "登录 Google 账号" not in html
    assert "toggleMountDrive" in js
    assert "云盘：已挂载" in js
    assert "心跳：已开启" in js
    assert "心跳：已关闭" in js
    assert '[data-theme="light"]' in css
    assert "toggleTheme" in js
    assert "confirmImportPresets" in js
    assert "removeAccount" in js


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
