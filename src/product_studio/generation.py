from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.request import Request

import httpx

from product_studio.balance import (
    BalanceLedger,
    BalanceStatus,
    compute_key_fingerprint,
)
from product_studio.catalog import (
    DEFAULT_MODEL_ID,
    MODELS_BY_ID,
    CostSource,
    ModelId,
    QualityLevel,
    calculate_generation_cost,
)
from product_studio.image_codec import (
    PreprocessReport,
    postprocess_product_image,
    preprocess_source_image,
)
from product_studio.settings import ExportFormat, ExportSize
from product_studio.storage import (
    ProductImageMetadata,
    ProductImageStore,
    ProductImageWrite,
    infer_export_format,
    infer_export_size,
)
from product_studio.upstream_gate import (
    GateQueueTimeoutError,
    UpstreamGate,
    is_insufficient_quota_response,
)

DEFAULT_GATEWAY_URL = "https://api.openai.com/v1"
UPSTREAM_TIMEOUT_SECONDS = 180.0
MAX_EDIT_INSTRUCTION_LENGTH = 2000
EXPORT_MIME_TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}

GenerationSize = Literal["auto", "1024x1024", "1024x1536", "1536x1024"]

logger = logging.getLogger(__name__)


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
class UpstreamEditImage:
    image_bytes: bytes
    filename: str
    mime_type: str


@dataclass(frozen=True)
class UpstreamImageEditRequest:
    base_url: str
    api_key: str
    model: ModelId
    prompt: str
    size: str
    quality: QualityLevel
    output_format: str
    images: tuple[UpstreamEditImage, ...]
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


class UpstreamTransportError(Exception):
    """Raised when an upstream image-edit request fails at the transport seam."""


class _RejectUpstreamCookies(DefaultCookiePolicy):
    def set_ok(self, cookie: Cookie, request: Request) -> bool:
        return False


class HttpxUpstreamImageTransport:
    def __init__(
        self,
        *,
        timeout_seconds: float = UPSTREAM_TIMEOUT_SECONDS,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout_seconds = timeout_seconds
        self._http_transport = http_transport
        self._clients: dict[asyncio.AbstractEventLoop, httpx.AsyncClient] = {}
        self._clients_lock = threading.Lock()

    @property
    def timeout_seconds(self) -> float:
        return self._timeout_seconds

    async def aclose(self) -> None:
        with self._clients_lock:
            clients, self._clients = self._clients, {}
        await asyncio.gather(
            *(self._close_client(loop, client) for loop, client in clients.items())
        )

    @staticmethod
    async def _close_client(
        loop: asyncio.AbstractEventLoop, client: httpx.AsyncClient
    ) -> None:
        try:
            if loop is asyncio.get_running_loop() or loop.is_closed():
                await client.aclose()
            elif loop.is_running():
                await asyncio.wrap_future(
                    asyncio.run_coroutine_threadsafe(client.aclose(), loop)
                )
            else:
                await asyncio.to_thread(loop.run_until_complete, client.aclose())
        except RuntimeError as exc:
            if not loop.is_closed() or str(exc) != "Event loop is closed":
                raise

    async def edit_image(
        self, request: UpstreamImageEditRequest
    ) -> UpstreamImageEditResponse:
        images = request.images
        field_name = "image" if len(images) == 1 else "image[]"
        loop = asyncio.get_running_loop()
        try:
            with self._clients_lock:
                closed_loops = [owner for owner in self._clients if owner.is_closed()]
                retired_clients = [
                    (owner, self._clients.pop(owner)) for owner in closed_loops
                ]
                client = self._clients.get(loop)
                if client is None:
                    client = httpx.AsyncClient(
                        timeout=self._timeout_seconds,
                        transport=self._http_transport,
                        cookies=CookieJar(policy=_RejectUpstreamCookies()),
                    )
                    self._clients[loop] = client
            for owner, retired_client in retired_clients:
                await self._close_client(owner, retired_client)

            response = await client.post(
                request.endpoint_url,
                headers=request.build_headers(),
                data=request.build_form_data(),
                files=[
                    (field_name, (image.filename, image.image_bytes, image.mime_type))
                    for image in images
                ],
            )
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
        except httpx.TimeoutException as exc:
            raise UpstreamTimeoutError(str(exc)) from exc
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError) as exc:
            raise UpstreamTransportError(str(exc)) from exc


