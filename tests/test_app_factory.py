from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def test_importing_app_module_has_no_filesystem_or_env_side_effects(
    tmp_path: Path,
) -> None:
    parent_dir = tmp_path / "workspace"
    project_dir = parent_dir / "repo"
    project_dir.mkdir(parents=True)
    (parent_dir / ".env").write_text("ACCESS_KEY=from-parent-env\n", encoding="utf-8")
    (project_dir / ".env").write_text("ACCESS_KEY=from-local-env\n", encoding="utf-8")

    env = os.environ.copy()
    env["ACCESS_KEY"] = "from-process-env"
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            ("import os, product_studio.app; print(os.environ.get('ACCESS_KEY', ''))"),
        ],
        cwd=project_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "from-process-env"
    assert not (project_dir / "outputs").exists()


def test_create_app_loads_local_env_without_overriding_existing_vars_or_reading_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_auth_headers: Callable[[str], dict[str, str]],
) -> None:
    from product_studio.app import create_app

    parent_dir = tmp_path / "parent"
    project_dir = parent_dir / "project"
    project_dir.mkdir(parents=True)
    (parent_dir / ".env").write_text(
        "PARENT_ONLY_KEY=should-not-load\n", encoding="utf-8"
    )
    (project_dir / ".env").write_text(
        "ACCESS_KEY=from-dotenv\nAPI_KEY=from-dotenv-api\n",
        encoding="utf-8",
    )

    monkeypatch.chdir(project_dir)
    monkeypatch.setenv("ACCESS_KEY", "from-env")
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.delenv("PARENT_ONLY_KEY", raising=False)

    app = create_app(output_dir=tmp_path / "out", load_env=True)
    client = TestClient(app)

    assert os.getenv("ACCESS_KEY") == "from-env"
    assert os.getenv("API_KEY") == "from-dotenv-api"
    assert os.getenv("PARENT_ONLY_KEY") is None

    resp = client.get("/api/config", headers=make_auth_headers("from-env"))
    assert resp.status_code == 200
    assert resp.json()["api_configured"] is True


def test_create_app_defaults_outputs_to_cwd_and_serves_packaged_static_assets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    from product_studio.app import create_app

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OUTPUT_DIR", raising=False)

    app = create_app(load_env=False)
    client = TestClient(app)

    assert not (tmp_path / "outputs").exists()
    assert app.state.output_dir == tmp_path / "outputs"

    index_resp = client.get("/", headers=auth_headers)
    assert index_resp.status_code == 200

    static_resp = client.get("/static/batch_controller.js", headers=auth_headers)
    assert static_resp.status_code == 200
    assert "createBatchController" in static_resp.text


def test_routes_honor_fastapi_dependency_overrides_for_ledger_and_image_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    from product_studio.app import (
        create_app,
        get_balance_ledger,
        get_image_store,
        get_settings_store,
    )
    from product_studio.balance import BalanceConfig, BalanceLedger
    from product_studio.settings import FACTORY_DEFAULTS, SettingsStore
    from product_studio.storage import ProductImageStore

    monkeypatch.setenv("API_KEY", "sk-override-test")

    default_dir = tmp_path / "default_out"
    override_dir = tmp_path / "override_out"
    override_dir.mkdir()
    (override_dir / "sample.png").write_bytes(b"png-bytes")

    now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    custom_image_store = ProductImageStore(override_dir)
    custom_ledger = BalanceLedger(
        override_dir,
        image_store=custom_image_store,
        config_loader=lambda: BalanceConfig(monthly_budget_usd=99.0),
        now_fn=lambda: now,
    )
    custom_settings_store = SettingsStore(override_dir)
    custom_settings_store.save(
        FACTORY_DEFAULTS.model_copy(update={"quality": "high", "concurrency": 4})
    )

    app = create_app(output_dir=default_dir, load_env=False)
    app.dependency_overrides[get_image_store] = lambda: custom_image_store
    app.dependency_overrides[get_balance_ledger] = lambda: custom_ledger
    app.dependency_overrides[get_settings_store] = lambda: custom_settings_store

    client = TestClient(app)

    assert not default_dir.exists()

    bal_resp = client.get("/api/balance", headers=auth_headers)
    assert bal_resp.status_code == 200
    assert bal_resp.json()["monthly_budget_usd"] == 99.0

    cfg_resp = client.get("/api/config", headers=auth_headers)
    assert cfg_resp.status_code == 200
    assert cfg_resp.json()["global_defaults"]["quality"] == "high"
    assert cfg_resp.json()["global_defaults"]["concurrency"] == 4

    file_resp = client.get("/api/outputs/sample.png", headers=auth_headers)
    assert file_resp.status_code == 200
    assert file_resp.content == b"png-bytes"


