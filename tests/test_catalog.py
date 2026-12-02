from __future__ import annotations

import math
from typing import get_args

import pytest

from product_studio.catalog import (
    DEFAULT_MODEL_ID,
    MODEL_CATALOG,
    ModelId,
    QualityLevel,
    get_model_pricing,
    get_model_spec,
    list_public_models,
    list_public_presets,
)


def test_catalog_models_match_literal_ids_and_define_complete_pricing() -> None:
    literal_model_ids = get_args(ModelId)
    literal_qualities = set(get_args(QualityLevel))

    catalog_ids = [spec.id for spec in MODEL_CATALOG]
    assert len(catalog_ids) == len(set(catalog_ids))
    assert set(catalog_ids) == set(literal_model_ids)
    assert DEFAULT_MODEL_ID in catalog_ids

    for spec in MODEL_CATALOG:
        assert spec.label.strip()
        assert get_model_spec(spec.id) == spec
        assert get_model_pricing(spec.id) == spec.pricing
        assert set(spec.unit_estimates_usd.keys()) == literal_qualities
        for estimate in spec.unit_estimates_usd.values():
            assert math.isfinite(estimate)
            assert estimate > 0
        for rate in (
            spec.pricing.input_text_per_million,
            spec.pricing.input_image_per_million,
            spec.pricing.output_text_per_million,
            spec.pricing.output_image_per_million,
        ):
            assert math.isfinite(rate)
            assert rate >= 0

    assert get_model_spec("unknown-model") is None
    assert get_model_pricing("unknown-model") is None


def test_public_models_include_unit_estimates_and_return_fresh_copies() -> None:
    models_first = list_public_models()
    assert models_first == [
        {
            "id": "gpt-image-2.5-sunburst",
            "label": "gpt-image-2.5-sunburst（默认推荐）",
            "unit_estimates_usd": {"low": 0.015, "medium": 0.04, "high": 0.12},
        },
        {
            "id": "gpt-image-2.5-flare",
            "label": "gpt-image-2.5-flare（快速）",
            "unit_estimates_usd": {"low": 0.015, "medium": 0.04, "high": 0.12},
        },
        {
            "id": "gpt-image-2.6-sunburst",
            "label": "gpt-image-2.6-sunburst（精细编辑）",
            "unit_estimates_usd": {"low": 0.035, "medium": 0.07, "high": 0.12},
        },
        {
            "id": "gpt-image-2.6-flare",
            "label": "gpt-image-2.6-flare（快速迭代）",
            "unit_estimates_usd": {"low": 0.035, "medium": 0.07, "high": 0.12},
        },
    ]

    models_first[0]["unit_estimates_usd"]["low"] = 999.0
    models_second = list_public_models()
    assert models_second[0]["unit_estimates_usd"]["low"] == pytest.approx(0.015)


def test_public_presets_expose_builtin_scene_preset_as_fresh_copy() -> None:
    presets = list_public_presets()
    assert len(presets) == 1
    preset = presets[0]
    assert preset["id"] == "aliexpress_white"
    assert preset["name"] == "速卖通白底主图"
    assert preset["tag"].strip()
    assert preset["description"].strip()
    assert preset["prompt"].strip()

    presets[0]["name"] = "mutated"
    assert list_public_presets()[0]["name"] == "速卖通白底主图"
