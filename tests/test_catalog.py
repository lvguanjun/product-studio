from __future__ import annotations

import math
from typing import get_args

import pytest

from product_studio.catalog import (
    DEFAULT_MODEL_ID,
    MODEL_CATALOG,
    ModelId,
    QualityLevel,
    calculate_generation_cost,
    get_model_pricing,
    get_model_spec,
    list_public_models,
    list_public_presets,
    resolve_record_cost,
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


def test_sunburst_uses_token_details_pricing() -> None:
    usage = {
        "input_tokens": 1067,
        "input_tokens_details": {"image_tokens": 928, "text_tokens": 139},
        "output_tokens": 439,
        "output_tokens_details": {"image_tokens": 439, "text_tokens": 0},
        "total_tokens": 1506,
    }
    cost_usd, source = calculate_generation_cost("gpt-image-2.5-sunburst", usage)
    assert source == "usage"
    assert cost_usd == pytest.approx(0.021289, abs=1e-6)


def test_gpt_image_2_6_series_pricing() -> None:
    usage = {
        "input_tokens": 1000,
        "input_tokens_details": {"image_tokens": 800, "text_tokens": 200},
        "output_tokens": 600,
        "output_tokens_details": {"image_tokens": 500, "text_tokens": 100},
    }
    for model_id in ("gpt-image-2.6-sunburst", "gpt-image-2.6-flare"):
        cost_usd, source = calculate_generation_cost(model_id, usage)
        assert source == "usage"
        assert cost_usd == pytest.approx(0.0224, abs=1e-6)


def test_missing_usage_or_unknown_model_falls_back_to_0_04() -> None:
    cost_empty, cost_source_empty = calculate_generation_cost(
        "gpt-image-2.5-sunburst", {}
    )
    assert cost_source_empty == "fallback"
    assert cost_empty == pytest.approx(0.04, abs=1e-6)

    for retired_or_unknown in (
        "gpt-image-future-9",
        "gpt-image-2",
        "gpt-image-1.5",
        "gpt-image-1-mini",
    ):
        cost_unknown, cost_source_unknown = calculate_generation_cost(
            retired_or_unknown,
            {"input_tokens": 1000, "output_tokens": 500},
        )
        assert cost_source_unknown == "fallback"
        assert cost_unknown == pytest.approx(0.04, abs=1e-6)


def test_every_catalog_model_calculates_usage_based_cost() -> None:
    usage = {
        "input_tokens": 1000,
        "input_tokens_details": {"image_tokens": 800, "text_tokens": 200},
        "output_tokens": 500,
        "output_tokens_details": {"image_tokens": 500, "text_tokens": 0},
    }
    for spec in MODEL_CATALOG:
        cost_usd, source = calculate_generation_cost(spec.id, usage)
        assert source == "usage"
        assert cost_usd > 0


@pytest.mark.parametrize(
    "tokens",
    [True, False, float("inf"), float("-inf"), float("nan"), 10**400, 1e300, 1e308],
    ids=[
        "true",
        "false",
        "inf",
        "negative-inf",
        "nan",
        "oversized-int",
        "oversized-float",
        "overflowing-float",
    ],
)
def test_invalid_token_counts_fall_back_to_flat_pricing(tokens: int | float) -> None:
    assert calculate_generation_cost(DEFAULT_MODEL_ID, {"output_tokens": tokens}) == (
        0.04,
        "fallback",
    )
    assert calculate_generation_cost(
        DEFAULT_MODEL_ID, {"input_tokens": 1000, "output_tokens": tokens}
    ) == (0.04, "fallback")
    assert resolve_record_cost(
        {
            "model": DEFAULT_MODEL_ID,
            "usage": {
                "input_tokens": 1000,
                "output_tokens_details": {"image_tokens": tokens},
            },
        }
    ) == (0.04, "fallback")


@pytest.mark.parametrize(
    "stored_cost", [True, False, 10**400], ids=["true", "false", "overflow"]
)
def test_record_cost_recomputes_invalid_costs(stored_cost: int) -> None:
    legacy_record = {"model": "gpt-image-2.5-sunburst", "cost_usd": stored_cost}
    assert resolve_record_cost(legacy_record) == (0.04, "fallback")
    assert resolve_record_cost({**legacy_record, "usage": {"output_tokens": 500}}) == (
        0.015,
        "usage",
    )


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
