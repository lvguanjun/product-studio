from __future__ import annotations

import io
import json
import threading
import zipfile
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from conftest import ClientFactory, FakeUpstreamTransport
from PIL import Image

from product_studio.app import create_app


def _make_png_bytes(color: tuple[int, int, int] = (255, 255, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.anyio
async def test_zip_export_compresses_product_images_off_the_event_loop(
    tmp_path: Path,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    filename = "sample.png"
    product_bytes = _make_png_bytes()
    (tmp_path / filename).write_bytes(product_bytes)
    event_loop_thread = threading.get_ident()
    compression_threads: list[int] = []
    write = zipfile.ZipFile.write

    def record_write(
        archive: zipfile.ZipFile, path: Path, arcname: str | None = None
    ) -> None:
        compression_threads.append(threading.get_ident())
        write(archive, path, arcname=arcname)

    monkeypatch.setattr(zipfile.ZipFile, "write", record_write)
    app = create_app(output_dir=tmp_path, load_env=False)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/download-zip", headers=auth_headers, json={"filenames": [filename]}
        )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.read(filename) == product_bytes
    assert compression_threads
    assert event_loop_thread not in compression_threads


def test_product_image_download_strips_random_id_prefix_in_content_disposition(
    tmp_path: Path,
    make_client: ClientFactory,
    auth_headers: dict[str, str],
) -> None:
    stored_name = "a1b2c3d4e5f6_SKU_1001_white.png"
    (tmp_path / stored_name).write_bytes(b"fake-png-bytes")

    client = make_client(None)
    response = client.get(f"/api/outputs/{stored_name}", headers=auth_headers)

    assert response.status_code == 200
    disposition = unquote(response.headers.get("content-disposition", ""))
    assert "SKU_1001_white.png" in disposition
    assert "a1b2c3d4e5f6" not in disposition


def test_product_image_download_preserves_plain_names_and_handles_cjk(
    tmp_path: Path,
    make_client: ClientFactory,
    auth_headers: dict[str, str],
) -> None:
    plain_name = "sample.png"
    cjk_stored = "0123456789ab_粘贴图片_white.png"
    (tmp_path / plain_name).write_bytes(b"plain")
    (tmp_path / cjk_stored).write_bytes(b"cjk")

    client = make_client(None)

    plain_resp = client.get(f"/api/outputs/{plain_name}", headers=auth_headers)
    assert plain_resp.status_code == 200
    assert "sample.png" in unquote(plain_resp.headers.get("content-disposition", ""))

    cjk_resp = client.get(f"/api/outputs/{cjk_stored}", headers=auth_headers)
    assert cjk_resp.status_code == 200
    cjk_disposition = unquote(cjk_resp.headers.get("content-disposition", ""))
    assert "粘贴图片_white.png" in cjk_disposition
    assert "0123456789ab" not in cjk_disposition


@pytest.mark.parametrize(("count", "status"), [(0, 400), (200, 200), (201, 422)])
def test_download_zip_enforces_filename_count(
    tmp_path: Path,
    make_client: ClientFactory,
    auth_headers: dict[str, str],
    count: int,
    status: int,
) -> None:
    (tmp_path / "sample.png").write_bytes(b"sample")

    response = make_client(None).post(
        "/api/download-zip",
        headers=auth_headers,
        json={"filenames": ["sample.png"] * count},
    )

    assert response.status_code == status


def test_download_zip_uses_clean_deduplicated_export_filenames(
    tmp_path: Path,
    make_client: ClientFactory,
    auth_headers: dict[str, str],
) -> None:
    files = {
        "aaaaaaaaaaaa_mug_white.png": b"first",
        "bbbbbbbbbbbb_MUG_white.png": b"second",
        "cccccccccccc_mug_white.png": b"third",
        "dddddddddddd_cup_white.jpg": b"fourth",
    }
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)

    client = make_client(None)
    response = client.post(
        "/api/download-zip",
        json={"filenames": list(files.keys())},
        headers=auth_headers,
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content), "r") as archive:
        names = archive.namelist()
        assert names == [
            "mug_white.png",
            "MUG_white_2.png",
            "mug_white_3.png",
            "cup_white.jpg",
        ]
        assert archive.read("mug_white.png") == b"first"
        assert archive.read("MUG_white_2.png") == b"second"
        assert archive.read("mug_white_3.png") == b"third"
        assert archive.read("cup_white.jpg") == b"fourth"


def test_history_backfills_export_filename_for_legacy_records(
    tmp_path: Path,
    make_client: ClientFactory,
    auth_headers: dict[str, str],
) -> None:
    stored_name = "abcdef012345_lamp_white.png"
    (tmp_path / stored_name).write_bytes(b"lamp")
    legacy_meta = {
        "id": "abcdef012345",
        "filename": stored_name,
        "orig_name": "lamp.jpg",
        "url": f"/api/outputs/{stored_name}",
        "mime": "image/png",
        "size_kb": 1.0,
        "output_size": "1000x1000",
        "model": "gpt-image-2.5-sunburst",
        "quality": "medium",
        "elapsed": 1.2,
        "created_at": 1700000000,
    }
    (tmp_path / "abcdef012345.json").write_text(
        json.dumps(legacy_meta), encoding="utf-8"
    )

    client = make_client(None)
    response = client.get("/api/history", headers=auth_headers)

    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["export_filename"] == "lamp_white.png"
    assert "source_url" not in items[0]
    assert "prompt" not in items[0]


