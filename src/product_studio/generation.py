from __future__ import annotations

import asyncio
import base64
import json
import os
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from product_studio.balance import (
    BalanceLedger,
    calculate_generation_cost,
    compute_key_fingerprint,
)
from product_studio.catalog import ModelId, QualityLevel
from product_studio.image_codec import (
    postprocess_product_image,
    preprocess_source_image,
)
from product_studio.settings import ExportFormat, ExportSize
from product_studio.storage import ProductImageStore, ProductImageWrite
from product_studio.upstream_gate import (
    GateQueueTimeoutError,
    UpstreamGate,
    is_insufficient_quota_response,
)

DEFAULT_GATEWAY_URL = "https://api.openai.com/v1"
UPSTREAM_TIMEOUT_SECONDS = 180.0


@dataclass(frozen=True)
class GatewayConfig:
    api_key: str
    base_url: str = DEFAULT_GATEWAY_URL
    cf_aig_token: str = ""


def load_gateway_config_from_env() -> GatewayConfig:
    api_key = (os.getenv("API_KEY") or os.getenv("OPENAI_API_KEY") or "").strip()
    base_url = (
        (os.getenv("OPENAI_BASE_URL") or "").strip() or DEFAULT_GATEWAY_URL
    ).rstrip("/")
    cf_aig_token = (os.getenv("CF_AIG_TOKEN") or "").strip()
    return GatewayConfig(
        api_key=api_key,
        base_url=base_url,
        cf_aig_token=cf_aig_token,
    )


@dataclass(frozen=True)
class UpstreamImageEditRequest:
    base_url: str
    api_key: str
    model: ModelId
    prompt: str
    size: str
    quality: QualityLevel
    output_format: str
    image_bytes: bytes
    image_filename: str = "input.jpg"
    image_mime_type: str = "image/jpeg"
    cf_aig_token: str = ""

    @property
    def endpoint_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/images/edits"

    def build_headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "User-Agent": "ProductStudio/1.0",
        }
        if self.cf_aig_token:
            headers["cf-aig-authorization"] = f"Bearer {self.cf_aig_token}"
        return headers

    def build_form_data(self) -> dict[str, str]:
        return {
            "model": self.model,
            "prompt": self.prompt,
            "size": self.size,
            "quality": self.quality,
            "output_format": self.output_format,
        }


@dataclass(frozen=True)
class UpstreamImageEditResponse:
    status_code: int = 200
    headers: Mapping[str, str] = field(default_factory=dict)
    payload: Any = None
    text: str = ""

    def __post_init__(self) -> None:
        if not self.text and self.payload is not None:
            object.__setattr__(self, "text", json.dumps(self.payload))

    def json(self) -> Any:
        if self.payload is not None:
            return self.payload
        return json.loads(self.text)


class UpstreamImageTransport(Protocol):
    async def edit_image(
        self, request: UpstreamImageEditRequest
    ) -> UpstreamImageEditResponse: ...


class UpstreamTimeoutError(Exception):
    """Raised when an upstream image-edit request times out."""


class HttpxUpstreamImageTransport:
    def __init__(
        self,
        *,
        timeout_seconds: float = UPSTREAM_TIMEOUT_SECONDS,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout_seconds = timeout_seconds
        self._http_transport = http_transport

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    async def edit_image(
        self, request: UpstreamImageEditRequest
    ) -> UpstreamImageEditResponse:
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                transport=self._http_transport,
            ) as client:
                response = await client.post(
                    request.endpoint_url,
                    headers=request.build_headers(),
                    data=request.build_form_data(),
                    files={
                        "image": (
                            request.image_filename,
                            request.image_bytes,
                            request.image_mime_type,
                        )
                    },
                )
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(str(exc)) from exc

        parsed_payload: Any = None
        try:
            parsed_payload = response.json()
        except ValueError:
            parsed_payload = None
        return UpstreamImageEditResponse(
            status_code=response.status_code,
            headers=dict(response.headers),
            payload=parsed_payload,
            text=response.text,
        )


@dataclass(frozen=True)
class GenerationRequest:
    source_bytes: bytes
    source_filename: str | None
    prompt: str
    model: ModelId
    quality: QualityLevel = "medium"
    size: str = "auto"
    export_size: ExportSize = "1000x1000"
    export_format: ExportFormat = "png"


