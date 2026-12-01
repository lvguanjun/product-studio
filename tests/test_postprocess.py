from __future__ import annotations

import base64
import io
import json
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from product_studio.balance import BalanceConfig
from product_studio.postprocess import postprocess_product_image


class _FakeUpstreamResponse:
    def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> dict[str, Any]:
        return self._payload


def _encode_png(image: Image.Image, **kwargs: Any) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", **kwargs)
    return buffer.getvalue()


def _decode_image(raw_bytes: bytes) -> Image.Image:
    return Image.open(io.BytesIO(raw_bytes)).convert("RGB")


def test_postprocess_native_preserves_non_square_aspect_and_normalizes_outer_near_white() -> (
    None
):
    generated_image = Image.new("RGB", (200, 300), (253, 253, 254))
    draw = ImageDraw.Draw(generated_image)
    # Dark product body with an enclosed near-white highlight inside
    draw.rectangle((40, 60, 160, 240), fill=(35, 40, 48))
    draw.rectangle((80, 110, 120, 150), fill=(253, 253, 253))

    product_image_bytes, ext, mime, dims = postprocess_product_image(
        _encode_png(generated_image), export_size="native", export_format="png"
    )

    assert (ext, mime, dims) == ("png", "image/png", "200x300")
    decoded = _decode_image(product_image_bytes)
    assert decoded.size == (200, 300)
    assert decoded.getpixel((5, 5)) == (255, 255, 255)
    assert decoded.getpixel((195, 295)) == (255, 255, 255)
    # Interior enclosed highlight must stay untouched
    assert decoded.getpixel((100, 130)) == (253, 253, 253)
    assert decoded.getpixel((50, 70)) == (35, 40, 48)


def test_postprocess_flattens_rgb_trns_transparency_key_to_white() -> None:
    generated_image = Image.new("RGB", (60, 60), (0, 0, 0))
    ImageDraw.Draw(generated_image).rectangle((15, 15, 45, 45), fill=(40, 80, 120))

    product_image_bytes, _, _, dims = postprocess_product_image(
        _encode_png(generated_image, transparency=(0, 0, 0)),
        export_size="native",
        export_format="png",
    )

    assert dims == "60x60"
    decoded = _decode_image(product_image_bytes)
    assert decoded.getpixel((5, 5)) == (255, 255, 255)
    assert decoded.getpixel((30, 30)) == (40, 80, 120)


def test_postprocess_square_right_cropped_portrait_aligns_flush_right_without_seam() -> (
    None
):
    generated_image = Image.new("RGB", (200, 400), (253, 254, 254))
    draw = ImageDraw.Draw(generated_image)
    # Subject touches only the right edge (x = 80..199, y = 60..340)
    draw.rectangle((80, 60, 199, 340), fill=(40, 50, 60))

    product_image_bytes, ext, mime, dims = postprocess_product_image(
        _encode_png(generated_image), export_size="1000x1000", export_format="png"
    )

    assert (ext, mime, dims) == ("png", "image/png", "1000x1000")
    decoded = _decode_image(product_image_bytes)
    assert decoded.size == (1000, 1000)
    # Portrait 200x400 scaled to 500x1000 and pasted flush-right at x=500..999
    assert decoded.getpixel((0, 500)) == (255, 255, 255)
    assert decoded.getpixel((499, 500)) == (255, 255, 255)
    # Seam at x=500 must be pure white (no off-white 253/254 stripe)
    assert decoded.getpixel((505, 50)) == (255, 255, 255)
    assert decoded.getpixel((505, 500)) == (255, 255, 255)
    # Subject sits flush against right edge (x=700..999, y=150..850)
    assert decoded.getpixel((999, 500)) == (40, 50, 60)
    assert decoded.getpixel((710, 500)) == (40, 50, 60)
    assert decoded.getpixel((690, 500)) == (255, 255, 255)
    # Top and bottom margins preserved (no vertical center-crop)
    assert decoded.getpixel((900, 50)) == (255, 255, 255)
    assert decoded.getpixel((900, 950)) == (255, 255, 255)


