from __future__ import annotations

import io
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict

import pillow_heif
from PIL import Image, ImageChops, ImageCms, ImageOps

from product_studio.settings import ExportFormat, ExportSize

PURE_WHITE = (255, 255, 255)
MAX_INPUT_EDGE_PX = 2048
INPUT_JPEG_QUALITY = 95
PREVIEW_MAX_EDGE_PX = 1200
PREVIEW_JPEG_QUALITY = 85
NEAR_WHITE_MIN_CHANNEL = 250
NEAR_WHITE_MAX_CHROMA = 6
COMPLETE_SUBJECT_TARGET_RATIO = 0.80
SQUARE_EXPORT_EDGES: dict[str, int] = {
    "1000x1000": 1000,
    "800x800": 800,
}

logger = logging.getLogger(__name__)

_NEAR_WHITE_BRIGHT_LUT = [
    255 if value >= NEAR_WHITE_MIN_CHANNEL else 0 for value in range(256)
]
_NEAR_WHITE_NEUTRAL_LUT = [
    255 if value <= NEAR_WHITE_MAX_CHROMA else 0 for value in range(256)
]
_NON_PURE_WHITE_LUT = [255 if value < 255 else 0 for value in range(256)]

pillow_heif.register_heif_opener()
_SRGB_PROFILE = ImageCms.createProfile("sRGB")


@dataclass(frozen=True)
class EncodedProductImage:
    image_bytes: bytes
    ext: str
    mime_type: str
    output_size: str


@dataclass(frozen=True)
class _EdgeContacts:
    left: bool
    right: bool
    top: bool
    bottom: bool

    @property
    def any_touched(self) -> bool:
        return self.left or self.right or self.top or self.bottom


def _convert_icc_to_srgb(
    image: Image.Image,
    icc_profile: bytes | None,
    *,
    output_mode: str,
) -> Image.Image:
    if not icc_profile:
        return image
    source = image.convert(output_mode) if image.mode == "P" else image
    try:
        converted = ImageCms.profileToProfile(
            source,
            io.BytesIO(icc_profile),
            _SRGB_PROFILE,
            renderingIntent=ImageCms.Intent.PERCEPTUAL,
            outputMode=output_mode,
        )
    except (ImageCms.PyCMSError, OSError, ValueError):
        converted = None
    if converted is None:
        logger.warning("ICC-to-sRGB conversion failed, using the unconverted image")
        return image
    return converted


def _flatten_to_white_rgb(
    image: Image.Image,
    *,
    icc_profile: bytes | None = None,
) -> tuple[Image.Image, bool]:
    if image.has_transparency_data:
        rgba_image = _convert_icc_to_srgb(
            image.convert("RGBA"), icc_profile, output_mode="RGBA"
        )
        white_canvas = Image.new("RGB", rgba_image.size, PURE_WHITE)
        white_canvas.paste(rgba_image, mask=rgba_image.split()[3])
        return white_canvas, True
    converted = _convert_icc_to_srgb(image, icc_profile, output_mode="RGB")
    if converted.mode != "RGB":
        converted = converted.convert("RGB")
    return converted, False


def _normalize_source_image(
    raw_bytes: bytes,
) -> tuple[Image.Image, tuple[int, int], list[str]]:
    opened_image: Image.Image = Image.open(io.BytesIO(raw_bytes))
    transposed = ImageOps.exif_transpose(opened_image)
    image: Image.Image = transposed if transposed is not None else opened_image
    orig_size = image.size
    raw_icc = image.info.get("icc_profile") or opened_image.info.get("icc_profile")
    icc_profile = raw_icc if isinstance(raw_icc, bytes) else None
    actions: list[str] = []

    flattened, had_transparency = _flatten_to_white_rgb(image, icc_profile=icc_profile)
    if had_transparency:
        actions.append("透明底转白底")

    return flattened, orig_size, actions


def _resize_and_encode_jpeg(
    image: Image.Image,
    *,
    max_edge_px: int,
    quality: int,
) -> tuple[bytes, bool]:
    resized = False
    if max(image.size) > max_edge_px:
        image.thumbnail((max_edge_px, max_edge_px), Image.Resampling.LANCZOS)
        resized = True
    output_buffer = io.BytesIO()
    image.save(
        output_buffer,
        format="JPEG",
        quality=quality,
        optimize=True,
    )
    return output_buffer.getvalue(), resized


class PreprocessReport(TypedDict, total=False):
    """Preprocessing details, which can be incomplete on legacy revisions."""

    orig_size: str
    processed_size: str
    actions: list[str]
    input_kb: float


