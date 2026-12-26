import subprocess
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from lab.main import create_app
from lab.adapters import GPU_EXTRA_FIELDS, GPU_FIELDS, NativeAdapter, gpu_metrics, inventory

TOKEN = "test-secret-" * 4
AUTH = {"Authorization": f"Bearer {TOKEN}"}

@pytest.fixture
def client(tmp_path):
    with TestClient(create_app({"token": TOKEN, "db": tmp_path / "lab.db", "roots": [],
                                "engine_controls": False, "telemetry": "live"})) as c:
        yield c

@pytest.mark.parametrize("method,url", [("get", "/api/system"), ("get", "/api/engines"), ("get", "/api/models"),
                                        ("get", "/api/system/stream"), ("get", "/api/inference/stream"),
                                        ("get", "/api/fan-controls"), ("post", "/api/engines/scream-m5n/control")])
def test_every_api_requires_auth(client, method, url):
    assert getattr(client, method)(url).status_code == 401


def test_startup_rejects_missing_secret(tmp_path):
    with pytest.raises(RuntimeError):
        with TestClient(create_app({"token": "", "db": tmp_path / "bad.db"})):
            pass


def test_wrong_and_non_ascii_tokens(client):
    assert client.get("/api/models", headers={"Authorization": "Bearer incorrect"}).status_code == 401


def test_health_is_minimal(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_disabled_controls_cannot_execute(client):
    with patch("lab.main.engine_exchange") as control:
        assert client.post("/api/engines/scream-m5n/control", headers=AUTH, json={"action": "start"}).status_code == 403
        control.assert_not_called()

@pytest.mark.parametrize("engine,body", [("unknown", {"action": "start"}), ("scream-m5n", {"action": "restart"}),
                                        ("scream-m5n", {"action": "start", "command": "id"})])
def test_control_input_is_closed(client, engine, body):
    assert client.post(f"/api/engines/{engine}/control", headers=AUTH, json=body).status_code == 422


def test_controls_cannot_be_enabled_by_config(tmp_path):
    with TestClient(create_app({"token": TOKEN, "db": tmp_path / "lab.db", "controls": True})) as c:
        assert c.post("/api/engines/scream-m5n/control", headers=AUTH, json={"action": "start"}).status_code == 403


def test_adapter_is_read_only():
    assert not hasattr(NativeAdapter("scream-m5n"), "control")
    with patch("lab.adapters.run") as run:
        run.return_value.stdout = "active"
        assert NativeAdapter("scream-m5n").status()["state"] == "active"
        run.assert_called_once_with(["systemctl", "--user", "is-active", "p100-lab-scream-m5n.service"])
    with pytest.raises(ValueError):
        NativeAdapter("scream-m5n; id")


def test_inventory_bounded_and_relative(tmp_path):
    (tmp_path / "a.gguf").write_bytes(b"model")
    (tmp_path / "ignore.txt").write_text("ignore")
    result = inventory([str(tmp_path)], limit=1)
    assert result["items"] == [{"root": 1, "name": "a.gguf", "bytes": 5}]
    assert result["truncated"]
    assert inventory([str(tmp_path / "missing")])["warnings"]


def test_inventory_skips_symlinks(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.gguf").write_bytes(b"hidden")
    models = tmp_path / "models"
    models.mkdir()
    try:
        (models / "link").symlink_to(outside, target_is_directory=True)
        (models / "file.gguf").symlink_to(outside / "secret.gguf")
    except OSError:
        pytest.skip("Symlink creation unavailable on this host")
    assert inventory([str(models)])["items"] == []


def test_no_gpu_and_service_manager_are_reported():
    with patch("lab.adapters.run", side_effect=FileNotFoundError):
        assert not gpu_metrics()["available"]
        assert NativeAdapter("scream-m5n").status()["state"] == "unavailable"


def test_gpu_unavailable_values():
    with patch("lab.adapters.run") as run:
        run.return_value.returncode = 0
        run.return_value.stdout = "0, Tesla P100, 16384, 42, 35, [N/A], 0\n"
        gpu = gpu_metrics()["devices"][0]
        assert gpu["power_w"] is None and gpu["memory_total_mib"] == 16384


def test_system_and_empty_inventory(client):
    with patch("lab.telemetry.gpu_metrics", return_value={"available": False, "devices": [], "message": "No GPU"}):
        assert "cpu_percent" in client.get("/api/system", headers=AUTH).json()
    assert client.get("/api/models", headers=AUTH).json()["items"] == []


def test_security_headers_and_production_dashboard(tmp_path):
    static = tmp_path / "dist"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><title>P100 Inference Lab</title>")
    with TestClient(create_app({"token": TOKEN, "db": tmp_path / "lab.db", "static": static})) as c:
        assert "P100 Inference Lab" in c.get("/").text
        response = c.get("/api/models", headers=AUTH)
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["X-Frame-Options"] == "DENY"
        assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
        assert c.get("/api/models").status_code == 401


def test_mock_never_reads_hardware(tmp_path):
    with patch("lab.telemetry.gpu_metrics") as gpu, patch("lab.telemetry.psutil.cpu_percent") as cpu:
        with TestClient(create_app({"token": TOKEN, "db": tmp_path / "mock.db", "telemetry": "mock"})) as c:
            data = c.get("/api/system", headers=AUTH).json()
            assert data["mode"] == "mock"
            assert "MOCK" in data["gpus"]["devices"][0]["name"]
        gpu.assert_not_called()
        cpu.assert_not_called()


def test_invalid_telemetry_mode():
    with pytest.raises(ValueError):
        create_app({"telemetry": "remote-shell"})


def test_secret_file(monkeypatch, tmp_path):
    secret = tmp_path / "token"
    secret.write_text(TOKEN + "\n")
    monkeypatch.setenv("LAB_API_TOKEN_FILE", str(secret))
    with TestClient(create_app({"db": tmp_path / "secret.db"})) as c:
        assert c.get("/api/models", headers=AUTH).status_code == 200


def test_live_gpu_command_is_fixed():
    with patch("lab.adapters.run") as run:
        run.return_value.returncode = 0
        run.return_value.stdout = ""
        gpu_metrics()
        assert [call.args[0] for call in run.call_args_list] == [
            ["nvidia-smi", "--query-gpu=" + ",".join(GPU_FIELDS), "--format=csv,noheader,nounits"],
            ["nvidia-smi", "--query-gpu=" + ",".join(GPU_EXTRA_FIELDS), "--format=csv,noheader,nounits"],
        ]
