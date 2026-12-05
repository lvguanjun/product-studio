from __future__ import annotations

import io
import json
import logging
import os
import re
import threading
import uuid
import zipfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict, cast

from product_studio.catalog import CostSource, resolve_record_cost

if TYPE_CHECKING:
    from product_studio.image_codec import PreprocessReport
    from product_studio.settings import ExportFormat, ExportSize

INTERNAL_ID_PREFIX_RE = re.compile(r"^[0-9a-f]{12}_(.+)$", re.IGNORECASE)
SOURCE_FILENAME_RE = re.compile(r"[0-9a-f]{64}\.jpg")
REVISION_ID_RE = re.compile(r"[a-zA-Z0-9_-]+")

logger = logging.getLogger(__name__)


def atomic_write_bytes(path: Path, data: bytes, *, replace: bool = True) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target.with_name(
        f".{target.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    try:
        temp_path.write_bytes(data)
        if replace:
            os.replace(temp_path, target)
        else:
            os.link(temp_path, target)
    finally:
        temp_path.unlink(missing_ok=True)


def atomic_write_json(path: Path, payload: Any, *, replace: bool = True) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    atomic_write_bytes(path, encoded, replace=replace)


def derive_export_filename(stored_filename: str) -> str:
    safe_name = Path(stored_filename).name
    if not safe_name or safe_name in {".", ".."}:
        return "product_white.png"
    matched = INTERNAL_ID_PREFIX_RE.match(safe_name)
    if matched:
        return matched.group(1)
    return safe_name


def infer_export_format(filename: str, mime_type: str | None) -> ExportFormat:
    extension = Path(filename).suffix.lower()
    if extension == ".png":
        return "png"
    if extension in {".jpg", ".jpeg"}:
        return "jpg"
    if extension == ".webp":
        return "webp"
    if mime_type == "image/jpeg":
        return "jpg"
    if mime_type == "image/webp":
        return "webp"
    return "png"


def infer_export_size(output_size: str | None) -> ExportSize:
    return output_size if output_size in ("1000x1000", "800x800") else "native"


def allocate_unique_export_filename(
    desired_name: str,
    used_lower_names: set[str],
) -> str:
    safe_name = Path(desired_name).name
    if not safe_name or safe_name in {".", ".."}:
        safe_name = "product_white.png"
    if safe_name.lower() not in used_lower_names:
        used_lower_names.add(safe_name.lower())
        return safe_name

    parsed = Path(safe_name)
    stem = parsed.stem
    suffix = parsed.suffix
    counter = 2
    while True:
        candidate = f"{stem}_{counter}{suffix}"
        if candidate.lower() not in used_lower_names:
            used_lower_names.add(candidate.lower())
            return candidate
        counter += 1


@dataclass(frozen=True)
class ResolvedProductImage:
    path: Path
    stored_filename: str
    export_filename: str


class ProductImageMetadata(TypedDict):
    """Revision metadata shared by new writes and sparse legacy sidecars."""

    id: str
    root_id: str
    parent_id: str | None
    filename: NotRequired[str]
    export_filename: NotRequired[str]
    orig_name: NotRequired[str]
    url: NotRequired[str]
    mime: NotRequired[str]
    size_kb: NotRequired[float]
    output_size: NotRequired[str]
    export_size: NotRequired[ExportSize]
    export_format: NotRequired[ExportFormat]
    model: NotRequired[str]
    quality: NotRequired[str]
    elapsed: NotRequired[float]
    usage: NotRequired[dict[str, Any]]
    cost_usd: NotRequired[float]
    cost_source: NotRequired[CostSource]
    key_fingerprint: NotRequired[str]
    preprocess: NotRequired[PreprocessReport]
    created_at: NotRequired[float]
    prompt: NotRequired[str]
    source_id: NotRequired[str | None]
    source_url: NotRequired[str]
    edit_instruction: NotRequired[str]
    version: NotRequired[int]


class HistoryLineageItem(ProductImageMetadata):
    revision_count: int
    revisions: list[ProductImageMetadata]


class PeriodRecord(TypedDict):
    """A billing-period sidecar with a validated ID and timestamp and raw pricing data."""

    id: str
    created_at: float
    model: NotRequired[object]
    usage: NotRequired[object]
    cost_usd: NotRequired[object]
    cost_source: NotRequired[object]


@dataclass(frozen=True)
class ProductImageWrite:
    item_id: str
    image_bytes: bytes
    raw_png: bytes
    ext: str
    mime_type: str
    output_size: str
    export_size: ExportSize
    export_format: ExportFormat
    source_filename: str | None
    source_image_bytes: bytes | None
    prompt: str
    model: str
    quality: str
    elapsed: float
    usage: dict[str, Any]
    cost_usd: float
    cost_source: CostSource
    key_fingerprint: str
    preprocess: PreprocessReport
    created_at: float
    source_id: str | None = None
    root_id: str | None = None
    parent_id: str | None = None
    edit_instruction: str | None = None


def _sanitize_source_stem(orig_name: str | None) -> str:
    orig_stem = Path(orig_name or "product").stem[:40]
    safe_stem = (
        "".join(
            ch if (ch.isalnum() or ch in ("-", "_", ".")) else "_" for ch in orig_stem
        ).strip("_")
        or "product"
    )
    return safe_stem


def _resolve_contained_file(
    directory: Path, filename: str, *, reject_symlink_directory: bool = False
) -> Path | None:
    candidate = directory / filename
    try:
        if reject_symlink_directory and directory.is_symlink():
            return None
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=True)
        if resolved.parent == directory.resolve() and resolved.is_file():
            return resolved
    except FileNotFoundError:
        return None
    except (OSError, RuntimeError) as exc:
        logger.warning(
            "Unable to resolve contained file %s (%s)", candidate, type(exc).__name__
        )
    return None