def test_create_app_accepts_explicit_image_store(
    tmp_path: Path,
    auth_headers: dict[str, str],
) -> None:
    from product_studio.app import create_app
    from product_studio.storage import ProductImageStore

    store_dir = tmp_path / "injected_store"
    store_dir.mkdir()
    (store_dir / "a1b2c3d4e5f6_item_white.png").write_bytes(b"injected-bytes")
    custom_store = ProductImageStore(store_dir)

    app = create_app(
        output_dir=tmp_path / "unused_default",
        image_store=custom_store,
        load_env=False,
    )
    client = TestClient(app)

    resp = client.get("/api/outputs/a1b2c3d4e5f6_item_white.png", headers=auth_headers)
    assert resp.status_code == 200
    assert resp.content == b"injected-bytes"


def test_create_app_aligns_output_dir_with_injected_image_store_when_output_dir_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> None:
    from product_studio.app import create_app
    from product_studio.storage import ProductImageStore

    cwd_dir = tmp_path / "cwd"
    cwd_dir.mkdir()
    monkeypatch.chdir(cwd_dir)
    monkeypatch.delenv("OUTPUT_DIR", raising=False)
    monkeypatch.setenv("API_KEY", "sk-aligned-store")

    store_dir = tmp_path / "custom_store_dir"
    custom_store = ProductImageStore(store_dir)

    app = create_app(image_store=custom_store, load_env=False)
    client = TestClient(app)

    assert app.state.output_dir == store_dir

    save_resp = client.put(
        "/api/settings",
        headers=auth_headers,
        json={
            "model": "gpt-image-2.5-sunburst",
            "quality": "high",
            "concurrency": 3,
            "export_size": "800x800",
            "export_format": "webp",
        },
    )
    assert save_resp.status_code == 200

    bal_resp = client.get("/api/balance", headers=auth_headers)
    assert bal_resp.status_code == 200

    assert (store_dir / ".settings" / "global_defaults.json").exists()
    assert any((store_dir / ".balance").glob("*.json"))
    assert not (cwd_dir / "outputs").exists()


def test_app_lifespan_closes_upstream_transport_on_shutdown(
    tmp_path: Path,
) -> None:
    from conftest import FakeUpstreamTransport

    from product_studio.app import create_app

    class ClosableTransport(FakeUpstreamTransport):
        close_count = 0

        async def aclose(self) -> None:
            self.close_count += 1

    transport = ClosableTransport()
    app = create_app(output_dir=tmp_path, upstream_transport=transport, load_env=False)

    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert transport.close_count == 0

    assert transport.close_count == 1


def test_create_app_accepts_explicit_upstream_transport(
    tmp_path: Path,
    api_env: dict[str, str],
) -> None:
    import io

    from conftest import FakeUpstreamTransport
    from PIL import Image

    from product_studio.app import create_app

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (255, 255, 255)).save(buf, format="PNG")
    png_bytes = buf.getvalue()

    transport = FakeUpstreamTransport()
    transport.set_image_response(png_bytes)

    app = create_app(
        output_dir=tmp_path / "out",
        upstream_transport=transport,
        load_env=False,
    )
    client = TestClient(app)

    resp = client.post(
        "/api/generate",
        headers=api_env,
        files={"file": ("box.png", png_bytes, "image/png")},
        data={"prompt": "white background"},
    )
    assert resp.status_code == 200
    assert transport.call_count == 1

    from product_studio.app import get_upstream_transport

    override_transport = FakeUpstreamTransport()
    override_transport.set_image_response(png_bytes)
    app.dependency_overrides[get_upstream_transport] = lambda: override_transport

    override_resp = client.post(
        "/api/generate",
        headers=api_env,
        files={"file": ("box2.png", png_bytes, "image/png")},
        data={"prompt": "white background"},
    )
    assert override_resp.status_code == 200
    assert transport.call_count == 1
    assert override_transport.call_count == 1