def preprocess_source_image(raw_bytes: bytes) -> tuple[bytes, PreprocessReport]:
    image, (orig_width, orig_height), actions = _normalize_source_image(raw_bytes)
    processed_bytes, resized = _resize_and_encode_jpeg(
        image, max_edge_px=MAX_INPUT_EDGE_PX, quality=INPUT_JPEG_QUALITY
    )
    if resized:
        actions.append(f"高像素等比压缩至 {image.width}x{image.height}")
    if not actions:
        actions.append("标准 RGB 直传")

    report: PreprocessReport = {
        "orig_size": f"{orig_width}x{orig_height}",
        "processed_size": f"{image.width}x{image.height}",
        "actions": actions,
        "input_kb": round(len(processed_bytes) / 1024, 1),
    }
    return processed_bytes, report


def render_source_preview(raw_bytes: bytes) -> bytes:
    image, _, _ = _normalize_source_image(raw_bytes)
    preview_bytes, _ = _resize_and_encode_jpeg(
        image, max_edge_px=PREVIEW_MAX_EDGE_PX, quality=PREVIEW_JPEG_QUALITY
    )
    return preview_bytes


def _min_channel(image: Image.Image) -> Image.Image:
    red, green, blue = image.split()
    return ImageChops.darker(ImageChops.darker(red, green), blue)


def _build_outer_near_white_mask(image: Image.Image) -> Image.Image:
    width, height = image.size
    red, green, blue = image.split()
    min_channel = ImageChops.darker(ImageChops.darker(red, green), blue)
    max_channel = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    chroma = ImageChops.subtract(max_channel, min_channel)

    bright_mask = min_channel.point(_NEAR_WHITE_BRIGHT_LUT)
    neutral_mask = chroma.point(_NEAR_WHITE_NEUTRAL_LUT)
    candidate_bytes = ImageChops.darker(bright_mask, neutral_mask).tobytes()

    row_runs: list[list[tuple[int, int]]] = []
    for row_index in range(height):
        row_slice = candidate_bytes[row_index * width : (row_index + 1) * width]
        runs: list[tuple[int, int]] = []
        cursor = 0
        while True:
            run_start = row_slice.find(255, cursor)
            if run_start == -1:
                break
            run_end = row_slice.find(0, run_start)
            if run_end == -1:
                run_end = width
            runs.append((run_start, run_end))
            cursor = run_end
        row_runs.append(runs)

    visited_runs: list[set[int]] = [set() for _ in range(height)]
    stack: list[tuple[int, int]] = []

    def _mark_run(row_index: int, run_index: int) -> None:
        if run_index not in visited_runs[row_index]:
            visited_runs[row_index].add(run_index)
            stack.append((row_index, run_index))

    for run_index in range(len(row_runs[0])):
        _mark_run(0, run_index)
    if height > 1:
        for run_index in range(len(row_runs[height - 1])):
            _mark_run(height - 1, run_index)
    for row_index in range(1, height - 1):
        runs = row_runs[row_index]
        if not runs:
            continue
        if runs[0][0] == 0:
            _mark_run(row_index, 0)
        last_index = len(runs) - 1
        if runs[last_index][1] == width:
            _mark_run(row_index, last_index)

    while stack:
        row_index, run_index = stack.pop()
        start_x, end_x = row_runs[row_index][run_index]
        for neighbor_row in (row_index - 1, row_index + 1):
            if not (0 <= neighbor_row < height):
                continue
            for neighbor_index, (neighbor_start, neighbor_end) in enumerate(
                row_runs[neighbor_row]
            ):
                if neighbor_end <= start_x:
                    continue
                if neighbor_start >= end_x:
                    break
                _mark_run(neighbor_row, neighbor_index)

    mask_buffer = bytearray(width * height)
    fill_row = b"\xff" * width
    for row_index, run_indices in enumerate(visited_runs):
        row_offset = row_index * width
        for run_index in run_indices:
            start_x, end_x = row_runs[row_index][run_index]
            mask_buffer[row_offset + start_x : row_offset + end_x] = fill_row[
                : end_x - start_x
            ]
    return Image.frombytes("L", (width, height), bytes(mask_buffer))


def _normalize_outer_near_white(image: Image.Image) -> Image.Image:
    outer_mask = _build_outer_near_white_mask(image)
    pure_white_layer = Image.new("RGB", image.size, PURE_WHITE)
    return Image.composite(pure_white_layer, image, outer_mask)


def _build_subject_mask(image: Image.Image) -> Image.Image:
    return _min_channel(image).point(_NON_PURE_WHITE_LUT)


