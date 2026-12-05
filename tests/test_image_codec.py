from __future__ import annotations

import io
import struct
from typing import Any

import pillow_heif
import pytest
from PIL import Image, ImageCms, ImageDraw, UnidentifiedImageError

from product_studio.image_codec import (
    EncodedProductImage,
    postprocess_product_image,
    preprocess_source_image,
    render_source_preview,
)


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


def test_preprocess_normalizes_exif_orientation_and_flattens_transparency_to_white_jpeg() -> (
    None
):
    rgba = Image.new("RGBA", (120, 60), (0, 0, 0, 0))
    for x_pos in range(120):
        for y_pos in range(20):
            rgba.putpixel((x_pos, y_pos), (220, 40, 40, 255))
    exif = Image.Exif()
    exif[274] = 6
    raw_bytes = _encode_image(rgba, fmt="PNG", exif=exif)

    processed_bytes, report = preprocess_source_image(raw_bytes)

    decoded = Image.open(io.BytesIO(processed_bytes))
    assert decoded.format == "JPEG"
    assert decoded.mode == "RGB"
    assert decoded.size == (60, 120)
    assert report.get("orig_size") == "60x120"
    assert report.get("processed_size") == "60x120"
    assert "透明底转白底" in report.get("actions", [])
    assert decoded.getpixel((5, 60)) == (255, 255, 255)


def test_preprocess_flattens_rgb_and_grayscale_png_transparency_keys_to_white() -> None:
    rgb_with_trns = Image.new("RGB", (32, 32), (0, 0, 0))
    raw_rgb = _encode_image(rgb_with_trns, fmt="PNG", transparency=(0, 0, 0))
    processed_rgb, _ = preprocess_source_image(raw_rgb)
    decoded_rgb = Image.open(io.BytesIO(processed_rgb))
    assert decoded_rgb.format == "JPEG"
    assert decoded_rgb.getpixel((16, 16)) == (255, 255, 255)

    gray_with_trns = Image.new("L", (32, 32), 0)
    raw_gray = _encode_image(gray_with_trns, fmt="PNG", transparency=0)
    processed_gray, _ = preprocess_source_image(raw_gray)
    decoded_gray = Image.open(io.BytesIO(processed_gray))
    assert decoded_gray.format == "JPEG"
    assert decoded_gray.getpixel((16, 16)) == (255, 255, 255)


def test_preprocess_keeps_tall_screenshots_and_small_images_uncropped_and_unscaled() -> (
    None
):
    tall = Image.new("RGB", (600, 1800), (120, 150, 200))
    processed_tall, report_tall = preprocess_source_image(
        _encode_image(tall, fmt="PNG")
    )
    decoded_tall = Image.open(io.BytesIO(processed_tall))
    assert decoded_tall.format == "JPEG"
    assert decoded_tall.size == (600, 1800)
    assert report_tall.get("processed_size") == "600x1800"
    assert report_tall.get("actions") == ["标准 RGB 直传"]

    small = Image.new("RGB", (300, 300), (80, 90, 100))
    processed_small, report_small = preprocess_source_image(
        _encode_image(small, fmt="PNG")
    )
    decoded_small = Image.open(io.BytesIO(processed_small))
    assert decoded_small.format == "JPEG"
    assert decoded_small.size == (300, 300)
    assert report_small.get("processed_size") == "300x300"


def test_preprocess_caps_high_resolution_images_at_2048px_max_edge() -> None:
    large = Image.new("RGB", (4000, 3000), (20, 140, 210))
    processed_bytes, report = preprocess_source_image(_encode_image(large, fmt="PNG"))
    decoded = Image.open(io.BytesIO(processed_bytes))
    assert decoded.format == "JPEG"
    assert decoded.size == (2048, 1536)
    assert report.get("orig_size") == "4000x3000"
    assert report.get("processed_size") == "2048x1536"


def test_preprocess_decodes_heic_primary_frame_orientation_and_converts_icc_to_srgb() -> (
    None
):
    swapped_icc = _make_swapped_rb_icc_profile()
    secondary = Image.new("RGB", (80, 40), (10, 200, 20))
    primary = Image.new("RGB", (120, 60), (220, 30, 20))
    exif = Image.Exif()
    exif[274] = 6

    heic_bytes = _encode_heif(
        secondary,
        append_images=[primary],
        primary_index=1,
        exif=exif.tobytes(),
        icc_profile=swapped_icc,
        quality=100,
    )

    processed_bytes, report = preprocess_source_image(heic_bytes)

    decoded = Image.open(io.BytesIO(processed_bytes))
    assert decoded.format == "JPEG"
    assert decoded.mode == "RGB"
    assert decoded.size == (60, 120)
    assert report.get("orig_size") == "60x120"
    assert report.get("processed_size") == "60x120"
    assert not decoded.info.get("icc_profile")
    _assert_swapped_srgb_blue_pixel(decoded, (30, 60))