@dataclass(frozen=True)
class GenerationRequest:
    source_bytes: bytes
    source_filename: str | None
    prompt: str
    model: ModelId
    quality: QualityLevel = "medium"
    size: GenerationSize = "auto"
    export_size: ExportSize = "1000x1000"
    export_format: ExportFormat = "png"


@dataclass(frozen=True)
class RefinementRequest:
    parent_id: str | None
    edit_instruction: str
    model: ModelId | None = None
    quality: QualityLevel | None = None


@dataclass(frozen=True)
class GenerationOutcome:
    metadata: ProductImageMetadata
    balance: BalanceStatus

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
        balance: BalanceStatus | None = None,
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
    def __init__(self, balance: BalanceStatus) -> None:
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
    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 502,
        balance: BalanceStatus | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, balance=balance)


class RefinementGuard:
    def __init__(self) -> None:
        self._root_ids: set[str] = set()

    @contextmanager
    def hold(self, root_id: str) -> Iterator[None]:
        if root_id in self._root_ids:
            raise GenerationError(
                status_code=409, detail="该成品图已有微调正在进行，请稍后重试。"
            )
        self._root_ids.add(root_id)
        try:
            yield
        finally:
            self._root_ids.remove(root_id)


@dataclass(frozen=True)
class _ChargedGenerationOutcome:
    b64_image: str
    usage: dict[str, Any]
    cost_usd: float
    cost_source: CostSource
    created_at: float
    balance: BalanceStatus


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


def assemble_refinement_prompt(
    edit_instruction: str, root_prompt: str, *, has_source: bool
) -> str:
    if has_source:
        roles = (
            "Image 1 is the current Product Image Revision to edit. Preserve its "
            "unaffected regions, lighting, framing, and already-corrected areas. "
            "Image 2 is the original Source Image. Consult it only to restore lost "
            "or degraded details, packaging edges, badges, logos, or authentic text."
        )
    else:
        roles = (
            "Edit the supplied Product Image locally. Preserve its unaffected "
            "regions, lighting, framing, and already-corrected areas."
        )
    prompt = (
        f"{roles}\n\n"
        f"Current Edit Instruction (highest priority):\n{edit_instruction}\n\n"
        "Low-priority style and fidelity baseline. The current Edit Instruction "
        "takes priority on conflict. Use the baseline only as a reference and do not "
        "regenerate unaffected regions. Keep the background #FFFFFF, preserve "
        "packaging and badges, never outpaint cropped edges, and do not invent "
        "or rewrite authentic text."
    )
    return f"{prompt}\n{root_prompt}" if root_prompt else prompt


def _read_edit_image(path: Path | None, mime_type: str) -> UpstreamEditImage | None:
    if path is not None:
        try:
            return UpstreamEditImage(path.read_bytes(), path.name, mime_type)
        except OSError as exc:
            logger.warning(
                "Unable to read Refinement image %s (%s)", path, type(exc).__name__
            )
            return None
    return None