def test_postprocess_square_left_cropped_portrait_aligns_flush_left() -> None:
    generated_image = Image.new("RGB", (200, 400), (255, 255, 255))
    draw = ImageDraw.Draw(generated_image)
    draw.rectangle((0, 80, 120, 320), fill=(180, 60, 40))

    product_image_bytes, _, _, dims = postprocess_product_image(
        _encode_png(generated_image), export_size="800x800", export_format="png"
    )

    assert dims == "800x800"
    decoded = _decode_image(product_image_bytes)
    # Portrait 200x400 -> 400x800 pasted flush-left at x=0..399
    assert decoded.getpixel((0, 400)) == (180, 60, 40)
    assert decoded.getpixel((230, 400)) == (180, 60, 40)
    assert decoded.getpixel((799, 400)) == (255, 255, 255)


def test_postprocess_square_narrow_one_pixel_edge_contact_still_aligns_flush() -> None:
    generated_image = Image.new("RGB", (200, 400), (255, 255, 255))
    draw = ImageDraw.Draw(generated_image)
    draw.rectangle((100, 160, 198, 240), fill=(50, 60, 70))
    # Single-pixel cropped button tip touching the right frame boundary
    generated_image.putpixel((199, 200), (50, 60, 70))

    product_image_bytes, _, _, dims = postprocess_product_image(
        _encode_png(generated_image), export_size="800x800", export_format="png"
    )

    assert dims == "800x800"
    decoded = _decode_image(product_image_bytes)
    # Portrait 200x400 scaled to 400x800 and pasted flush-right at x=400..799
    assert decoded.getpixel((100, 400)) == (255, 255, 255)
    assert decoded.getpixel((798, 400)) != (255, 255, 255)


def test_postprocess_square_top_and_bottom_cropped_landscapes_align_to_cropped_edge() -> (
    None
):
    bottom_cropped = Image.new("RGB", (400, 200), (255, 255, 255))
    ImageDraw.Draw(bottom_cropped).rectangle((80, 60, 320, 199), fill=(30, 120, 80))

    bottom_product_image_bytes, _, _, _ = postprocess_product_image(
        _encode_png(bottom_cropped), export_size="800x800", export_format="png"
    )
    decoded_bottom = _decode_image(bottom_product_image_bytes)
    assert decoded_bottom.getpixel((400, 799)) == (30, 120, 80)
    assert decoded_bottom.getpixel((400, 10)) == (255, 255, 255)

    top_cropped = Image.new("RGB", (400, 200), (255, 255, 255))
    ImageDraw.Draw(top_cropped).rectangle((80, 0, 320, 140), fill=(30, 120, 80))

    top_product_image_bytes, _, _, _ = postprocess_product_image(
        _encode_png(top_cropped), export_size="800x800", export_format="png"
    )
    decoded_top = _decode_image(top_product_image_bytes)
    assert decoded_top.getpixel((400, 0)) == (30, 120, 80)
    assert decoded_top.getpixel((400, 790)) == (255, 255, 255)


def test_postprocess_square_both_opposite_edges_cropped_centers_without_recropping() -> (
    None
):
    generated_image = Image.new("RGB", (200, 400), (255, 255, 255))
    draw = ImageDraw.Draw(generated_image)
    # Touches both left and right edges, with distinctive top/bottom markers inside
    draw.rectangle((0, 40, 199, 360), fill=(60, 70, 90))
    draw.rectangle((60, 40, 140, 70), fill=(220, 40, 40))
    draw.rectangle((60, 330, 140, 360), fill=(40, 180, 60))

    product_image_bytes, _, _, dims = postprocess_product_image(
        _encode_png(generated_image), export_size="800x800", export_format="png"
    )

    assert dims == "800x800"
    decoded = _decode_image(product_image_bytes)
    # Scaled to 400x800 centered at x=200..599; white padding on both left and right
    assert decoded.getpixel((100, 400)) == (255, 255, 255)
    assert decoded.getpixel((700, 400)) == (255, 255, 255)
    assert decoded.getpixel((205, 400)) == (60, 70, 90)
    assert decoded.getpixel((595, 400)) == (60, 70, 90)
    # Top and bottom markers remain visible (no secondary center-crop)
    assert decoded.getpixel((400, 100)) == (220, 40, 40)
    assert decoded.getpixel((400, 700)) == (40, 180, 60)