def test_preprocess_falls_back_cleanly_on_corrupt_icc_profile(
    caplog: pytest.LogCaptureFixture,
) -> None:
    raw_bytes = _encode_image(
        Image.new("RGB", (64, 64), (210, 50, 30)),
        fmt="PNG",
        icc_profile=b"not-a-valid-icc-profile",
    )

    processed_bytes, report = preprocess_source_image(raw_bytes)

    decoded = Image.open(io.BytesIO(processed_bytes))
    assert decoded.format == "JPEG"
    assert decoded.size == (64, 64)
    assert report.get("processed_size") == "64x64"
    assert "ICC-to-sRGB conversion failed" in caplog.text
    assert "not-a-valid-icc-profile" not in caplog.text


def test_render_source_preview_transcodes_heic_with_1200px_cap_exif_and_srgb() -> None:
    swapped_icc = _make_swapped_rb_icc_profile()
    exif = Image.Exif()
    exif[274] = 6
    heic_bytes = _encode_heif(
        Image.new("RGB", (2400, 1200), (220, 30, 20)),
        exif=exif.tobytes(),
        icc_profile=swapped_icc,
        quality=100,
    )

    preview_bytes = render_source_preview(heic_bytes)

    decoded = Image.open(io.BytesIO(preview_bytes))
    assert decoded.format == "JPEG"
    assert decoded.mode == "RGB"
    assert decoded.size == (600, 1200)
    assert not decoded.info.get("icc_profile")
    _assert_swapped_srgb_blue_pixel(decoded, (300, 600))


def test_render_source_preview_flattens_transparency_and_rejects_corrupt_bytes() -> (
    None
):
    rgba = Image.new("RGBA", (80, 80), (0, 0, 0, 0))
    preview_bytes = render_source_preview(_encode_image(rgba, fmt="PNG"))

    decoded = Image.open(io.BytesIO(preview_bytes))
    assert decoded.format == "JPEG"
    assert decoded.mode == "RGB"
    assert decoded.size == (80, 80)
    assert decoded.getpixel((40, 40)) == (255, 255, 255)

    with pytest.raises(UnidentifiedImageError):
        render_source_preview(b"not-a-valid-image")


def _decode_rgb(raw_bytes: bytes) -> Image.Image:
    return Image.open(io.BytesIO(raw_bytes)).convert("RGB")


def test_postprocess_native_preserves_non_square_aspect_and_normalizes_outer_near_white() -> (
    None
):
    generated_image = Image.new("RGB", (200, 300), (253, 253, 254))
    draw = ImageDraw.Draw(generated_image)
    draw.rectangle((40, 60, 160, 240), fill=(35, 40, 48))
    draw.rectangle((80, 110, 120, 150), fill=(253, 253, 253))

    encoded = postprocess_product_image(
        _encode_image(generated_image, fmt="PNG"),
        export_size="native",
        export_format="png",
    )

    assert isinstance(encoded, EncodedProductImage)
    assert (encoded.ext, encoded.mime_type, encoded.output_size) == (
        "png",
        "image/png",
        "200x300",
    )
    decoded = _decode_rgb(encoded.image_bytes)
    assert decoded.size == (200, 300)
    assert decoded.getpixel((5, 5)) == (255, 255, 255)
    assert decoded.getpixel((195, 295)) == (255, 255, 255)
    assert decoded.getpixel((100, 130)) == (253, 253, 253)
    assert decoded.getpixel((50, 70)) == (35, 40, 48)


def test_postprocess_flattens_rgb_trns_transparency_key_to_white() -> None:
    generated_image = Image.new("RGB", (60, 60), (0, 0, 0))
    ImageDraw.Draw(generated_image).rectangle((15, 15, 45, 45), fill=(40, 80, 120))

    encoded = postprocess_product_image(
        _encode_image(generated_image, fmt="PNG", transparency=(0, 0, 0)),
        export_size="native",
        export_format="png",
    )

    assert encoded.output_size == "60x60"
    decoded = _decode_rgb(encoded.image_bytes)
    assert decoded.getpixel((5, 5)) == (255, 255, 255)
    assert decoded.getpixel((30, 30)) == (40, 80, 120)