class ProductImageGenerator:
    def __init__(
        self,
        *,
        image_store: ProductImageStore,
        ledger: BalanceLedger,
        upstream_gate: UpstreamGate,
        upstream_transport: UpstreamImageTransport,
        config_loader: Callable[[], GatewayConfig] = load_gateway_config_from_env,
        refinement_guard: RefinementGuard | None = None,
    ) -> None:
        self._image_store = image_store
        self._ledger = ledger
        self._upstream_gate = upstream_gate
        self._upstream_transport = upstream_transport
        self._config_loader = config_loader
        self._refinement_guard = refinement_guard or RefinementGuard()

    async def generate(self, request: GenerationRequest) -> GenerationOutcome:
        config = await asyncio.to_thread(self._configured_gateway)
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
            images=(UpstreamEditImage(processed_bytes, "input.jpg", "image/jpeg"),),
            cf_aig_token=config.cf_aig_token,
        )
        return await self._generate_product_image(
            upstream_request,
            started_at=started_at,
            source_filename=request.source_filename,
            source_image_bytes=processed_bytes,
            preprocess=preprocess_report,
            export_size=request.export_size,
            export_format=request.export_format,
        )

    async def refine(self, request: RefinementRequest) -> GenerationOutcome:
        started_at = time.time()
        parent_id = request.parent_id or ""
        parent = await asyncio.to_thread(
            self._image_store.get_revision_record, parent_id
        )
        if parent is None:
            raise GenerationError(status_code=404, detail="未找到要微调的版本")
        root_id = str(parent.get("root_id") or parent_id)
        with self._refinement_guard.hold(root_id):
            return await self._refine_revision(request, parent, root_id, started_at)

    async def _refine_revision(
        self,
        request: RefinementRequest,
        parent: ProductImageMetadata,
        root_id: str,
        started_at: float,
    ) -> GenerationOutcome:
        parent_id = parent["id"]
        parent_filename = parent.get("filename")
        product = (
            await asyncio.to_thread(
                self._image_store.resolve_product_image, parent_filename
            )
            if isinstance(parent_filename, str)
            else None
        )
        if product is None:
            raise GenerationError(status_code=404, detail="未找到要微调的图片")
        edit_instruction = request.edit_instruction.strip()
        if not 1 <= len(edit_instruction) <= MAX_EDIT_INSTRUCTION_LENGTH:
            raise GenerationError(
                status_code=422,
                detail=f"微调指令须为 1 至 {MAX_EDIT_INSTRUCTION_LENGTH} 个字符",
            )
        config = await asyncio.to_thread(self._configured_gateway)

        stored_format = infer_export_format(product.stored_filename, parent.get("mime"))
        stored_source_id = parent.get("source_id")
        source_id = stored_source_id if isinstance(stored_source_id, str) else None
        parent_image, source_image = await asyncio.to_thread(
            self._read_refinement_images,
            parent_id,
            product.path,
            stored_format,
            source_id,
        )

        root = (
            parent
            if root_id == parent_id
            else await asyncio.to_thread(self._image_store.get_revision_record, root_id)
        )
        root_prompt = root.get("prompt") if root is not None else None
        parent_model = MODELS_BY_ID.get(str(parent.get("model")))
        parent_quality = parent.get("quality")
        export_size = parent.get("export_size")
        if export_size not in ("1000x1000", "800x800", "native"):
            export_size = infer_export_size(parent.get("output_size"))
        export_format = parent.get("export_format")
        if export_format not in ("png", "jpg", "webp"):
            export_format = stored_format
        source_filename = parent.get("orig_name")
        if not source_filename:
            exported = Path(product.export_filename)
            source_filename = exported.stem.removesuffix("_white") + exported.suffix
        upstream_request = UpstreamImageEditRequest(
            base_url=config.base_url,
            api_key=config.api_key,
            cf_aig_token=config.cf_aig_token,
            model=request.model
            or (parent_model.id if parent_model else DEFAULT_MODEL_ID),
            quality=request.quality
            or (
                parent_quality
                if parent_quality in ("low", "medium", "high")
                else "medium"
            ),
            prompt=assemble_refinement_prompt(
                edit_instruction,
                root_prompt.strip() if isinstance(root_prompt, str) else "",
                has_source=source_image is not None,
            ),
            size="auto",
            output_format="png",
            images=(parent_image, source_image) if source_image else (parent_image,),
        )
        return await self._generate_product_image(
            upstream_request,
            started_at=started_at,
            source_filename=source_filename,
            preprocess=parent.get("preprocess", {}),
            export_size=export_size,
            export_format=export_format,
            source_id=source_id,
            root_id=root_id,
            parent_id=parent_id,
            edit_instruction=edit_instruction,
        )

    def _read_refinement_images(
        self,
        parent_id: str,
        exported_path: Path,
        stored_format: ExportFormat,
        source_id: str | None,
    ) -> tuple[UpstreamEditImage, UpstreamEditImage | None]:
        parent_image = _read_edit_image(
            self._image_store.resolve_raw_image(parent_id), "image/png"
        )
        if parent_image is None:
            parent_image = _read_edit_image(
                exported_path, EXPORT_MIME_TYPES[stored_format]
            )
        if parent_image is None:
            raise GenerationError(status_code=404, detail="未找到要微调的图片")
        source_image = (
            _read_edit_image(
                self._image_store.resolve_source_image(f"{source_id}.jpg"), "image/jpeg"
            )
            if source_id
            else None
        )
        return parent_image, source_image

    def _configured_gateway(self) -> GatewayConfig:
        config = self._config_loader()
        if not config.api_key:
            raise ApiNotConfiguredError()
        self._check_balance(config.api_key)
        return config

    def _check_balance(self, api_key: str) -> None:
        balance = self._ledger.get_status(api_key)
        if balance["disabled"]:
            raise BalanceThresholdExceededError(balance)

    async def _generate_product_image(
        self,
        request: UpstreamImageEditRequest,
        *,
        started_at: float,
        source_filename: str | None,
        preprocess: PreprocessReport,
        export_size: ExportSize,
        export_format: ExportFormat,
        source_image_bytes: bytes | None = None,
        source_id: str | None = None,
        root_id: str | None = None,
        parent_id: str | None = None,
        edit_instruction: str | None = None,
    ) -> GenerationOutcome:
        item_id = uuid.uuid4().hex[:12]
        charged_outcome: _ChargedGenerationOutcome | None = None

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
            recorded_at = time.time()
            balance_after_charge = self._ledger.record_charge(
                request.api_key,
                item_id=item_id,
                model=request.model,
                cost_usd=cost_usd_val,
                cost_source=cost_source_val,
                created_at=int(recorded_at),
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
                lambda: self._upstream_transport.edit_image(request),
                before_dispatch=lambda: self._check_balance(request.api_key),
                on_final_response=_record_charge_before_slot_release,
            )
        except BalanceThresholdExceededError:
            raise
        except GateQueueTimeoutError as exc:
            raise UpstreamQueueTimeoutError(
                str(exc), retry_after_seconds=exc.retry_after_seconds
            ) from exc
        except UpstreamTimeoutError as exc:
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

        stage = "decode"
        try:
            raw_generated = base64.b64decode(charged_outcome.b64_image)
            stage = "post-process"
            encoded = await asyncio.to_thread(
                postprocess_product_image,
                raw_generated,
                export_size=export_size,
                export_format=export_format,
            )
            stage = "persist"
            meta = await asyncio.to_thread(
                self._image_store.save_product_image,
                ProductImageWrite(
                    item_id=item_id,
                    image_bytes=encoded.image_bytes,
                    raw_png=raw_generated,
                    ext=encoded.ext,
                    mime_type=encoded.mime_type,
                    output_size=encoded.output_size,
                    export_size=export_size,
                    export_format=export_format,
                    source_filename=source_filename,
                    source_image_bytes=source_image_bytes,
                    prompt=request.prompt,
                    model=request.model,
                    quality=request.quality,
                    elapsed=round(time.time() - started_at, 2),
                    usage=charged_outcome.usage,
                    cost_usd=charged_outcome.cost_usd,
                    cost_source=charged_outcome.cost_source,
                    key_fingerprint=compute_key_fingerprint(request.api_key),
                    preprocess=preprocess,
                    created_at=charged_outcome.created_at,
                    source_id=source_id,
                    root_id=root_id,
                    parent_id=parent_id,
                    edit_instruction=edit_instruction,
                ),
            )
        except Exception as exc:
            logger.exception("Post-charge %s failed for Revision %s", stage, item_id)
            raise UpstreamGatewayError(
                "网关已计费，但生成图片处理或保存失败",
                balance=charged_outcome.balance,
            ) from exc
        return GenerationOutcome(metadata=meta, balance=charged_outcome.balance)