def _source_image_reference(source_id: str) -> tuple[str, str]:
    filename = f"{source_id}.jpg"
    return filename, f"/api/sources/{filename}"


def _normalize_revision_record(
    path: Path, record: Mapping[str, object]
) -> ProductImageMetadata:
    item_id = record.get("id")
    revision_id = item_id if isinstance(item_id, str) and item_id else path.stem
    root_id = record.get("root_id")
    return cast(
        ProductImageMetadata,
        {
            **record,
            "id": revision_id,
            "root_id": root_id if isinstance(root_id, str) and root_id else revision_id,
            "parent_id": record.get("parent_id"),
        },
    )


class ProductImageStore:
    def __init__(self, output_dir: Path) -> None:
        self._output_dir = Path(output_dir)

    @property
    def output_dir(self) -> Path:
        return self._output_dir

    def save_product_image(self, write: ProductImageWrite) -> ProductImageMetadata:
        safe_stem = _sanitize_source_stem(write.source_filename)
        saved_name = f"{write.item_id}_{safe_stem}_white.{write.ext}"
        export_name = f"{safe_stem}_white.{write.ext}"
        meta: ProductImageMetadata = {
            "id": write.item_id,
            "root_id": write.root_id or write.item_id,
            "parent_id": write.parent_id,
            "filename": saved_name,
            "export_filename": export_name,
            "orig_name": write.source_filename or "image.png",
            "url": f"/api/outputs/{saved_name}",
            "mime": write.mime_type,
            "size_kb": round(len(write.image_bytes) / 1024, 1),
            "output_size": write.output_size,
            "export_size": write.export_size,
            "export_format": write.export_format,
            "model": write.model,
            "quality": write.quality,
            "elapsed": write.elapsed,
            "usage": write.usage,
            "cost_usd": write.cost_usd,
            "cost_source": write.cost_source,
            "key_fingerprint": write.key_fingerprint,
            "preprocess": write.preprocess,
            "created_at": write.created_at,
            "prompt": write.prompt,
        }
        if write.edit_instruction is not None:
            meta["edit_instruction"] = write.edit_instruction

        image_path = self._output_dir / saved_name
        sidecar_path = self._output_dir / f"{write.item_id}.json"
        raw_dir = self._output_dir / ".raw"
        if raw_dir.is_symlink():
            raise OSError("Invalid raw Product Image directory")
        raw_path = raw_dir / f"{write.item_id}.png"
        atomic_write_bytes(image_path, write.image_bytes, replace=False)
        raw_written = False
        try:
            atomic_write_bytes(raw_path, write.raw_png, replace=False)
            raw_written = True
            source_id = write.source_id
            if write.source_image_bytes is not None:
                source_id = sha256(write.source_image_bytes).hexdigest()
                source_filename, _ = _source_image_reference(source_id)
                self._retain_source_image(source_filename, write.source_image_bytes)
            meta["source_id"] = source_id
            if source_id is not None:
                source_filename, source_url = _source_image_reference(source_id)
                if self.resolve_source_image(source_filename) is not None:
                    meta["source_url"] = source_url
            atomic_write_json(sidecar_path, meta, replace=False)
        except OSError:
            image_path.unlink(missing_ok=True)
            if raw_written:
                raw_path.unlink(missing_ok=True)
            raise
        return meta

    def get_revision_record(self, item_id: str) -> ProductImageMetadata | None:
        if not item_id:
            return None
        if REVISION_ID_RE.fullmatch(item_id):
            path = self._output_dir / f"{item_id}.json"
            record = self._read_sidecar(path)
            if record is not None:
                revision = _normalize_revision_record(path, record)
                if revision["id"] == item_id:
                    return revision
        for path, record in self._iter_sidecar_records():
            revision = _normalize_revision_record(path, record)
            if revision["id"] == item_id:
                return revision
        return None

    def _read_sidecar(self, meta_file: Path) -> dict[str, Any] | None:
        path = _resolve_contained_file(self._output_dir, meta_file.name)
        if path is None:
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            logger.warning(
                "Skipping Product Image sidecar %s (%s)", path, type(exc).__name__
            )
            return None
        if not isinstance(record, dict):
            logger.warning(
                "Skipping Product Image sidecar %s: expected a JSON object", path
            )
            return None
        return record

    def resolve_raw_image(self, item_id: str) -> Path | None:
        if not REVISION_ID_RE.fullmatch(item_id):
            return None
        return _resolve_contained_file(
            self._output_dir / ".raw", f"{item_id}.png", reject_symlink_directory=True
        )

    def _retain_source_image(self, filename: str, image_bytes: bytes) -> None:
        source_path = self._source_image_path(filename)
        if source_path is None or source_path.parent.is_symlink():
            raise OSError("Invalid Source Image path")
        if self.resolve_source_image(filename) is not None:
            return
        try:
            atomic_write_bytes(source_path, image_bytes, replace=False)
        except FileExistsError:
            if self.resolve_source_image(filename) is None:
                raise

    def resolve_source_image(self, filename: str) -> Path | None:
        source_path = self._source_image_path(filename)
        if source_path is None:
            return None
        return _resolve_contained_file(
            source_path.parent, source_path.name, reject_symlink_directory=True
        )

    def _source_image_path(self, filename: str) -> Path | None:
        if not SOURCE_FILENAME_RE.fullmatch(filename):
            return None
        return self._output_dir / ".sources" / filename

    def resolve_product_image(self, filename: str) -> ResolvedProductImage | None:
        if (
            not filename
            or "\x00" in filename
            or "/" in filename
            or "\\" in filename
            or filename in {".", ".."}
            or filename.startswith(".")
        ):
            return None
        resolved = _resolve_contained_file(self._output_dir, filename)
        if resolved is None:
            return None
        return ResolvedProductImage(
            path=resolved,
            stored_filename=filename,
            export_filename=derive_export_filename(filename),
        )

    def _iter_sidecar_records(self) -> Iterator[tuple[Path, dict[str, Any]]]:
        if not self._output_dir.exists():
            return
        for meta_file in sorted(self._output_dir.glob("*.json")):
            record = self._read_sidecar(meta_file)
            if record is not None:
                yield meta_file, record

    def list_history(self, limit: int = 40) -> list[HistoryLineageItem]:
        if limit <= 0:
            return []

        lineages: dict[str, list[ProductImageMetadata]] = {}
        for path, sidecar in self._iter_sidecar_records():
            record = _normalize_revision_record(path, sidecar)
            raw_filename = record.get("filename")
            if not isinstance(raw_filename, str):
                continue
            resolved_img = self.resolve_product_image(raw_filename)
            if resolved_img is None:
                continue
            cost_usd, cost_source = resolve_record_cost(record)
            record["cost_usd"] = cost_usd
            record["cost_source"] = cost_source
            if not record.get("export_filename"):
                record["export_filename"] = resolved_img.export_filename
            lineages.setdefault(record["root_id"], []).append(record)

        def revision_order(record: ProductImageMetadata) -> tuple[float, str]:
            created_at = record.get("created_at")
            return (
                created_at if isinstance(created_at, (int, float)) else 0,
                record["id"],
            )

        for revisions in lineages.values():
            revisions.sort(key=revision_order)
        ordered = sorted(
            lineages.values(),
            key=lambda revisions: revision_order(revisions[-1]),
            reverse=True,
        )

        history: list[HistoryLineageItem] = []
        for revisions in ordered[:limit]:
            for version, record in enumerate(revisions, start=1):
                record["version"] = version
                if not record.get("export_size"):
                    record["export_size"] = infer_export_size(record.get("output_size"))
                if not record.get("export_format"):
                    record["export_format"] = infer_export_format(
                        record.get("filename", ""), record.get("mime")
                    )
                record.pop("source_url", None)
                source_id = record.get("source_id")
                if isinstance(source_id, str):
                    source_filename, source_url = _source_image_reference(source_id)
                    if self.resolve_source_image(source_filename) is not None:
                        record["source_url"] = source_url
            history.append(
                {
                    **revisions[-1],
                    "revision_count": len(revisions),
                    "revisions": revisions,
                }
            )
        return history

    def build_zip_export(self, filenames: Sequence[str]) -> io.BytesIO | None:
        zip_buffer = io.BytesIO()
        added_count = 0
        used_lower_names: set[str] = set()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for raw_name in filenames:
                resolved = self.resolve_product_image(raw_name)
                if resolved is None:
                    continue
                export_name = allocate_unique_export_filename(
                    resolved.export_filename,
                    used_lower_names,
                )
                archive.write(resolved.path, arcname=export_name)
                added_count += 1

        if added_count == 0:
            return None
        zip_buffer.seek(0)
        return zip_buffer

    def list_records_in_period(
        self,
        *,
        start_ts: float,
        end_ts: float,
        key_fingerprint: str,
        include_unfingerprinted: bool,
    ) -> list[PeriodRecord]:
        matched: list[PeriodRecord] = []
        seen_ids: set[str] = set()
        for meta_file, record in self._iter_sidecar_records():
            created_at = record.get("created_at")
            if isinstance(created_at, bool) or not isinstance(created_at, (int, float)):
                continue
            if not (start_ts <= created_at < end_ts):
                continue

            record_fp = str(record.get("key_fingerprint") or "").strip()
            if record_fp:
                if record_fp != key_fingerprint:
                    continue
            elif not include_unfingerprinted:
                continue

            item_id = str(record.get("id") or meta_file.stem)
            if item_id in seen_ids:
                continue
            seen_ids.add(item_id)
            matched.append(cast(PeriodRecord, {**record, "id": item_id}))
        return matched