def test_postprocess_square_right_cropped_portrait_aligns_flush_right_without_seam() -> (
    None
):
    generated_image = Image.new("RGB", (200, 400), (253, 254, 254))
    draw = ImageDraw.Draw(generated_image)
    draw.rectangle((80, 60, 199, 340), fill=(40, 50, 60))

    encoded = postprocess_product_image(
        _encode_image(generated_image, fmt="PNG"),
        export_size="1000x1000",
        export_format="png",
    )

    assert (encoded.ext, encoded.mime_type, encoded.output_size) == (
        "png",
        "image/png",
        "1000x1000",
    )
    decoded = _decode_rgb(encoded.image_bytes)
    assert decoded.size == (1000, 1000)
    assert decoded.getpixel((0, 500)) == (255, 255, 255)
    assert decoded.getpixel((499, 500)) == (255, 255, 255)
    assert decoded.getpixel((505, 50)) == (255, 255, 255)
    assert decoded.getpixel((505, 500)) == (255, 255, 255)
    assert decoded.getpixel((999, 500)) == (40, 50, 60)
    assert decoded.getpixel((710, 500)) == (40, 50, 60)
    assert decoded.getpixel((690, 500)) == (255, 255, 255)
    assert decoded.getpixel((900, 50)) == (255, 255, 255)
    assert decoded.getpixel((900, 950)) == (255, 255, 255)


def test_postprocess_square_left_cropped_portrait_aligns_flush_left() -> None:
    generated_image = Image.new("RGB", (200, 400), (255, 255, 255))
    draw = ImageDraw.Draw(generated_image)
    draw.rectangle((0, 80, 120, 320), fill=(180, 60, 40))

    encoded = postprocess_product_image(
        _encode_image(generated_image, fmt="PNG"),
        export_size="800x800",
        export_format="png",
    )

    assert encoded.output_size == "800x800"
    decoded = _decode_rgb(encoded.image_bytes)
    assert decoded.getpixel((0, 400)) == (180, 60, 40)
    assert decoded.getpixel((230, 400)) == (180, 60, 40)
    assert decoded.getpixel((799, 400)) == (255, 255, 255)


def test_postprocess_square_narrow_one_pixel_edge_contact_still_aligns_flush() -> None:
    generated_image = Image.new("RGB", (200, 400), (255, 255, 255))
    draw = ImageDraw.Draw(generated_image)
    draw.rectangle((100, 160, 198, 240), fill=(50, 60, 70))
    generated_image.putpixel((199, 200), (50, 60, 70))

    encoded = postprocess_product_image(
        _encode_image(generated_image, fmt="PNG"),
        export_size="800x800",
        export_format="png",
    )

    assert encoded.output_size == "800x800"
    decoded = _decode_rgb(encoded.image_bytes)
    assert decoded.getpixel((100, 400)) == (255, 255, 255)
    assert decoded.getpixel((798, 400)) != (255, 255, 255)


def test_postprocess_square_top_and_bottom_cropped_landscapes_align_to_cropped_edge() -> (
    None
):
    bottom_cropped = Image.new("RGB", (400, 200), (255, 255, 255))
    ImageDraw.Draw(bottom_cropped).rectangle((80, 60, 320, 199), fill=(30, 120, 80))

    bottom_encoded = postprocess_product_image(
        _encode_image(bottom_cropped, fmt="PNG"),
        export_size="800x800",
        export_format="png",
    )
    decoded_bottom = _decode_rgb(bottom_encoded.image_bytes)
    assert decoded_bottom.getpixel((400, 799)) == (30, 120, 80)
    assert decoded_bottom.getpixel((400, 10)) == (255, 255, 255)

    top_cropped = Image.new("RGB", (400, 200), (255, 255, 255))
    ImageDraw.Draw(top_cropped).rectangle((80, 0, 320, 140), fill=(30, 120, 80))

    top_encoded = postprocess_product_image(
        _encode_image(top_cropped, fmt="PNG"),
        export_size="800x800",
        export_format="png",
    )
    decoded_top = _decode_rgb(top_encoded.image_bytes)
    assert decoded_top.getpixel((400, 0)) == (30, 120, 80)
    assert decoded_top.getpixel((400, 790)) == (255, 255, 255)


