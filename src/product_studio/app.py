import asyncio
import base64
import binascii
import io
import os
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, TypedDict, cast

import httpx
import pillow_heif
from dotenv import load_dotenv
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageCms, ImageOps
from pydantic import BaseModel

from product_studio.balance import (
    BalanceLedger,
    calculate_generation_cost,
    compute_key_fingerprint,
)
from product_studio.postprocess import postprocess_product_image
from product_studio.settings import (
    FACTORY_DEFAULTS,
    AdvancedSettings,
    ModelId,
    SettingsStore,
)
from product_studio.storage import ProductImageStore
from product_studio.upstream_gate import (
    GateQueueTimeoutError,
    UpstreamGate,
    is_insufficient_quota_response,
    load_upstream_gate_config_from_env,
)

PACKAGE_DIR = Path(__file__).resolve().parent
STATIC_DIR = PACKAGE_DIR / "static"
HEALTHZ_PATH = "/healthz"

DEFAULT_GATEWAY_URL = "https://api.openai.com/v1"
MAX_INPUT_EDGE_PX = 2048
INPUT_JPEG_QUALITY = 95
PREVIEW_MAX_EDGE_PX = 1200
PREVIEW_JPEG_QUALITY = 85

pillow_heif.register_heif_opener()
_SRGB_PROFILE = ImageCms.createProfile("sRGB")


PRESETS = [
    {
        "id": "aliexpress_white",
        "name": "速卖通白底主图",
        "tag": "彻底白底 / 完整居中 / 裁切不补全",
        "description": "提取商品主体换纯白底（含内部镂空与缝隙），去除截图 UI 与桌面反光色偏；完整商品自动居中 75–80%，局部裁切图严格保留原构图且绝不补全。",
        "prompt": (
            "Isolate only the main physical product from this image onto a clean, uniform pure solid white (#FFFFFF) studio background for an e-commerce product photo. "
            "Completely remove all original background surfaces—including both the exterior background and any original background visible through interior holes, cutouts, handles, gaps, and transparent areas—"
            "as well as any unrelated objects, webpage text, watermarks, app UI overlays, price tags, thumbnails, and mouse cursor arrows. "
            "If an external overlay or watermark covers part of the product, faithfully restore only that locally covered surface without inventing new features.\n\n"
            "Framing:\n"
            "- If the entire product is clearly visible inside the frame, center it on pure white (#FFFFFF) at about 75–80% of the canvas with balanced white margins, uniform scaling, and a very subtle natural contact shadow beneath it.\n"
            "- If any part of the product is cropped by the frame edges, shown only partially, or photographed as a close-up detail (or whenever uncertain), preserve the exact original crop, cutoff edges, position, proportions, and framing: "
            "never outpaint, extend, reconstruct, complete edge-cropped casing/buttons/partial symbols/text, or recenter missing parts, and do not add extra drop shadow.\n\n"
            "Fidelity & lighting:\n"
            "Strictly preserve the real product's exact shape, proportions, inherent colors, textures, logos, printed/engraved text, numbers, button symbols, and on-device screens; "
            "never rewrite, spell-check, invent, or artificially sharpen blurry or cropped characters—authenticity takes priority over sharpness. "
            "Apply clean, even commercial studio lighting with subtle white balance correction to neutralize colored ambient casts or reflections from the original background while keeping true product colors accurate."
        ),
    },
]


class ModelInfo(TypedDict):
    id: ModelId
    label: str


MODELS: list[ModelInfo] = [
    {
        "id": "gpt-image-2.5-sunburst",
        "label": "gpt-image-2.5-sunburst（默认推荐）",
    },
    {
        "id": "gpt-image-2.5-flare",
        "label": "gpt-image-2.5-flare（快速）",
    },
    {
        "id": "gpt-image-2.6-sunburst",
        "label": "gpt-image-2.6-sunburst（精细编辑）",
    },
    {
        "id": "gpt-image-2.6-flare",
        "label": "gpt-image-2.6-flare（快速迭代）",
    },
]

router = APIRouter()


def load_local_env() -> bool:
    return load_dotenv(Path.cwd() / ".env", override=False)


