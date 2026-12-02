from __future__ import annotations

import base64
import io
import json
import struct
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pillow_heif
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageCms, ImageDraw

from product_studio import image_codec
from product_studio.balance import BalanceConfig


def _encode_image(image: Image.Image, fmt: str = "PNG", **kwargs: Any) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **kwargs)
    return buffer.getvalue()


def _encode_heif(
    image: Image.Image,
    *,
    append_images: list[Image.Image] | None = None,
    primary_index: int | None = None,
    exif: bytes | None = None,
    icc_profile: bytes | None = None,
    quality: int = 90,
) -> bytes:
    heif_file = pillow_heif.from_pillow(image)
    for extra in append_images or []:
        heif_file.add_from_pillow(extra)
    save_kwargs: dict[str, Any] = {"quality": quality}
    if primary_index is not None:
        save_kwargs["primary_index"] = primary_index
    if exif is not None:
        save_kwargs["exif"] = exif
    if icc_profile is not None:
        save_kwargs["icc_profile"] = icc_profile
    buffer = io.BytesIO()
    heif_file.save(buffer, **save_kwargs)
    return buffer.getvalue()


def _make_swapped_rb_icc_profile() -> bytes:
    srgb_bytes = bytearray(
        ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    )
    tag_count = struct.unpack(">I", srgb_bytes[128:132])[0]
    tags: dict[str, tuple[int, int]] = {}
    for idx in range(tag_count):
        base = 132 + idx * 12
        sig = srgb_bytes[base : base + 4].decode("ascii")
        off, size = struct.unpack(">II", srgb_bytes[base + 4 : base + 12])
        tags[sig] = (off, size)
    r_off, r_size = tags["rXYZ"]
    b_off, b_size = tags["bXYZ"]
    swapped = bytearray(srgb_bytes)
    swapped[r_off : r_off + r_size] = srgb_bytes[b_off : b_off + b_size]
    swapped[b_off : b_off + b_size] = srgb_bytes[r_off : r_off + r_size]
    return bytes(swapped)


def _assert_swapped_srgb_blue_pixel(
    image: Image.Image, coords: tuple[int, int]
) -> None:
    pixel = image.getpixel(coords)
    assert isinstance(pixel, tuple)
    red, green, blue = pixel
    assert blue > 180
    assert red < 60
    assert green < 70


class _FakeUpstreamResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


def test_generate_uploads_jpeg_and_ignores_removed_preprocess_toggle_params(
    api_env: dict[str, str],
    make_client: Callable[[BalanceConfig | None], TestClient],
) -> None:
    client = make_client(None)
    output_png = _encode_image(Image.new("RGB", (64, 64), (255, 255, 255)), fmt="PNG")
    fake_resp = _FakeUpstreamResponse(
        {"data": [{"b64_json": base64.b64encode(output_png).decode("ascii")}]}
    )
    tall_upload = _encode_image(Image.new("RGB", (1000, 2500), (10, 20, 30)), fmt="PNG")

    with patch(
        "product_studio.app.httpx.AsyncClient.post",
        new_callable=AsyncMock,
        return_value=fake_resp,
    ) as mock_post:
        resp = client.post(
            "/api/generate",
            headers=api_env,
            files={"file": ("phone.png", tall_upload, "image/png")},
            data={
                "prompt": "white background",
                "auto_crop_screenshot": "true",
                "max_input_edge": "512",
                "enhance_small": "true",
            },
        )

    assert resp.status_code == 200
    assert mock_post.await_args is not None
    uploaded_file = mock_post.await_args.kwargs["files"]["image"]
    filename, file_bytes, mime_type = uploaded_file
    assert filename == "input.jpg"
    assert mime_type == "image/jpeg"
    uploaded_image = Image.open(io.BytesIO(file_bytes))
    assert uploaded_image.format == "JPEG"
    assert uploaded_image.size == (819, 2048)