def test_download_zip_skips_occupied_numeric_suffix_without_overwriting(
    tmp_path: Path,
    make_client: ClientFactory,
    auth_headers: dict[str, str],
) -> None:
    files = [
        "111111111111_item_white_2.png",
        "222222222222_item_white.png",
        "333333333333_item_white.png",
    ]
    for idx, name in enumerate(files):
        (tmp_path / name).write_bytes(f"file-{idx}".encode())

    client = make_client(None)
    response = client.post(
        "/api/download-zip",
        json={"filenames": files},
        headers=auth_headers,
    )

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content), "r") as archive:
        assert archive.namelist() == [
            "item_white_2.png",
            "item_white.png",
            "item_white_3.png",
        ]


def test_generate_persists_and_returns_clean_export_filename(
    tmp_path: Path,
    api_env: dict[str, str],
    make_client: ClientFactory,
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    client = make_client(None)
    png_bytes = _make_png_bytes()
    fake_upstream_transport.set_image_response(png_bytes, usage={"total_tokens": 100})

    response = client.post(
        "/api/generate",
        headers=api_env,
        data={"prompt": "pure white", "export_format": "png"},
        files={"file": ("SKU-42.jpg", png_bytes, "image/jpeg")},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["filename"].endswith("_SKU-42_white.png")
    assert body["export_filename"] == "SKU-42_white.png"
    persisted = json.loads(
        (tmp_path / f"{body['id']}.json").read_text(encoding="utf-8")
    )
    assert persisted["export_filename"] == "SKU-42_white.png"


def test_output_download_and_zip_reject_hidden_and_traversal_paths(
    tmp_path: Path,
    make_client: ClientFactory,
    auth_headers: dict[str, str],
) -> None:
    (tmp_path / ".secret.png").write_bytes(b"hidden")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / "sub.png").write_bytes(b"sub")

    client = make_client(None)

    hidden_resp = client.get("/api/outputs/.secret.png", headers=auth_headers)
    assert hidden_resp.status_code == 404

    zip_resp = client.post(
        "/api/download-zip",
        json={"filenames": ["../secret.png", ".secret.png", "nested/sub.png"]},
        headers=auth_headers,
    )
    assert zip_resp.status_code == 404


def test_source_images_require_auth_and_stay_out_of_history_and_exports(
    tmp_path: Path,
    make_client: ClientFactory,
    auth_headers: dict[str, str],
) -> None:
    sources_dir = tmp_path / ".sources"
    sources_dir.mkdir()
    source_filename = f"{'a' * 64}.jpg"
    source_path = sources_dir / source_filename
    source_bytes = b"\xff\xd8\xffsource-jpeg"
    source_path.write_bytes(source_bytes)
    product_filename = "abcdef012345_lamp_white.png"
    product_path = tmp_path / product_filename
    product_path.write_bytes(b"product")
    (sources_dir / "hidden.json").write_text(
        json.dumps({"filename": product_filename}), encoding="utf-8"
    )
    (sources_dir / f"{'b' * 64}.jpg").symlink_to(source_path)
    (sources_dir / f"{'c' * 64}.jpg").symlink_to(product_path)
    (sources_dir / "unhashed.jpg").write_bytes(source_bytes)
    client = make_client(None)

    url = f"/api/sources/{source_filename}"
    assert client.get(url).status_code == 401
    response = client.get(url, headers=auth_headers)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.content == source_bytes

    for invalid in (
        f"{'b' * 64}.jpg",
        f"{'c' * 64}.jpg",
        f"{'d' * 64}.jpg",
        f"{'a' * 64}%00.jpg",
        f"{'a' * 64}.png",
        f"%2e%2e%2f{source_filename}",
        f"%2e%2e%5c{source_filename}",
        "unhashed.jpg",
    ):
        assert (
            client.get(f"/api/sources/{invalid}", headers=auth_headers).status_code
            == 404
        )

    assert client.get("/api/history", headers=auth_headers).json() == {"items": []}
    source_names = [source_filename, f".sources/{source_filename}"]
    for name in source_names:
        assert (
            client.get(f"/api/outputs/{name}", headers=auth_headers).status_code == 404
        )
    zipped = client.post(
        "/api/download-zip",
        json={"filenames": [*source_names, product_filename]},
        headers=auth_headers,
    )
    assert zipped.status_code == 200
    with zipfile.ZipFile(io.BytesIO(zipped.content)) as archive:
        assert archive.namelist() == ["lamp_white.png"]

    moved_dir = sources_dir.rename(tmp_path / "moved_sources")
    sources_dir.symlink_to(moved_dir, target_is_directory=True)
    assert client.get(url, headers=auth_headers).status_code == 404