def resolve_output_dir(output_dir: Path | None = None) -> Path:
    if output_dir is not None:
        return Path(output_dir)
    env_dir = (os.getenv("OUTPUT_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.cwd() / "outputs"


def get_output_dir(request: Request) -> Path:
    return cast(Path, request.app.state.output_dir)


def get_image_store(request: Request) -> ProductImageStore:
    return cast(ProductImageStore, request.app.state.image_store)


def get_balance_ledger(request: Request) -> BalanceLedger:
    return cast(BalanceLedger, request.app.state.balance_ledger)


def get_settings_store(request: Request) -> SettingsStore:
    return cast(SettingsStore, request.app.state.settings_store)


def get_upstream_gate(request: Request) -> UpstreamGate:
    return cast(UpstreamGate, request.app.state.upstream_gate)


class _BalanceThresholdExceededError(Exception):
    def __init__(self, balance: dict[str, Any]) -> None:
        self.balance = balance
        super().__init__(str(balance.get("disabled_reason") or "余额不足"))


@dataclass(frozen=True)
class _ChargedGenerationOutcome:
    b64_image: str
    usage: dict[str, Any]
    cost_usd: float
    cost_source: str
    created_at: int
    balance: dict[str, Any]


def _balance_disabled_response(balance: dict[str, Any]) -> JSONResponse:
    return JSONResponse(
        status_code=402,
        content={
            "code": "BALANCE_BELOW_THRESHOLD",
            "detail": balance["disabled_reason"],
            "balance": balance,
        },
    )


def get_access_key() -> str:
    return (os.getenv("ACCESS_KEY") or "").strip()


def verify_basic_auth(auth_header: str | None, expected_key: str) -> bool:
    if not auth_header:
        return False
    scheme, _, encoded = auth_header.partition(" ")
    if scheme.lower() != "basic" or not encoded.strip():
        return False
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return False
    username, separator, password = decoded.partition(":")
    if not separator:
        return False
    expected_bytes = expected_key.encode("utf-8")
    username_matches = secrets.compare_digest(username.encode("utf-8"), expected_bytes)
    password_matches = secrets.compare_digest(password.encode("utf-8"), expected_bytes)
    return bool(username_matches & password_matches)


async def basic_auth_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    if request.url.path == HEALTHZ_PATH and request.method in {"GET", "HEAD"}:
        return await call_next(request)
    expected_key = get_access_key()
    if not expected_key:
        return PlainTextResponse(
            "ACCESS_KEY is not configured.",
            status_code=503,
        )
    if not verify_basic_auth(request.headers.get("Authorization"), expected_key):
        return PlainTextResponse(
            "Unauthorized",
            status_code=401,
            headers={
                "WWW-Authenticate": 'Basic realm="Product Studio", charset="UTF-8"'
            },
        )
    return await call_next(request)


def get_api_config() -> tuple[str, str]:
    api_key = (os.getenv("API_KEY") or os.getenv("OPENAI_API_KEY") or "").strip()
    base_url = (
        (os.getenv("OPENAI_BASE_URL") or "").strip() or DEFAULT_GATEWAY_URL
    ).rstrip("/")
    return api_key, base_url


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
        return image
    return converted if converted is not None else image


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

    if image.has_transparency_data:
        white_canvas = Image.new("RGB", image.size, (255, 255, 255))
        rgba_image = _convert_icc_to_srgb(
            image.convert("RGBA"), icc_profile, output_mode="RGBA"
        )
        white_canvas.paste(rgba_image, mask=rgba_image.split()[3])
        image = white_canvas
        actions.append("透明底转白底")
    else:
        image = _convert_icc_to_srgb(image, icc_profile, output_mode="RGB")
        if image.mode != "RGB":
            image = image.convert("RGB")

    return image, orig_size, actions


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


def preprocess_image(
    raw_bytes: bytes,
) -> tuple[bytes, dict[str, Any]]:
    image, (orig_width, orig_height), actions = _normalize_source_image(raw_bytes)
    processed_bytes, resized = _resize_and_encode_jpeg(
        image, max_edge_px=MAX_INPUT_EDGE_PX, quality=INPUT_JPEG_QUALITY
    )
    if resized:
        actions.append(f"高像素等比压缩至 {image.width}x{image.height}")
    if not actions:
        actions.append("标准 RGB 直传")

    report = {
        "orig_size": f"{orig_width}x{orig_height}",
        "processed_size": f"{image.width}x{image.height}",
        "actions": actions,
        "input_kb": round(len(processed_bytes) / 1024, 1),
    }
    return processed_bytes, report


def render_preview_image(raw_bytes: bytes) -> bytes:
    image, _, _ = _normalize_source_image(raw_bytes)
    preview_bytes, _ = _resize_and_encode_jpeg(
        image, max_edge_px=PREVIEW_MAX_EDGE_PX, quality=PREVIEW_JPEG_QUALITY
    )
    return preview_bytes


@router.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@router.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")


@router.get(HEALTHZ_PATH)
async def healthz() -> JSONResponse:
    return JSONResponse({"status": "ok"})


@router.get("/api/config")
async def get_config(
    ledger: Annotated[BalanceLedger, Depends(get_balance_ledger)],
    settings_store: Annotated[SettingsStore, Depends(get_settings_store)],
) -> JSONResponse:
    api_key, base_url = get_api_config()
    balance = ledger.get_status(api_key)
    global_defaults = settings_store.load()
    return JSONResponse(
        {
            "api_configured": bool(api_key),
            "gateway_url": base_url,
            "default_model": global_defaults.model,
            "default_quality": global_defaults.quality,
            "factory_defaults": FACTORY_DEFAULTS.model_dump(),
            "global_defaults": global_defaults.model_dump(),
            "models": MODELS,
            "presets": PRESETS,
            "balance": balance,
        }
    )


@router.put("/api/settings")
async def update_settings(
    body: AdvancedSettings,
    settings_store: Annotated[SettingsStore, Depends(get_settings_store)],
) -> JSONResponse:
    saved = settings_store.save(body)
    return JSONResponse({"global_defaults": saved.model_dump()})


@router.get("/api/balance")
async def get_balance(
    ledger: Annotated[BalanceLedger, Depends(get_balance_ledger)],
) -> JSONResponse:
    api_key, _ = get_api_config()
    return JSONResponse(ledger.get_status(api_key))


@router.post("/api/preview")
async def preview_source_image(
    file: Annotated[UploadFile, File()],
) -> Response:
    source_bytes = await file.read()
    if not source_bytes:
        raise HTTPException(status_code=400, detail="上传的图片为空")
    try:
        preview_bytes = await asyncio.to_thread(render_preview_image, source_bytes)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"原图预览解析失败: {exc}") from exc
    return Response(
        content=preview_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/generate")
async def generate_image(
    file: Annotated[UploadFile, File()],
    prompt: Annotated[str, Form()],
    image_store: Annotated[ProductImageStore, Depends(get_image_store)],
    ledger: Annotated[BalanceLedger, Depends(get_balance_ledger)],
    upstream_gate: Annotated[UpstreamGate, Depends(get_upstream_gate)],
    model: Annotated[ModelId, Form()] = "gpt-image-2.5-sunburst",
    quality: Annotated[str, Form()] = "medium",
    size: Annotated[str, Form()] = "auto",
    export_size: Annotated[str, Form()] = "1000x1000",
    export_format: Annotated[str, Form()] = "png",
) -> JSONResponse:
    api_key, base_url = get_api_config()
    if not api_key:
        raise HTTPException(
            status_code=500, detail="未在 .env 中检测到 API_KEY 或 OPENAI_API_KEY"
        )

    current_balance = ledger.get_status(api_key)
    if current_balance["disabled"]:
        return _balance_disabled_response(current_balance)

    raw_upload = await file.read()
    if not raw_upload:
        raise HTTPException(status_code=400, detail="上传的图片为空")

    started_at = time.time()
    try:
        processed_bytes, preprocess_report = preprocess_image(raw_upload)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"图片预处理失败: {exc}") from exc

    form_data: dict[str, str] = {
        "model": model,
        "prompt": prompt.strip(),
        "size": size,
        "quality": quality,
        "output_format": "png",
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "ProductStudio/1.0",
    }
    cf_aig_token = (os.getenv("CF_AIG_TOKEN") or "").strip()
    if cf_aig_token:
        headers["cf-aig-authorization"] = f"Bearer {cf_aig_token}"

    def _recheck_balance_before_dispatch() -> None:
        latest_balance = ledger.get_status(api_key)
        if latest_balance["disabled"]:
            raise _BalanceThresholdExceededError(latest_balance)

    item_id = uuid.uuid4().hex[:12]
    charged_outcome: _ChargedGenerationOutcome | None = None

    def _record_charge_before_slot_release(upstream_response: httpx.Response) -> None:
        nonlocal charged_outcome
        if upstream_response.status_code != 200:
            return
        body = upstream_response.json()
        data_items = body.get("data") or []
        b64_image = data_items[0].get("b64_json") if data_items else None
        if not b64_image:
            return
        usage_payload = body.get("usage") or {}
        cost_usd_val, cost_source_val = calculate_generation_cost(model, usage_payload)
        recorded_at = int(time.time())
        balance_after_charge = ledger.record_charge(
            api_key,
            item_id=item_id,
            model=model,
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
        async with httpx.AsyncClient(timeout=180.0) as client:
            response = await upstream_gate.execute(
                lambda: client.post(
                    f"{base_url}/images/edits",
                    headers=headers,
                    data=form_data,
                    files={"image": ("input.jpg", processed_bytes, "image/jpeg")},
                ),
                before_dispatch=_recheck_balance_before_dispatch,
                on_final_response=_record_charge_before_slot_release,
            )
    except _BalanceThresholdExceededError as exc:
        return _balance_disabled_response(exc.balance)
    except GateQueueTimeoutError as exc:
        return JSONResponse(
            status_code=429,
            content={
                "code": "UPSTREAM_QUEUE_TIMEOUT",
                "detail": str(exc),
            },
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    except httpx.TimeoutException as exc:
        raise HTTPException(status_code=504, detail="网关生成超时，请稍后重试") from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"请求网关失败: {exc}") from exc

    if response.status_code != 200:
        error_detail = response.text[:500]
        try:
            err_json = response.json()
            if isinstance(err_json, dict) and "error" in err_json:
                err_obj = err_json["error"]
                error_detail = (
                    err_obj.get("message", error_detail)
                    if isinstance(err_obj, dict)
                    else str(err_obj)
                )
        except ValueError:
            pass
        detail_text = f"API 返回错误 ({response.status_code}): {error_detail}"
        if response.status_code == 429:
            if is_insufficient_quota_response(response):
                return JSONResponse(
                    status_code=429,
                    content={"code": "INSUFFICIENT_QUOTA", "detail": detail_text},
                )
            retry_after = upstream_gate.retry_after_seconds_for(response)
            rate_limit_headers = (
                {"Retry-After": str(retry_after)} if retry_after is not None else None
            )
            return JSONResponse(
                status_code=429,
                content={"code": "UPSTREAM_RATE_LIMITED", "detail": detail_text},
                headers=rate_limit_headers,
            )
        raise HTTPException(
            status_code=response.status_code,
            detail=detail_text,
        )

    if charged_outcome is None:
        raise HTTPException(status_code=502, detail="API 未返回图片数据")

    raw_generated = base64.b64decode(charged_outcome.b64_image)
    final_bytes, ext, mime_type, final_dims = postprocess_product_image(
        raw_generated, export_size=export_size, export_format=export_format
    )

    elapsed = round(time.time() - started_at, 2)
    key_fingerprint = compute_key_fingerprint(api_key)
    meta = image_store.save_product_image(
        item_id=item_id,
        image_bytes=final_bytes,
        ext=ext,
        mime_type=mime_type,
        output_size=final_dims,
        orig_name=file.filename,
        model=model,
        quality=quality,
        elapsed=elapsed,
        usage=charged_outcome.usage,
        cost_usd=charged_outcome.cost_usd,
        cost_source=charged_outcome.cost_source,
        key_fingerprint=key_fingerprint,
        preprocess=preprocess_report,
        created_at=charged_outcome.created_at,
    )

    return JSONResponse({**meta, "balance": charged_outcome.balance})


@router.get("/api/outputs/{filename}")
async def get_output_file(
    filename: str,
    image_store: Annotated[ProductImageStore, Depends(get_image_store)],
) -> FileResponse:
    resolved = image_store.resolve_output_file(filename)
    if resolved is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(resolved.path, filename=resolved.export_filename)


@router.get("/api/history")
async def list_history(
    image_store: Annotated[ProductImageStore, Depends(get_image_store)],
    limit: int = 40,
) -> JSONResponse:
    return JSONResponse({"items": image_store.list_history(limit=limit)})


class ZipRequest(BaseModel):
    filenames: list[str]


@router.post("/api/download-zip")
async def download_zip(
    body: ZipRequest,
    image_store: Annotated[ProductImageStore, Depends(get_image_store)],
) -> StreamingResponse:
    if not body.filenames:
        raise HTTPException(status_code=400, detail="没有可打包的文件")

    zip_buffer = image_store.build_zip_export(body.filenames)
    if zip_buffer is None:
        raise HTTPException(status_code=404, detail="未找到对应的生成图片")

    stamp = time.strftime("%Y%m%d_%H%M%S")
    return StreamingResponse(
        zip_buffer,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="aliexpress_white_bg_{stamp}.zip"'
        },
    )


def create_app(
    *,
    output_dir: Path | None = None,
    image_store: ProductImageStore | None = None,
    ledger: BalanceLedger | None = None,
    settings_store: SettingsStore | None = None,
    upstream_gate: UpstreamGate | None = None,
    load_env: bool = True,
) -> FastAPI:
    if load_env:
        load_local_env()

    resolved_output_dir = resolve_output_dir(output_dir)
    resolved_image_store = (
        image_store
        if image_store is not None
        else ProductImageStore(resolved_output_dir)
    )
    resolved_ledger = (
        ledger
        if ledger is not None
        else BalanceLedger(resolved_output_dir, image_store=resolved_image_store)
    )
    resolved_settings_store = (
        settings_store
        if settings_store is not None
        else SettingsStore(resolved_output_dir)
    )
    resolved_upstream_gate = (
        upstream_gate
        if upstream_gate is not None
        else UpstreamGate(load_upstream_gate_config_from_env())
    )

    app = FastAPI(title="速卖通白底主图批量工作室")
    app.state.output_dir = resolved_output_dir
    app.state.image_store = resolved_image_store
    app.state.balance_ledger = resolved_ledger
    app.state.settings_store = resolved_settings_store
    app.state.upstream_gate = resolved_upstream_gate
    app.middleware("http")(basic_auth_middleware)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(router)
    return app
