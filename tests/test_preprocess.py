from __future__ import annotations

import base64
import io
import json
import struct
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pillow_heif
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageCms

from product_studio.app import preprocess_image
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


def test_preprocess_normalizes_exif_orientation_and_flattens_transparency_to_white_jpeg() -> (
    None
):
    rgba = Image.new("RGBA", (120, 60), (0, 0, 0, 0))
    for x in range(120):
        for y in range(20):
            rgba.putpixel((x, y), (220, 40, 40, 255))
    exif = Image.Exif()
    exif[274] = 6  # Rotate 270 CW / 90 CW on display => 60x120
    raw_bytes = _encode_image(rgba, fmt="PNG", exif=exif)

    processed_bytes, report = preprocess_image(raw_bytes)

    decoded = Image.open(io.BytesIO(processed_bytes))
    assert decoded.format == "JPEG"
    assert decoded.mode == "RGB"
    assert decoded.size == (60, 120)
    assert report["orig_size"] == "60x120"
    assert report["processed_size"] == "60x120"
    # Transparent region (now on the left after 90 CW rotation) becomes white
    assert decoded.getpixel((5, 60)) == (255, 255, 255)


def test_preprocess_flattens_rgb_and_grayscale_png_transparency_keys_to_white() -> None:
    rgb_with_trns = Image.new("RGB", (32, 32), (0, 0, 0))
    raw_rgb = _encode_image(rgb_with_trns, fmt="PNG", transparency=(0, 0, 0))
    processed_rgb, _ = preprocess_image(raw_rgb)
    decoded_rgb = Image.open(io.BytesIO(processed_rgb))
    assert decoded_rgb.format == "JPEG"
    assert decoded_rgb.getpixel((16, 16)) == (255, 255, 255)

    gray_with_trns = Image.new("L", (32, 32), 0)
    raw_gray = _encode_image(gray_with_trns, fmt="PNG", transparency=0)
    processed_gray, _ = preprocess_image(raw_gray)
    decoded_gray = Image.open(io.BytesIO(processed_gray))
    assert decoded_gray.format == "JPEG"
    assert decoded_gray.getpixel((16, 16)) == (255, 255, 255)


def test_preprocess_keeps_tall_screenshots_and_small_images_uncropped_and_unscaled() -> (
    None
):
    tall = Image.new("RGB", (600, 1800), (120, 150, 200))
    processed_tall, report_tall = preprocess_image(_encode_image(tall, fmt="PNG"))
    decoded_tall = Image.open(io.BytesIO(processed_tall))
    assert decoded_tall.format == "JPEG"
    assert decoded_tall.size == (600, 1800)
    assert report_tall["processed_size"] == "600x1800"

    small = Image.new("RGB", (300, 300), (80, 90, 100))
    processed_small, report_small = preprocess_image(_encode_image(small, fmt="PNG"))
    decoded_small = Image.open(io.BytesIO(processed_small))
    assert decoded_small.format == "JPEG"
    assert decoded_small.size == (300, 300)
    assert report_small["processed_size"] == "300x300"


def test_preprocess_caps_high_resolution_images_at_2048px_max_edge() -> None:
    large = Image.new("RGB", (4000, 3000), (20, 140, 210))
    processed_bytes, report = preprocess_image(_encode_image(large, fmt="PNG"))
    decoded = Image.open(io.BytesIO(processed_bytes))
    assert decoded.format == "JPEG"
    assert decoded.size == (2048, 1536)
    assert report["orig_size"] == "4000x3000"
    assert report["processed_size"] == "2048x1536"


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


def test_preprocess_decodes_heic_primary_frame_orientation_and_converts_icc_to_srgb() -> (
    None
):
    swapped_icc = _make_swapped_rb_icc_profile()
    secondary = Image.new("RGB", (80, 40), (10, 200, 20))
    primary = Image.new("RGB", (120, 60), (220, 30, 20))
    exif = Image.Exif()
    exif[274] = 6  # Rotate 90 CW => 60x120

    heic_bytes = _encode_heif(
        secondary,
        append_images=[primary],
        primary_index=1,
        exif=exif.tobytes(),
        icc_profile=swapped_icc,
        quality=100,
    )

    processed_bytes, report = preprocess_image(heic_bytes)

    decoded = Image.open(io.BytesIO(processed_bytes))
    assert decoded.format == "JPEG"
    assert decoded.mode == "RGB"
    assert decoded.size == (60, 120)
    assert report["orig_size"] == "60x120"
    assert report["processed_size"] == "60x120"
    assert not decoded.info.get("icc_profile")
    _assert_swapped_srgb_blue_pixel(decoded, (30, 60))


def test_preprocess_falls_back_cleanly_on_corrupt_icc_profile() -> None:
    raw_bytes = _encode_image(
        Image.new("RGB", (64, 64), (210, 50, 30)),
        fmt="PNG",
        icc_profile=b"not-a-valid-icc-profile",
    )

    processed_bytes, report = preprocess_image(raw_bytes)

    decoded = Image.open(io.BytesIO(processed_bytes))
    assert decoded.format == "JPEG"
    assert decoded.size == (64, 64)
    assert report["processed_size"] == "64x64"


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