def _detect_edge_contacts(subject_mask: Image.Image) -> _EdgeContacts:
    width, height = subject_mask.size
    mask_bytes = subject_mask.tobytes()

    return _EdgeContacts(
        left=255 in mask_bytes[0::width],
        right=255 in mask_bytes[width - 1 :: width],
        top=255 in mask_bytes[:width],
        bottom=255 in mask_bytes[(height - 1) * width :],
    )


def _resolve_axis_offset(
    extra_space: int,
    *,
    touches_start: bool,
    touches_end: bool,
) -> int:
    if extra_space <= 0:
        return 0
    if touches_start and not touches_end:
        return 0
    if touches_end and not touches_start:
        return extra_space
    return extra_space // 2


def _resize_and_place_on_square_canvas(
    image: Image.Image,
    *,
    target_edge: int,
    scale: float,
    resolve_position: Callable[[int, int], tuple[int, int]],
) -> Image.Image:
    resized_width = max(1, min(target_edge, round(image.width * scale)))
    resized_height = max(1, min(target_edge, round(image.height * scale)))
    resized = image.resize((resized_width, resized_height), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (target_edge, target_edge), PURE_WHITE)
    canvas.paste(resized, resolve_position(resized_width, resized_height))
    return canvas


def _contain_with_edge_alignment(
    image: Image.Image,
    target_edge: int,
    contacts: _EdgeContacts,
) -> Image.Image:
    scale = target_edge / max(image.width, image.height)
    return _resize_and_place_on_square_canvas(
        image,
        target_edge=target_edge,
        scale=scale,
        resolve_position=lambda resized_width, resized_height: (
            _resolve_axis_offset(
                target_edge - resized_width,
                touches_start=contacts.left,
                touches_end=contacts.right,
            ),
            _resolve_axis_offset(
                target_edge - resized_height,
                touches_start=contacts.top,
                touches_end=contacts.bottom,
            ),
        ),
    )


def _fit_complete_subject_to_square(
    image: Image.Image,
    subject_mask: Image.Image,
    target_edge: int,
) -> Image.Image:
    bbox = subject_mask.getbbox()
    if bbox is None:
        return Image.new("RGB", (target_edge, target_edge), PURE_WHITE)

    cropped = image.crop(bbox)
    subject_max_edge = max(cropped.width, cropped.height)
    target_subject_edge = round(target_edge * COMPLETE_SUBJECT_TARGET_RATIO)
    scale = target_subject_edge / max(1, subject_max_edge)
    return _resize_and_place_on_square_canvas(
        cropped,
        target_edge=target_edge,
        scale=scale,
        resolve_position=lambda resized_width, resized_height: (
            (target_edge - resized_width) // 2,
            (target_edge - resized_height) // 2,
        ),
    )


def _frame_square_product_image(image: Image.Image, target_edge: int) -> Image.Image:
    subject_mask = _build_subject_mask(image)
    contacts = _detect_edge_contacts(subject_mask)
    if contacts.any_touched:
        return _contain_with_edge_alignment(image, target_edge, contacts)
    return _fit_complete_subject_to_square(image, subject_mask, target_edge)


def postprocess_product_image(
    raw_bytes: bytes,
    export_size: ExportSize = "native",
    export_format: ExportFormat = "png",
) -> EncodedProductImage:
    opened = Image.open(io.BytesIO(raw_bytes))
    flattened, _ = _flatten_to_white_rgb(opened)
    image = _normalize_outer_near_white(flattened)

    target_edge = SQUARE_EXPORT_EDGES.get(export_size)
    if target_edge is not None:
        image = _frame_square_product_image(image, target_edge)

    final_dims = f"{image.width}x{image.height}"
    fmt = export_format.lower()
    buffer = io.BytesIO()
    if fmt in ("jpg", "jpeg"):
        image.save(buffer, format="JPEG", quality=94, optimize=True)
        return EncodedProductImage(
            image_bytes=buffer.getvalue(),
            ext="jpg",
            mime_type="image/jpeg",
            output_size=final_dims,
        )
    if fmt == "webp":
        image.save(buffer, format="WEBP", quality=92, method=6)
        return EncodedProductImage(
            image_bytes=buffer.getvalue(),
            ext="webp",
            mime_type="image/webp",
            output_size=final_dims,
        )
    image.save(buffer, format="PNG", optimize=True)
    return EncodedProductImage(
        image_bytes=buffer.getvalue(),
        ext="png",
        mime_type="image/png",
        output_size=final_dims,
    )
