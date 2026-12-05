from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from product_studio.catalog import DEFAULT_MODEL_ID, ModelId, QualityLevel
from product_studio.storage import atomic_write_json

ExportSize = Literal["1000x1000", "800x800", "native"]
ExportFormat = Literal["png", "jpg", "webp"]

logger = logging.getLogger(__name__)


class AdvancedSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    model: ModelId
    quality: QualityLevel
    concurrency: int = Field(ge=1, le=4)
    export_size: ExportSize
    export_format: ExportFormat


FACTORY_DEFAULTS = AdvancedSettings(
    model=DEFAULT_MODEL_ID,
    quality="medium",
    concurrency=2,
    export_size="1000x1000",
    export_format="png",
)


class SettingsStore:
    def __init__(self, outputs_dir: Path) -> None:
        self._settings_dir = Path(outputs_dir) / ".settings"
        self._file_path = self._settings_dir / "global_defaults.json"
        self._lock = threading.Lock()

    def load(self) -> AdvancedSettings:
        with self._lock:
            return self._read_unlocked()

    def save(self, settings: AdvancedSettings) -> AdvancedSettings:
        with self._lock:
            self._write_unlocked(settings)
            return settings

    def _read_unlocked(self) -> AdvancedSettings:
        try:
            raw = json.loads(self._file_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return FACTORY_DEFAULTS
        except (OSError, ValueError) as exc:
            logger.warning(
                "Using factory Global Defaults after failing to read %s (%s)",
                self._file_path,
                type(exc).__name__,
            )
            return FACTORY_DEFAULTS
        if not isinstance(raw, dict):
            logger.warning(
                "Using factory Global Defaults because %s is not a JSON object",
                self._file_path,
            )
            return FACTORY_DEFAULTS

        merged: dict[str, object] = FACTORY_DEFAULTS.model_dump()
        for field_name in AdvancedSettings.model_fields:
            if field_name not in raw:
                continue
            candidate = {**merged, field_name: raw[field_name]}
            try:
                AdvancedSettings.model_validate(candidate)
            except ValidationError:
                logger.warning("Ignoring invalid Global Defaults field %s", field_name)
                continue
            merged[field_name] = raw[field_name]
        return AdvancedSettings.model_validate(merged)

    def _write_unlocked(self, settings: AdvancedSettings) -> None:
        atomic_write_json(self._file_path, settings.model_dump())