def test_postprocess_square_both_opposite_edges_cropped_centers_without_recropping() -> (
    None
):
    generated_image = Image.new("RGB", (200, 400), (255, 255, 255))
    draw = ImageDraw.Draw(generated_image)
    draw.rectangle((0, 40, 199, 360), fill=(60, 70, 90))
    draw.rectangle((60, 40, 140, 70), fill=(220, 40, 40))
    draw.rectangle((60, 330, 140, 360), fill=(40, 180, 60))

    encoded = postprocess_product_image(
        _encode_image(generated_image, fmt="PNG"),
        export_size="800x800",
        export_format="png",
    )

    assert encoded.output_size == "800x800"
    decoded = _decode_rgb(encoded.image_bytes)
    assert decoded.getpixel((100, 400)) == (255, 255, 255)
    assert decoded.getpixel((700, 400)) == (255, 255, 255)
    assert decoded.getpixel((205, 400)) == (60, 70, 90)
    assert decoded.getpixel((595, 400)) == (60, 70, 90)
    assert decoded.getpixel((400, 100)) == (220, 40, 40)
    assert decoded.getpixel((400, 700)) == (40, 180, 60)


def test_postprocess_square_complete_product_auto_fits_subject_to_80_percent_centered() -> (
    None
):
    generated_image = Image.new("RGB", (300, 450), (254, 254, 254))
    draw = ImageDraw.Draw(generated_image)
    draw.rectangle((40, 60, 139, 259), fill=(50, 90, 160))
    draw.rectangle((45, 260, 134, 269), fill=(235, 235, 235))

    encoded = postprocess_product_image(
        _encode_image(generated_image, fmt="PNG"),
        export_size="1000x1000",
        export_format="png",
    )

    assert encoded.output_size == "1000x1000"
    decoded = _decode_rgb(encoded.image_bytes)
    gray = decoded.convert("L")
    non_white_lut = [255 if value < 250 else 0 for value in range(256)]
    bbox = gray.point(non_white_lut).getbbox()
    assert bbox is not None
    left, top, right, bottom = bbox
    width = right - left
    height = bottom - top
    assert 780 <= max(width, height) <= 810
    center_x = (left + right) / 2
    center_y = (top + bottom) / 2
    assert abs(center_x - 500) <= 5
    assert abs(center_y - 500) <= 5
    shadow_pixel = decoded.getpixel((500, bottom - 4))
    assert shadow_pixel != (255, 255, 255)


def test_postprocess_square_preserves_pale_white_product_and_subtle_shadow() -> None:
    generated_image = Image.new("RGB", (300, 450), (255, 255, 255))
    draw = ImageDraw.Draw(generated_image)
    draw.rectangle((80, 100, 219, 299), fill=(249, 249, 249))
    draw.rectangle((90, 300, 209, 319), fill=(249, 249, 249))

    encoded = postprocess_product_image(
        _encode_image(generated_image, fmt="PNG"),
        export_size="1000x1000",
        export_format="png",
    )

    assert encoded.output_size == "1000x1000"
    decoded = _decode_rgb(encoded.image_bytes)
    non_white_lut = [255 if value < 255 else 0 for value in range(256)]
    bbox = decoded.convert("L").point(non_white_lut).getbbox()
    assert bbox is not None
    left, top, right, bottom = bbox
    assert 780 <= max(right - left, bottom - top) <= 810
    assert decoded.getpixel((500, 500)) != (255, 255, 255)


def test_postprocess_square_pure_white_image_returns_valid_white_square() -> None:
    generated_image = Image.new("RGB", (200, 300), (255, 255, 255))

    encoded = postprocess_product_image(
        _encode_image(generated_image, fmt="PNG"),
        export_size="800x800",
        export_format="png",
    )

    assert encoded.output_size == "800x800"
    decoded = _decode_rgb(encoded.image_bytes)
    assert decoded.size == (800, 800)
    assert decoded.getpixel((400, 400)) == (255, 255, 255)


def test_postprocess_encodes_jpeg_and_webp_export_formats() -> None:
    generated_image = Image.new("RGB", (120, 120), (255, 255, 255))
    ImageDraw.Draw(generated_image).rectangle((30, 30, 90, 90), fill=(25, 110, 180))
    raw_png = _encode_image(generated_image, fmt="PNG")

    jpg_encoded = postprocess_product_image(
        raw_png, export_size="native", export_format="jpg"
    )
    assert (jpg_encoded.ext, jpg_encoded.mime_type, jpg_encoded.output_size) == (
        "jpg",
        "image/jpeg",
        "120x120",
    )
    assert Image.open(io.BytesIO(jpg_encoded.image_bytes)).format == "JPEG"

    webp_encoded = postprocess_product_image(
        raw_png, export_size="native", export_format="webp"
    )
    assert (webp_encoded.ext, webp_encoded.mime_type, webp_encoded.output_size) == (
        "webp",
        "image/webp",
        "120x120",
    )
    assert Image.open(io.BytesIO(webp_encoded.image_bytes)).format == "WEBP"
