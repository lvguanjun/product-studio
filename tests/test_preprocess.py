from __future__ import annotations

import base64
import io
import json
import struct
import threading
from pathlib import Path
from typing import Any

import pillow_heif
import pytest
from conftest import ClientFactory, FakeUpstreamTransport
from PIL import Image, ImageCms, ImageDraw
from starlette.types import Message, Scope

from product_studio import image_codec
from product_studio.app import create_app
from product_studio.generation import (
    UpstreamImageEditRequest,
    UpstreamImageEditResponse,
)
from product_studio.image_codec import EncodedProductImage, PreprocessReport
from product_studio.settings import ExportFormat, ExportSize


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


def test_generate_uploads_jpeg_and_ignores_removed_preprocess_toggle_params(
    api_env: dict[str, str],
    make_client: ClientFactory,
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    client = make_client(None)
    output_png = _encode_image(Image.new("RGB", (64, 64), (255, 255, 255)), fmt="PNG")
    fake_upstream_transport.set_image_response(output_png)
    tall_upload = _encode_image(Image.new("RGB", (1000, 2500), (10, 20, 30)), fmt="PNG")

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
    assert fake_upstream_transport.call_count == 1
    (source,) = fake_upstream_transport.requests[0].images
    assert source.filename == "input.jpg"
    assert source.mime_type == "image/jpeg"
    uploaded_image = Image.open(io.BytesIO(source.image_bytes))
    assert uploaded_image.format == "JPEG"
    assert uploaded_image.size == (819, 2048)


def test_generate_accepts_heic_source_image_and_exports_standard_format(
    api_env: dict[str, str],
    make_client: ClientFactory,
    fake_upstream_transport: FakeUpstreamTransport,
    tmp_path: Path,
) -> None:
    client = make_client(None)
    output_png = _encode_image(Image.new("RGB", (64, 64), (255, 255, 255)), fmt="PNG")
    fake_upstream_transport.set_image_response(output_png)
    heic_source_image = _encode_heif(Image.new("RGB", (2400, 1200), (40, 80, 160)))

    resp = client.post(
        "/api/generate",
        headers=api_env,
        files={"file": ("IMG_0012.HEIC", heic_source_image, "")},
        data={"prompt": "  白底\n保留  包装  ", "export_format": "png"},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["export_filename"] == "IMG_0012_white.png"
    assert body["mime"] == "image/png"
    assert fake_upstream_transport.call_count == 1
    sent = fake_upstream_transport.requests[0]
    (source,) = sent.images
    assert source.filename == "input.jpg"
    assert source.mime_type == "image/jpeg"
    uploaded_image = Image.open(io.BytesIO(source.image_bytes))
    assert uploaded_image.format == "JPEG"
    assert uploaded_image.size == (2048, 1024)

    source_path = tmp_path / ".sources" / f"{body['source_id']}.jpg"
    first_stat = source_path.stat()
    assert source_path.read_bytes() == source.image_bytes
    assert source.image_bytes != heic_source_image
    audit_fields = ("source_id", "source_url", "prompt")
    audit = {field: body[field] for field in audit_fields}
    assert audit["prompt"] == sent.prompt == "白底\n保留  包装"
    sidecar = json.loads((tmp_path / f"{body['id']}.json").read_text(encoding="utf-8"))
    assert {field: sidecar[field] for field in audit_fields} == audit
    source_response = client.get(audit["source_url"], headers=api_env)
    assert source_response.status_code == 200
    assert source_response.content == source.image_bytes

    repeated = client.post(
        "/api/generate",
        headers=api_env,
        files={"file": ("renamed.heic", heic_source_image, "")},
        data={"prompt": "第二次生成", "export_size": "native"},
    )
    assert repeated.status_code == 200
    assert repeated.json()["source_id"] == audit["source_id"]
    assert repeated.json()["prompt"] == "第二次生成"
    assert list(source_path.parent.iterdir()) == [source_path]
    assert source_path.stat().st_ino == first_stat.st_ino
    assert source_path.stat().st_mtime_ns == first_stat.st_mtime_ns

    history = client.get("/api/history", headers=api_env).json()["items"]
    first_record = next(item for item in history if item["id"] == body["id"])
    assert {field: first_record[field] for field in audit_fields} == audit
    source_path.unlink()
    history = client.get("/api/history", headers=api_env).json()["items"]
    assert len(history) == 2
    assert all(not item.get("source_url") for item in history)
    assert all(item["source_id"] == audit["source_id"] for item in history)
    assert {item["prompt"] for item in history} == {"白底\n保留  包装", "第二次生成"}


def test_preview_endpoint_transcodes_heic_statelessly_with_1200px_cap_and_srgb(
    api_env: dict[str, str],
    make_client: ClientFactory,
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
    make_client: ClientFactory,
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


@pytest.mark.parametrize("endpoint", ["/api/preview", "/api/generate"])
def test_source_image_upload_accepts_50_mb_and_rejects_one_more_byte(
    tmp_path: Path,
    api_env: dict[str, str],
    make_client: ClientFactory,
    fake_upstream_transport: FakeUpstreamTransport,
    endpoint: str,
) -> None:
    client = make_client(None)
    png = _encode_image(Image.new("RGB", (16, 16), "white"))
    fake_upstream_transport.set_image_response(png)
    source_path = tmp_path / "padded.png"
    cap = 50 * 1024 * 1024
    with source_path.open("w+b") as source:
        source.write(png)
        for length, expected_status in [(cap, 200), (cap + 1, 413)]:
            source.truncate(length)
            source.seek(0)
            response = client.post(
                endpoint,
                headers=api_env,
                files={"file": ("padded.png", source, "image/png")},
                data={"prompt": "white background"},
            )
            assert response.status_code == expected_status
            if expected_status == 413:
                assert "50 MB" in response.json()["detail"]

    assert fake_upstream_transport.call_count == int(endpoint == "/api/generate")


@pytest.mark.anyio
@pytest.mark.parametrize("endpoint", ["/api/preview", "/api/generate"])
@pytest.mark.parametrize(
    ("content_length", "root_path", "expected_reads"),
    [
        pytest.param(None, "", 51, id="streaming"),
        pytest.param("83886080", "", 0, id="declared-oversize"),
        pytest.param("1024", "", 51, id="underreported"),
        pytest.param(None, "/studio", 51, id="mounted"),
    ],
)
async def test_oversized_source_image_request_stops_reading_body(
    tmp_path: Path,
    api_env: dict[str, str],
    endpoint: str,
    content_length: str | None,
    root_path: str,
    expected_reads: int,
) -> None:
    headers = [
        (name.lower().encode(), value.encode()) for name, value in api_env.items()
    ]
    headers.append((b"content-type", b"multipart/form-data; boundary=source"))
    if content_length is not None:
        headers.append((b"content-length", content_length.encode()))
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": root_path + endpoint,
        "root_path": root_path,
        "headers": headers,
        "query_string": b"",
    }
    app = create_app(output_dir=tmp_path, load_env=False)
    reads = 0
    chunk = b"x" * (1024 * 1024)
    part_header = (
        b'--source\r\nContent-Disposition: form-data; name="file"; filename="source.png"'
        b"\r\nContent-Type: image/png\r\n\r\n"
    )
    first_chunk = part_header + chunk[len(part_header) :]
    messages: list[Message] = []

    async def receive() -> Message:
        nonlocal reads
        if reads == 80:
            return {"type": "http.disconnect"}
        reads += 1
        return {
            "type": "http.request",
            "body": first_chunk if reads == 1 else chunk,
            "more_body": reads < 80,
        }

    async def send(message: Message) -> None:
        messages.append(message)

    await app(scope, receive, send)

    assert messages[0]["status"] == 413
    assert json.loads(messages[1]["body"]) == {"detail": "上传的图片不能超过 50 MB"}
    assert reads == expected_reads


def test_preview_endpoint_requires_basic_auth_when_access_key_is_set(
    monkeypatch: pytest.MonkeyPatch,
    make_client: ClientFactory,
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
    make_client: ClientFactory,
    fake_upstream_transport: FakeUpstreamTransport,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = make_client(None)
    output_png = _encode_image(Image.new("RGB", (64, 64), (255, 255, 255)), fmt="PNG")
    fake_resp = UpstreamImageEditResponse(
        status_code=200,
        payload={"data": [{"b64_json": base64.b64encode(output_png).decode("ascii")}]},
    )
    source_png = _encode_image(Image.new("RGB", (64, 64), (30, 60, 90)), fmt="PNG")

    event_loop_thread_id: int | None = None
    observed_threads: dict[str, int] = {}
    real_preprocess = image_codec.preprocess_source_image
    real_preview = image_codec.render_source_preview
    real_postprocess = image_codec.postprocess_product_image

    async def fake_dispatch(
        _request: UpstreamImageEditRequest,
    ) -> UpstreamImageEditResponse:
        nonlocal event_loop_thread_id
        event_loop_thread_id = threading.get_ident()
        return fake_resp

    def tracked_preprocess(raw_bytes: bytes) -> tuple[bytes, PreprocessReport]:
        observed_threads["preprocess"] = threading.get_ident()
        return real_preprocess(raw_bytes)

    def tracked_preview(raw_bytes: bytes) -> bytes:
        observed_threads["preview"] = threading.get_ident()
        return real_preview(raw_bytes)

    def tracked_postprocess(
        raw_bytes: bytes,
        export_size: ExportSize = "native",
        export_format: ExportFormat = "png",
    ) -> EncodedProductImage:
        observed_threads["postprocess"] = threading.get_ident()
        return real_postprocess(
            raw_bytes, export_size=export_size, export_format=export_format
        )

    monkeypatch.setattr(
        "product_studio.generation.preprocess_source_image", tracked_preprocess
    )
    monkeypatch.setattr("product_studio.app.render_source_preview", tracked_preview)
    monkeypatch.setattr(
        "product_studio.generation.postprocess_product_image", tracked_postprocess
    )
    fake_upstream_transport.set_handler(fake_dispatch)

    with client:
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
    make_client: ClientFactory,
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    client = make_client(None)
    upstream_image = Image.new("RGB", (200, 400), (254, 254, 254))
    ImageDraw.Draw(upstream_image).rectangle((80, 60, 199, 340), fill=(45, 55, 65))
    fake_upstream_transport.set_image_response(_encode_image(upstream_image, fmt="PNG"))
    source_image_bytes = _encode_image(
        Image.new("RGB", (200, 400), (180, 160, 140)), fmt="PNG"
    )

    resp = client.post(
        "/api/generate",
        headers=api_env,
        files={"file": ("cropped_portrait.png", source_image_bytes, "image/png")},
        data={"prompt": "white background", "export_size": "1000x1000"},
    )

    assert resp.status_code == 200
    assert fake_upstream_transport.call_count == 1
    assert fake_upstream_transport.requests[0].size == "auto"

    body = resp.json()
    assert body["output_size"] == "1000x1000"
    file_resp = client.get(body["url"], headers=api_env)
    assert file_resp.status_code == 200
    saved = Image.open(io.BytesIO(file_resp.content)).convert("RGB")
    assert saved.size == (1000, 1000)
    assert saved.getpixel((100, 500)) == (255, 255, 255)
    assert saved.getpixel((999, 500)) == (45, 55, 65)
