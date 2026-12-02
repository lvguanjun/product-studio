from __future__ import annotations

import io
import json
import os
import re
import threading
import uuid
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

INTERNAL_ID_PREFIX_RE = re.compile(r"^[0-9a-f]{12}_(.+)$", re.IGNORECASE)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target.with_name(
        f".{target.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    try:
        temp_path.write_bytes(data)
        os.replace(temp_path, target)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    atomic_write_bytes(path, encoded)


def derive_export_filename(stored_filename: str) -> str:
    safe_name = Path(stored_filename).name
    if not safe_name or safe_name in {".", ".."}:
        return "product_white.png"
    matched = INTERNAL_ID_PREFIX_RE.match(safe_name)
    if matched:
        return matched.group(1)
    return safe_name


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
class ResolvedOutputFile:
    path: Path
    stored_filename: str
    export_filename: str


def _sanitize_source_stem(orig_name: str | None) -> str:
    orig_stem = Path(orig_name or "product").stem[:40]
    safe_stem = (
        "".join(
            ch if (ch.isalnum() or ch in ("-", "_", ".")) else "_" for ch in orig_stem
        ).strip("_")
        or "product"
    )
    return safe_stem


class ProductImageStore:
    def __init__(self, output_dir: Path) -> None:
        self._output_dir = Path(output_dir)

    @property
    def output_dir(self) -> Path:
        return self._output_dir

    def save_product_image(
        self,
        *,
        item_id: str,
        image_bytes: bytes,
        ext: str,
        mime_type: str,
        output_size: str,
        orig_name: str | None,
        model: str,
        quality: str,
        elapsed: float,
        usage: dict[str, Any],
        cost_usd: float,
        cost_source: str,
        key_fingerprint: str,
        preprocess: dict[str, Any],
        created_at: int,
    ) -> dict[str, Any]:
        safe_stem = _sanitize_source_stem(orig_name)
        saved_name = f"{item_id}_{safe_stem}_white.{ext}"
        export_name = f"{safe_stem}_white.{ext}"

        meta: dict[str, Any] = {
            "id": item_id,
            "filename": saved_name,
            "export_filename": export_name,
            "orig_name": orig_name or "image.png",
            "url": f"/api/outputs/{saved_name}",
            "mime": mime_type,
            "size_kb": round(len(image_bytes) / 1024, 1),
            "output_size": output_size,
            "model": model,
            "quality": quality,
            "elapsed": elapsed,
            "usage": usage,
            "cost_usd": cost_usd,
            "cost_source": cost_source,
            "key_fingerprint": key_fingerprint,
            "preprocess": preprocess,
            "created_at": created_at,
        }
        atomic_write_bytes(self._output_dir / saved_name, image_bytes)
        atomic_write_json(self._output_dir / f"{item_id}.json", meta)
        return meta

    def resolve_output_file(self, filename: str) -> ResolvedOutputFile | None:
        if (
            not filename
            or "\x00" in filename
            or "/" in filename
            or "\\" in filename
            or filename in {".", ".."}
            or filename.startswith(".")
        ):
            return None
        if not self._output_dir.exists():
            return None

        base_dir = self._output_dir.resolve()
        candidate = self._output_dir / filename
        if candidate.is_symlink():
            return None
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            return None
        if resolved.parent != base_dir or not resolved.is_file():
            return None
        return ResolvedOutputFile(
            path=resolved,
            stored_filename=filename,
            export_filename=derive_export_filename(filename),
        )

    def list_history(
        self,
        limit: int = 40,
        *,
        cost_resolver: Callable[[dict[str, Any]], tuple[float, str]] | None = None,
    ) -> list[dict[str, Any]]:
        if not self._output_dir.exists() or limit <= 0:
            return []

        if cost_resolver is None:
            from product_studio.balance import resolve_record_cost

            resolver: Callable[[dict[str, Any]], tuple[float, str]] = (
                resolve_record_cost
            )
        else:
            resolver = cost_resolver

        records: list[dict[str, Any]] = []
        for meta_file in self._output_dir.glob("*.json"):
            try:
                record = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            raw_filename = record.get("filename")
            if not isinstance(raw_filename, str):
                continue
            resolved_img = self.resolve_output_file(raw_filename)
            if resolved_img is None:
                continue
            if "cost_usd" not in record:
                cost_usd, cost_source = resolver(record)
                record["cost_usd"] = cost_usd
                record["cost_source"] = cost_source
            if not record.get("export_filename"):
                record["export_filename"] = resolved_img.export_filename
            records.append(record)

        records.sort(key=lambda item: item.get("created_at", 0), reverse=True)
        return records[:limit]

    def build_zip_export(self, filenames: Sequence[str]) -> io.BytesIO | None:
        zip_buffer = io.BytesIO()
        added_count = 0
        used_lower_names: set[str] = set()
        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for raw_name in filenames:
                resolved = self.resolve_output_file(raw_name)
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
    ) -> list[dict[str, Any]]:
        if not self._output_dir.exists():
            return []

        matched: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for meta_file in sorted(self._output_dir.glob("*.json")):
            try:
                record = json.loads(meta_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(record, dict):
                continue
            created_at = record.get("created_at")
            if isinstance(created_at, bool) or not isinstance(created_at, (int, float)):
                continue
            if not (start_ts <= float(created_at) < end_ts):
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
            matched.append({**record, "id": item_id})
        return matched
