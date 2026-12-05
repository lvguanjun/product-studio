from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal, TypedDict

ModelId = Literal[
    "gpt-image-2.5-sunburst",
    "gpt-image-2.5-flare",
    "gpt-image-2.6-sunburst",
    "gpt-image-2.6-flare",
]
QualityLevel = Literal["low", "medium", "high"]
CostSource = Literal["usage", "fallback"]

DEFAULT_MODEL_ID: ModelId = "gpt-image-2.5-sunburst"
FALLBACK_IMAGE_COST_USD = 0.04
TOKENS_PER_MILLION = 1_000_000.0
_MAX_TOKEN_COUNT = (1 << 63) - 1


@dataclass(frozen=True)
class ModelTokenPricing:
    input_text_per_million: float
    input_image_per_million: float
    output_text_per_million: float
    output_image_per_million: float


@dataclass(frozen=True)
class ModelSpec:
    id: ModelId
    label: str
    pricing: ModelTokenPricing
    unit_estimates_usd: Mapping[QualityLevel, float]


class ModelInfo(TypedDict):
    id: ModelId
    label: str
    unit_estimates_usd: dict[QualityLevel, float]


class ScenePreset(TypedDict):
    id: str
    name: str
    tag: str
    description: str
    prompt: str


_GPT_IMAGE_ACTIVE_PRICING = ModelTokenPricing(5.0, 8.0, 0.0, 30.0)
_GPT_IMAGE_2_5_UNIT_ESTIMATES: Mapping[QualityLevel, float] = MappingProxyType(
    {"low": 0.015, "medium": 0.04, "high": 0.12}
)
_GPT_IMAGE_2_6_UNIT_ESTIMATES: Mapping[QualityLevel, float] = MappingProxyType(
    {"low": 0.035, "medium": 0.07, "high": 0.12}
)

MODEL_CATALOG: tuple[ModelSpec, ...] = (
    ModelSpec(
        id="gpt-image-2.5-sunburst",
        label="gpt-image-2.5-sunburst（默认推荐）",
        pricing=_GPT_IMAGE_ACTIVE_PRICING,
        unit_estimates_usd=_GPT_IMAGE_2_5_UNIT_ESTIMATES,
    ),
    ModelSpec(
        id="gpt-image-2.5-flare",
        label="gpt-image-2.5-flare（快速）",
        pricing=_GPT_IMAGE_ACTIVE_PRICING,
        unit_estimates_usd=_GPT_IMAGE_2_5_UNIT_ESTIMATES,
    ),
    ModelSpec(
        id="gpt-image-2.6-sunburst",
        label="gpt-image-2.6-sunburst（精细编辑）",
        pricing=_GPT_IMAGE_ACTIVE_PRICING,
        unit_estimates_usd=_GPT_IMAGE_2_6_UNIT_ESTIMATES,
    ),
    ModelSpec(
        id="gpt-image-2.6-flare",
        label="gpt-image-2.6-flare（快速迭代）",
        pricing=_GPT_IMAGE_ACTIVE_PRICING,
        unit_estimates_usd=_GPT_IMAGE_2_6_UNIT_ESTIMATES,
    ),
)

MODELS_BY_ID: Mapping[str, ModelSpec] = MappingProxyType(
    {spec.id: spec for spec in MODEL_CATALOG}
)

PRESETS: tuple[ScenePreset, ...] = (
    {
        "id": "aliexpress_white",
        "name": "速卖通白底主图",
        "tag": "彻底白底 / 完整居中 / 裁切不补全",
        "description": "提取完整商品主体换纯白底（含内部镂空与缝隙），保留完整包装盒与商品状态标识（如 RB UNIT），去除截图 UI 与桌面反光色偏；完整商品自动居中 75–80%，局部裁切图严格保留原构图且绝不补全。",
        "prompt": (
            "Isolate the complete physical product subject from this image onto a clean, uniform pure solid white (#FFFFFF) studio background for an e-commerce product photo. "
            "If the item is shown in or as retail packaging (such as a white or colored retail box, carton, or blister pack), the entire packaging—including its outer edges, silhouette, brand text, specs, and printed product artwork on the cover—is the product subject: "
            "keep the whole box intact with subtle natural edge definition against the pure white background, and never strip away a white box as background or extract printed cover illustrations as separate floating products. "
            "Completely remove all original background surfaces—including both the exterior background and any original background visible through interior holes, cutouts, handles, gaps, and transparent areas—"
            "as well as unrelated objects, store watermarks, app UI overlays (navigation bars, buttons, mouse cursor arrows), price tags, thumbnails, and surrounding webpage text. "
            "Keep all product condition, edition, refurbishment, and specification badges, labels, or stickers (such as 'RB UNIT', refurbished/used/open-box markers, or capacity/bundle tags), whether printed on the packaging or overlaid on the product photo. "
            "Only when an external platform UI overlay or store watermark covers part of the product, faithfully restore that locally covered surface without inventing new features.\n\n"
            "Framing:\n"
            "- If the entire product subject is clearly visible inside the frame, center it on pure white (#FFFFFF) at about 75–80% of the canvas with balanced white margins, uniform scaling, and a very subtle natural contact shadow beneath it.\n"
            "- If any part of the product subject is cropped by the frame edges, shown only partially, or photographed as a close-up detail (or whenever uncertain), preserve the exact original crop, cutoff edges, position, proportions, and framing: "
            "never outpaint, extend, reconstruct, complete edge-cropped casing/buttons/partial symbols/text, or recenter missing parts, and do not add extra drop shadow.\n\n"
            "Fidelity & lighting:\n"
            "Strictly preserve the real product subject's exact shape, proportions, inherent colors, textures, packaging borders, logos, product badges/stickers, printed/engraved text, numbers, button symbols, and on-device screens; "
            "never rewrite, spell-check, invent, or artificially sharpen blurry or cropped characters—authenticity takes priority over sharpness. "
            "Apply clean, even commercial studio lighting with subtle white balance correction to neutralize colored ambient casts or reflections from the original background while keeping true product colors accurate."
        ),
    },
)