def test_postprocess_square_complete_product_auto_fits_subject_to_80_percent_centered() -> (
    None
):
    generated_image = Image.new("RGB", (300, 450), (254, 254, 254))
    draw = ImageDraw.Draw(generated_image)
    # Small off-center complete product (100x200) well inside all 4 margins
    draw.rectangle((40, 60, 139, 259), fill=(50, 90, 160))
    # Subtle contact shadow directly beneath the product
    draw.rectangle((45, 260, 134, 269), fill=(235, 235, 235))

    product_image_bytes, _, _, dims = postprocess_product_image(
        _encode_png(generated_image), export_size="1000x1000", export_format="png"
    )

    assert dims == "1000x1000"
    decoded = _decode_image(product_image_bytes)
    # Non-white bounding box should be centered and span ~80% of 1000px (800px max edge)
    gray = decoded.convert("L")
    non_white_lut = [255 if value < 250 else 0 for value in range(256)]
    bbox = gray.point(non_white_lut).getbbox()
    assert bbox is not None
    left, top, right, bottom = bbox
    width = right - left
    height = bottom - top
    assert 780 <= max(width, height) <= 810
    # Centered horizontally and vertically within a few pixels
    center_x = (left + right) / 2
    center_y = (top + bottom) / 2
    assert abs(center_x - 500) <= 5
    assert abs(center_y - 500) <= 5
    # Subtle contact shadow preserved at bottom of bbox
    shadow_pixel = decoded.getpixel((500, bottom - 4))
    assert shadow_pixel != (255, 255, 255)


def test_postprocess_square_preserves_pale_white_product_and_subtle_shadow() -> None:
    generated_image = Image.new("RGB", (300, 450), (255, 255, 255))
    draw = ImageDraw.Draw(generated_image)
    # Very pale white-shelled product (RGB 249) with a faint RGB 249 shadow band
    draw.rectangle((80, 100, 219, 299), fill=(249, 249, 249))
    draw.rectangle((90, 300, 209, 319), fill=(249, 249, 249))

    product_image_bytes, _, _, dims = postprocess_product_image(
        _encode_png(generated_image), export_size="1000x1000", export_format="png"
    )

    assert dims == "1000x1000"
    decoded = _decode_image(product_image_bytes)
    non_white_lut = [255 if value < 255 else 0 for value in range(256)]
    bbox = decoded.convert("L").point(non_white_lut).getbbox()
    assert bbox is not None
    left, top, right, bottom = bbox
    assert 780 <= max(right - left, bottom - top) <= 810
    assert decoded.getpixel((500, 500)) != (255, 255, 255)


def test_postprocess_square_pure_white_image_returns_valid_white_square() -> None:
    generated_image = Image.new("RGB", (200, 300), (255, 255, 255))

    product_image_bytes, _, _, dims = postprocess_product_image(
        _encode_png(generated_image), export_size="800x800", export_format="png"
    )

    assert dims == "800x800"
    decoded = _decode_image(product_image_bytes)
    assert decoded.size == (800, 800)
    assert decoded.getpixel((400, 400)) == (255, 255, 255)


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
                    "b64_json": base64.b64encode(_encode_png(upstream_image)).decode(
                        "ascii"
                    )
                }
            ]
        }
    )
    source_image_bytes = _encode_png(Image.new("RGB", (200, 400), (180, 160, 140)))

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
    saved = _decode_image(file_resp.content)
    assert saved.size == (1000, 1000)
    assert saved.getpixel((100, 500)) == (255, 255, 255)
    assert saved.getpixel((999, 500)) == (45, 55, 65)