def test_generate_accepts_heic_source_image_and_exports_standard_format(
    api_env: dict[str, str],
    make_client: Callable[[BalanceConfig | None], TestClient],
) -> None:
    client = make_client(None)
    output_png = _encode_image(Image.new("RGB", (64, 64), (255, 255, 255)), fmt="PNG")
    fake_resp = _FakeUpstreamResponse(
        {"data": [{"b64_json": base64.b64encode(output_png).decode("ascii")}]}
    )
    heic_source_image = _encode_heif(Image.new("RGB", (2400, 1200), (40, 80, 160)))

    with patch(
        "product_studio.app.httpx.AsyncClient.post",
        new_callable=AsyncMock,
        return_value=fake_resp,
    ) as mock_post:
        resp = client.post(
            "/api/generate",
            headers=api_env,
            files={"file": ("IMG_0012.HEIC", heic_source_image, "")},
            data={"prompt": "white background", "export_format": "png"},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["export_filename"] == "IMG_0012_white.png"
    assert body["mime"] == "image/png"
    assert mock_post.await_args is not None
    filename, file_bytes, mime_type = mock_post.await_args.kwargs["files"]["image"]
    assert filename == "input.jpg"
    assert mime_type == "image/jpeg"
    uploaded_image = Image.open(io.BytesIO(file_bytes))
    assert uploaded_image.format == "JPEG"
    assert uploaded_image.size == (2048, 1024)


def test_preview_endpoint_transcodes_heic_statelessly_with_1200px_cap_and_srgb(
    api_env: dict[str, str],
    make_client: Callable[[BalanceConfig | None], TestClient],
    tmp_path: Path,
) -> None:
    client = make_client(None)
    swapped_icc = _make_swapped_rb_icc_profile()
    exif = Image.Exif()
    exif[274] = 6  # Rotate 90 CW => 1200x2400 -> capped to 600x1200
    heic_source_image = _encode_heif(
        Image.new("RGB", (2400, 1200), (220, 30, 20)),
        exif=exif.tobytes(),
        icc_profile=swapped_icc,
        quality=100,
    )

    before_files = set(tmp_path.iterdir())

    resp = client.post(
        "/api/preview",
        headers=api_env,
        files={"file": ("photo.HEIC", heic_source_image, "")},
    )

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/jpeg"
    assert resp.headers.get("cache-control") == "no-store"
    decoded = Image.open(io.BytesIO(resp.content))
    assert decoded.format == "JPEG"
    assert decoded.mode == "RGB"
    assert decoded.size == (600, 1200)
    assert not decoded.info.get("icc_profile")
    _assert_swapped_srgb_blue_pixel(decoded, (300, 600))

    after_files = set(tmp_path.iterdir())
    assert after_files == before_files


def test_preview_endpoint_rejects_empty_and_corrupt_source_images(
    api_env: dict[str, str],
    make_client: Callable[[BalanceConfig | None], TestClient],
) -> None:
    client = make_client(None)

    empty_resp = client.post(
        "/api/preview",
        headers=api_env,
        files={"file": ("empty.heic", b"", "")},
    )
    assert empty_resp.status_code == 400

    corrupt_resp = client.post(
        "/api/preview",
        headers=api_env,
        files={"file": ("broken.heic", b"not-a-valid-heic", "image/heic")},
    )
    assert corrupt_resp.status_code == 400


def test_preview_endpoint_requires_basic_auth_when_access_key_is_set(
    monkeypatch: pytest.MonkeyPatch,
    make_client: Callable[[BalanceConfig | None], TestClient],
) -> None:
    monkeypatch.setenv("ACCESS_KEY", "secret-preview-key")
    client = make_client(None)
    heic_source_image = _encode_heif(Image.new("RGB", (64, 64), (100, 120, 140)))

    unauthorized = client.post(
        "/api/preview",
        files={"file": ("sample.heic", heic_source_image, "image/heic")},
    )
    assert unauthorized.status_code == 401

    token = base64.b64encode(b"secret-preview-key:secret-preview-key").decode("ascii")
    authorized = client.post(
        "/api/preview",
        headers={"Authorization": f"Basic {token}"},
        files={"file": ("sample.heic", heic_source_image, "image/heic")},
    )
    assert authorized.status_code == 200
    assert authorized.headers["content-type"] == "image/jpeg"


def test_generate_and_preview_offload_image_codec_calls_to_worker_threads(
    api_env: dict[str, str],
    make_client: Callable[[BalanceConfig | None], TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client(None)
    output_png = _encode_image(Image.new("RGB", (64, 64), (255, 255, 255)), fmt="PNG")
    fake_resp = _FakeUpstreamResponse(
        {"data": [{"b64_json": base64.b64encode(output_png).decode("ascii")}]}
    )
    source_png = _encode_image(Image.new("RGB", (64, 64), (30, 60, 90)), fmt="PNG")

    event_loop_thread_id: int | None = None
    observed_threads: dict[str, int] = {}
    real_preprocess = image_codec.preprocess_source_image
    real_preview = image_codec.render_source_preview
    real_postprocess = image_codec.postprocess_product_image

    async def fake_post(*args: Any, **kwargs: Any) -> _FakeUpstreamResponse:
        nonlocal event_loop_thread_id
        event_loop_thread_id = threading.get_ident()
        return fake_resp

    def tracked_preprocess(raw_bytes: bytes) -> tuple[bytes, dict[str, Any]]:
        observed_threads["preprocess"] = threading.get_ident()
        return real_preprocess(raw_bytes)

    def tracked_preview(raw_bytes: bytes) -> bytes:
        observed_threads["preview"] = threading.get_ident()
        return real_preview(raw_bytes)

    def tracked_postprocess(
        raw_bytes: bytes,
        export_size: Any = "native",
        export_format: str = "png",
    ) -> tuple[bytes, str, str, str]:
        observed_threads["postprocess"] = threading.get_ident()
        return real_postprocess(
            raw_bytes, export_size=export_size, export_format=export_format
        )

    monkeypatch.setattr(
        "product_studio.app.preprocess_source_image", tracked_preprocess
    )
    monkeypatch.setattr("product_studio.app.render_source_preview", tracked_preview)
    monkeypatch.setattr(
        "product_studio.app.postprocess_product_image", tracked_postprocess
    )

    with (
        client,
        patch("product_studio.app.httpx.AsyncClient.post", side_effect=fake_post),
    ):
        generate_resp = client.post(
            "/api/generate",
            headers=api_env,
            files={"file": ("sample.png", source_png, "image/png")},
            data={"prompt": "white background", "export_size": "800x800"},
        )
        preview_resp = client.post(
            "/api/preview",
            headers=api_env,
            files={"file": ("sample.png", source_png, "image/png")},
        )

    assert generate_resp.status_code == 200
    assert preview_resp.status_code == 200
    assert event_loop_thread_id is not None
    assert observed_threads["preprocess"] != event_loop_thread_id
    assert observed_threads["postprocess"] != event_loop_thread_id
    assert observed_threads["preview"] != event_loop_thread_id


def test_generate_defaults_upstream_size_to_auto_and_aligns_cropped_square_product_image(
    api_env: dict[str, str],
    make_client: Callable[[BalanceConfig | None], TestClient],
) -> None:
    client = make_client(None)
    upstream_image = Image.new("RGB", (200, 400), (254, 254, 254))
    ImageDraw.Draw(upstream_image).rectangle((80, 60, 199, 340), fill=(45, 55, 65))
    fake_resp = _FakeUpstreamResponse(
        {
            "data": [
                {
                    "b64_json": base64.b64encode(
                        _encode_image(upstream_image, fmt="PNG")
                    ).decode("ascii")
                }
            ]
        }
    )
    source_image_bytes = _encode_image(
        Image.new("RGB", (200, 400), (180, 160, 140)), fmt="PNG"
    )

    with patch(
        "product_studio.app.httpx.AsyncClient.post",
        new_callable=AsyncMock,
        return_value=fake_resp,
    ) as mock_post:
        resp = client.post(
            "/api/generate",
            headers=api_env,
            files={"file": ("cropped_portrait.png", source_image_bytes, "image/png")},
            data={"prompt": "white background", "export_size": "1000x1000"},
        )

    assert resp.status_code == 200
    assert mock_post.await_args is not None
    assert mock_post.await_args.kwargs["data"]["size"] == "auto"

    body = resp.json()
    assert body["output_size"] == "1000x1000"
    file_resp = client.get(body["url"], headers=api_env)
    assert file_resp.status_code == 200
    saved = Image.open(io.BytesIO(file_resp.content)).convert("RGB")
    assert saved.size == (1000, 1000)
    assert saved.getpixel((100, 500)) == (255, 255, 255)
    assert saved.getpixel((999, 500)) == (45, 55, 65)