def get_model_spec(model_id: str) -> ModelSpec | None:
    return MODELS_BY_ID.get(model_id)


def get_model_pricing(model_id: str) -> ModelTokenPricing | None:
    spec = MODELS_BY_ID.get(model_id)
    return spec.pricing if spec is not None else None


def _parse_token_count_for_pricing(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        parsed = int(value)
    except OverflowError:
        return None
    except (TypeError, ValueError):
        return 0
    if abs(parsed) > _MAX_TOKEN_COUNT:
        return None
    return max(0, parsed)


def _extract_token_pair(
    usage: Mapping[str, object],
    details_key: str,
    total_key: str,
) -> tuple[int, int] | None:
    details = usage.get(details_key)
    if isinstance(details, Mapping) and (
        "image_tokens" in details or "text_tokens" in details
    ):
        image_tokens = _parse_token_count_for_pricing(details.get("image_tokens"))
        text_tokens = _parse_token_count_for_pricing(details.get("text_tokens"))
    else:
        image_tokens = _parse_token_count_for_pricing(usage.get(total_key))
        text_tokens = 0
    if image_tokens is None or text_tokens is None:
        return None
    return image_tokens, text_tokens


def calculate_generation_cost(
    model: str,
    usage: Mapping[str, object] | None,
) -> tuple[float, CostSource]:
    pricing = get_model_pricing(model)
    if pricing is None or not isinstance(usage, Mapping) or not usage:
        return FALLBACK_IMAGE_COST_USD, "fallback"

    input_tokens = _extract_token_pair(usage, "input_tokens_details", "input_tokens")
    output_tokens = _extract_token_pair(usage, "output_tokens_details", "output_tokens")
    if input_tokens is None or output_tokens is None:
        return FALLBACK_IMAGE_COST_USD, "fallback"
    input_image_tokens, input_text_tokens = input_tokens
    output_image_tokens, output_text_tokens = output_tokens

    total_counted = (
        input_image_tokens
        + input_text_tokens
        + output_image_tokens
        + output_text_tokens
    )
    if total_counted == 0:
        return FALLBACK_IMAGE_COST_USD, "fallback"

    cost_usd = (
        input_text_tokens * pricing.input_text_per_million
        + input_image_tokens * pricing.input_image_per_million
        + output_text_tokens * pricing.output_text_per_million
        + output_image_tokens * pricing.output_image_per_million
    ) / TOKENS_PER_MILLION
    return round(cost_usd, 6), "usage"


def resolve_record_cost(record: Mapping[str, object]) -> tuple[float, CostSource]:
    raw_cost = record.get("cost_usd")
    if not isinstance(raw_cost, bool) and isinstance(raw_cost, (int, float)):
        try:
            cost_usd = float(raw_cost)
        except OverflowError:
            pass
        else:
            if math.isfinite(cost_usd) and cost_usd >= 0:
                source: CostSource = (
                    "fallback" if record.get("cost_source") == "fallback" else "usage"
                )
                return round(cost_usd, 6), source
    usage = record.get("usage")
    return calculate_generation_cost(
        str(record.get("model") or ""), usage if isinstance(usage, Mapping) else None
    )


def list_public_models() -> list[ModelInfo]:
    return [
        {
            "id": spec.id,
            "label": spec.label,
            "unit_estimates_usd": dict(spec.unit_estimates_usd),
        }
        for spec in MODEL_CATALOG
    ]


def list_public_presets() -> list[ScenePreset]:
    return [
        {
            "id": preset["id"],
            "name": preset["name"],
            "tag": preset["tag"],
            "description": preset["description"],
            "prompt": preset["prompt"],
        }
        for preset in PRESETS
    ]