@dataclass(frozen=True)
class GenerationOutcome:
    metadata: dict[str, Any]
    balance: dict[str, Any]

    def to_response_payload(self) -> dict[str, Any]:
        return {**self.metadata, "balance": self.balance}


class GenerationError(Exception):
    def __init__(
        self,
        *,
        status_code: int,
        detail: str,
        code: str | None = None,
        headers: Mapping[str, str] | None = None,
        balance: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.code = code
        self.headers = dict(headers) if headers else None
        self.balance = balance

    def to_response_body(self) -> dict[str, Any]:
        body: dict[str, Any] = {"detail": self.detail}
        if self.code is not None:
            body["code"] = self.code
        if self.balance is not None:
            body["balance"] = self.balance
        return body


class ApiNotConfiguredError(GenerationError):
    def __init__(self) -> None:
        super().__init__(
            status_code=500,
            detail="未在 .env 中检测到 API_KEY 或 OPENAI_API_KEY",
        )


class BalanceThresholdExceededError(GenerationError):
    def __init__(self, balance: dict[str, Any]) -> None:
        super().__init__(
            status_code=402,
            code="BALANCE_BELOW_THRESHOLD",
            detail=str(balance.get("disabled_reason") or "余额不足"),
            balance=balance,
        )


class InvalidSourceImageError(GenerationError):
    def __init__(self, detail: str) -> None:
        super().__init__(status_code=400, detail=detail)


class UpstreamQueueTimeoutError(GenerationError):
    def __init__(self, detail: str, *, retry_after_seconds: int) -> None:
        super().__init__(
            status_code=429,
            code="UPSTREAM_QUEUE_TIMEOUT",
            detail=detail,
            headers={"Retry-After": str(retry_after_seconds)},
        )


class InsufficientQuotaError(GenerationError):
    def __init__(self, detail: str) -> None:
        super().__init__(
            status_code=429,
            code="INSUFFICIENT_QUOTA",
            detail=detail,
        )


class UpstreamRateLimitedError(GenerationError):
    def __init__(self, detail: str, *, retry_after_seconds: int | None = None) -> None:
        headers = (
            {"Retry-After": str(retry_after_seconds)}
            if retry_after_seconds is not None
            else None
        )
        super().__init__(
            status_code=429,
            code="UPSTREAM_RATE_LIMITED",
            detail=detail,
            headers=headers,
        )


class UpstreamRequestTimeoutError(GenerationError):
    def __init__(self) -> None:
        super().__init__(status_code=504, detail="网关生成超时，请稍后重试")


class UpstreamGatewayError(GenerationError):
    def __init__(self, detail: str, *, status_code: int = 502) -> None:
        super().__init__(status_code=status_code, detail=detail)


@dataclass(frozen=True)
class _ChargedGenerationOutcome:
    b64_image: str
    usage: dict[str, Any]
    cost_usd: float
    cost_source: str
    created_at: int
    balance: dict[str, Any]


def _extract_upstream_error_detail(response: UpstreamImageEditResponse) -> str:
    error_detail = response.text[:500]
    try:
        err_json = response.json()
    except ValueError:
        return error_detail
    if isinstance(err_json, dict) and "error" in err_json:
        err_obj = err_json["error"]
        if isinstance(err_obj, dict):
            return str(err_obj.get("message", error_detail))
        return str(err_obj)
    return error_detail


class ProductImageGenerator:
    def __init__(
        self,
        *,
        image_store: ProductImageStore,
        ledger: BalanceLedger,
        upstream_gate: UpstreamGate,
        upstream_transport: UpstreamImageTransport,
        config_loader: Callable[[], GatewayConfig] = load_gateway_config_from_env,
    ) -> None:
        self._image_store = image_store
        self._ledger = ledger
        self._upstream_gate = upstream_gate
        self._upstream_transport = upstream_transport
        self._config_loader = config_loader

    async def generate(self, request: GenerationRequest) -> GenerationOutcome:
        config = self._config_loader()
        if not config.api_key:
            raise ApiNotConfiguredError()

        current_balance = self._ledger.get_status(config.api_key)
        if current_balance["disabled"]:
            raise BalanceThresholdExceededError(current_balance)

        if not request.source_bytes:
            raise InvalidSourceImageError("上传的图片为空")

        started_at = time.time()
        try:
            processed_bytes, preprocess_report = await asyncio.to_thread(
                preprocess_source_image, request.source_bytes
            )
        except Exception as exc:
            raise InvalidSourceImageError(f"图片预处理失败: {exc}") from exc

        upstream_request = UpstreamImageEditRequest(
            base_url=config.base_url,
            api_key=config.api_key,
            model=request.model,
            prompt=request.prompt.strip(),
            size=request.size,
            quality=request.quality,
            output_format="png",
            image_bytes=processed_bytes,
            cf_aig_token=config.cf_aig_token,
        )

        item_id = uuid.uuid4().hex[:12]
        charged_outcome: _ChargedGenerationOutcome | None = None

        def _recheck_balance_before_dispatch() -> None:
            latest_balance = self._ledger.get_status(config.api_key)
            if latest_balance["disabled"]:
                raise BalanceThresholdExceededError(latest_balance)

        def _record_charge_before_slot_release(
            upstream_response: UpstreamImageEditResponse,
        ) -> None:
            nonlocal charged_outcome
            if upstream_response.status_code != 200:
                return
            body = upstream_response.json()
            data_items = body.get("data") or []
            b64_image = data_items[0].get("b64_json") if data_items else None
            if not b64_image:
                return
            usage_payload = body.get("usage") or {}
            cost_usd_val, cost_source_val = calculate_generation_cost(
                request.model, usage_payload
            )
            recorded_at = int(time.time())
            balance_after_charge = self._ledger.record_charge(
                config.api_key,
                item_id=item_id,
                model=request.model,
                cost_usd=cost_usd_val,
                cost_source=cost_source_val,
                created_at=recorded_at,
            )
            charged_outcome = _ChargedGenerationOutcome(
                b64_image=b64_image,
                usage=usage_payload,
                cost_usd=cost_usd_val,
                cost_source=cost_source_val,
                created_at=recorded_at,
                balance=balance_after_charge,
            )

        try:
            response = await self._upstream_gate.execute(
                lambda: self._upstream_transport.edit_image(upstream_request),
                before_dispatch=_recheck_balance_before_dispatch,
                on_final_response=_record_charge_before_slot_release,
            )
        except BalanceThresholdExceededError:
            raise
        except GateQueueTimeoutError as exc:
            raise UpstreamQueueTimeoutError(
                str(exc), retry_after_seconds=exc.retry_after_seconds
            ) from exc
        except (UpstreamTimeoutError, httpx.TimeoutException) as exc:
            raise UpstreamRequestTimeoutError() from exc
        except Exception as exc:
            raise UpstreamGatewayError(f"请求网关失败: {exc}") from exc

        if response.status_code != 200:
            detail_text = (
                f"API 返回错误 ({response.status_code}): "
                f"{_extract_upstream_error_detail(response)}"
            )
            if response.status_code == 429:
                if is_insufficient_quota_response(response):
                    raise InsufficientQuotaError(detail_text)
                retry_after = self._upstream_gate.retry_after_seconds_for(response)
                raise UpstreamRateLimitedError(
                    detail_text, retry_after_seconds=retry_after
                )
            raise UpstreamGatewayError(detail_text, status_code=response.status_code)

        if charged_outcome is None:
            raise UpstreamGatewayError("API 未返回图片数据", status_code=502)

        raw_generated = base64.b64decode(charged_outcome.b64_image)
        encoded = await asyncio.to_thread(
            postprocess_product_image,
            raw_generated,
            export_size=request.export_size,
            export_format=request.export_format,
        )

        elapsed = round(time.time() - started_at, 2)
        key_fingerprint = compute_key_fingerprint(config.api_key)
        meta = self._image_store.save_product_image(
            ProductImageWrite(
                item_id=item_id,
                image_bytes=encoded.image_bytes,
                ext=encoded.ext,
                mime_type=encoded.mime_type,
                output_size=encoded.output_size,
                source_filename=request.source_filename,
                source_image_bytes=upstream_request.image_bytes,
                prompt=upstream_request.prompt,
                model=request.model,
                quality=request.quality,
                elapsed=elapsed,
                usage=charged_outcome.usage,
                cost_usd=charged_outcome.cost_usd,
                cost_source=charged_outcome.cost_source,
                key_fingerprint=key_fingerprint,
                preprocess=preprocess_report,
                created_at=charged_outcome.created_at,
            )
        )
        return GenerationOutcome(metadata=meta, balance=charged_outcome.balance)
