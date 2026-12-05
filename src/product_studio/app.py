from __future__ import annotations

import asyncio
import base64
import binascii
import os
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, cast

from dotenv import load_dotenv
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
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
from pydantic import BaseModel, Field
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from product_studio.balance import BalanceLedger
from product_studio.catalog import (
    DEFAULT_MODEL_ID,
    ModelId,
    QualityLevel,
    list_public_models,
    list_public_presets,
)
from product_studio.generation import (
    GenerationError,
    GenerationRequest,
    GenerationSize,
    HttpxUpstreamImageTransport,
    ProductImageGenerator,
    RefinementGuard,
    RefinementRequest,
    UpstreamImageTransport,
    load_gateway_config_from_env,
)
from product_studio.image_codec import render_source_preview
from product_studio.settings import (
    FACTORY_DEFAULTS,
    AdvancedSettings,
    ExportFormat,
    ExportSize,
    SettingsStore,
)
from product_studio.storage import ProductImageStore
from product_studio.upstream_gate import (
    UpstreamGate,
    load_upstream_gate_config_from_env,
)

PACKAGE_DIR = Path(__file__).resolve().parent
STATIC_DIR = PACKAGE_DIR / "static"
HEALTHZ_PATH = "/healthz"
MAX_SOURCE_IMAGE_BYTES = 50 * 1024 * 1024
MULTIPART_OVERHEAD_BYTES = 256 * 1024
SOURCE_IMAGE_READ_CHUNK_BYTES = 1024 * 1024
SOURCE_IMAGE_LIMIT_DETAIL = "上传的图片不能超过 50 MB"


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


def get_image_store(request: Request) -> ProductImageStore:
    return cast(ProductImageStore, request.app.state.image_store)


def get_balance_ledger(request: Request) -> BalanceLedger:
    return cast(BalanceLedger, request.app.state.balance_ledger)


def get_settings_store(request: Request) -> SettingsStore:
    return cast(SettingsStore, request.app.state.settings_store)


def get_upstream_gate(request: Request) -> UpstreamGate:
    return cast(UpstreamGate, request.app.state.upstream_gate)


def get_upstream_transport(request: Request) -> UpstreamImageTransport:
    return cast(UpstreamImageTransport, request.app.state.upstream_transport)


def get_refinement_guard(request: Request) -> RefinementGuard:
    return cast(RefinementGuard, request.app.state.refinement_guard)


def get_product_image_generator(
    image_store: Annotated[ProductImageStore, Depends(get_image_store)],
    ledger: Annotated[BalanceLedger, Depends(get_balance_ledger)],
    upstream_gate: Annotated[UpstreamGate, Depends(get_upstream_gate)],
    upstream_transport: Annotated[
        UpstreamImageTransport, Depends(get_upstream_transport)
    ],
    refinement_guard: Annotated[RefinementGuard, Depends(get_refinement_guard)],
) -> ProductImageGenerator:
    return ProductImageGenerator(
        image_store=image_store,
        ledger=ledger,
        upstream_gate=upstream_gate,
        upstream_transport=upstream_transport,
        refinement_guard=refinement_guard,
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
def get_config(
    ledger: Annotated[BalanceLedger, Depends(get_balance_ledger)],
    settings_store: Annotated[SettingsStore, Depends(get_settings_store)],
) -> JSONResponse:
    gateway_config = load_gateway_config_from_env()
    balance = ledger.get_status(gateway_config.api_key)
    global_defaults = settings_store.load()
    return JSONResponse(
        {
            "api_configured": bool(gateway_config.api_key),
            "gateway_url": gateway_config.base_url,
            "default_model": global_defaults.model,
            "default_quality": global_defaults.quality,
            "factory_defaults": FACTORY_DEFAULTS.model_dump(),
            "global_defaults": global_defaults.model_dump(),
            "models": list_public_models(),
            "presets": list_public_presets(),
            "balance": balance,
        }
    )


@router.put("/api/settings")
def update_settings(
    body: AdvancedSettings,
    settings_store: Annotated[SettingsStore, Depends(get_settings_store)],
) -> JSONResponse:
    saved = settings_store.save(body)
    return JSONResponse({"global_defaults": saved.model_dump()})


@router.get("/api/balance")
def get_balance(
    ledger: Annotated[BalanceLedger, Depends(get_balance_ledger)],
) -> JSONResponse:
    gateway_config = load_gateway_config_from_env()
    return JSONResponse(ledger.get_status(gateway_config.api_key))


class _SourceImageBodyLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"].removeprefix(scope.get("root_path", ""))
            not in {"/api/preview", "/api/generate"}
        ):
            await self.app(scope, receive, send)
            return

        body_limit = MAX_SOURCE_IMAGE_BYTES + MULTIPART_OVERHEAD_BYTES
        try:
            declared_bytes = int(Headers(scope=scope).get("content-length", ""))
        except ValueError:
            declared_bytes = 0
        if declared_bytes > body_limit:
            response = JSONResponse(
                {"detail": SOURCE_IMAGE_LIMIT_DETAIL}, status_code=413
            )
            await response(scope, receive, send)
            return

        received_bytes = 0

        async def limited_receive() -> Message:
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > body_limit:
                    raise HTTPException(
                        status_code=413, detail=SOURCE_IMAGE_LIMIT_DETAIL
                    )
            return message

        await self.app(scope, limited_receive, send)


async def _read_source_image(file: UploadFile) -> bytes:
    source = bytearray()
    while chunk := await file.read(SOURCE_IMAGE_READ_CHUNK_BYTES):
        if len(source) + len(chunk) > MAX_SOURCE_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail=SOURCE_IMAGE_LIMIT_DETAIL)
        source.extend(chunk)
    return bytes(source)


@router.post("/api/preview")
async def preview_source_image(
    file: Annotated[UploadFile, File()],
) -> Response:
    source_image_bytes = await _read_source_image(file)
    if not source_image_bytes:
        raise HTTPException(status_code=400, detail="上传的图片为空")
    try:
        preview_bytes = await asyncio.to_thread(
            render_source_preview, source_image_bytes
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"原图预览解析失败: {exc}") from exc
    return Response(
        content=preview_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/generate")
async def generate_image(
    request: Request,
    file: Annotated[UploadFile, File()],
    prompt: Annotated[str, Form()],
    generator: Annotated[ProductImageGenerator, Depends(get_product_image_generator)],
    model: Annotated[ModelId, Form()] = DEFAULT_MODEL_ID,
    quality: Annotated[QualityLevel, Form()] = "medium",
    size: Annotated[GenerationSize, Form()] = "auto",
    export_size: Annotated[ExportSize, Form()] = "1000x1000",
    export_format: Annotated[ExportFormat, Form()] = "png",
) -> JSONResponse:
    if size == "auto" and (await request.form()).get("size") == "":
        raise HTTPException(status_code=422, detail="生成尺寸不能为空")
    source_image_bytes = await _read_source_image(file)
    try:
        outcome = await generator.generate(
            GenerationRequest(
                source_bytes=source_image_bytes,
                source_filename=file.filename,
                prompt=prompt,
                model=model,
                quality=quality,
                size=size,
                export_size=export_size,
                export_format=export_format,
            )
        )
    except GenerationError as exc:
        return generation_error_response(exc)
    payload = outcome.to_response_payload()
    payload["created_at"] = int(payload["created_at"])
    return JSONResponse(payload)


def generation_error_response(exc: GenerationError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content=exc.to_response_body(),
        headers=exc.headers,
    )


class RefineBody(BaseModel):
    parent_id: str | None = None
    edit_instruction: str = ""
    model: ModelId | None = None
    quality: QualityLevel | None = None


@router.post("/api/refine")
async def refine_image(
    body: RefineBody,
    generator: Annotated[ProductImageGenerator, Depends(get_product_image_generator)],
) -> JSONResponse:
    try:
        outcome = await generator.refine(
            RefinementRequest(
                parent_id=body.parent_id,
                edit_instruction=body.edit_instruction,
                model=body.model,
                quality=body.quality,
            )
        )
    except GenerationError as exc:
        return generation_error_response(exc)
    return JSONResponse(outcome.to_response_payload())


@router.get("/api/outputs/{filename}")
def get_output_file(
    filename: str,
    image_store: Annotated[ProductImageStore, Depends(get_image_store)],
) -> FileResponse:
    resolved = image_store.resolve_product_image(filename)
    if resolved is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(resolved.path, filename=resolved.export_filename)


@router.get("/api/history")
async def list_history(
    image_store: Annotated[ProductImageStore, Depends(get_image_store)],
    limit: Annotated[int, Query(ge=1, le=200)] = 40,
) -> JSONResponse:
    items = await asyncio.to_thread(image_store.list_history, limit)
    return JSONResponse({"items": items})


@router.get("/api/sources/{filename}")
def get_source_image(
    filename: str,
    image_store: Annotated[ProductImageStore, Depends(get_image_store)],
) -> FileResponse:
    source_path = image_store.resolve_source_image(filename)
    if source_path is None:
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(source_path, media_type="image/jpeg")


class ZipRequest(BaseModel):
    filenames: list[str] = Field(max_length=200)


@router.post("/api/download-zip")
async def download_zip(
    body: ZipRequest,
    image_store: Annotated[ProductImageStore, Depends(get_image_store)],
) -> StreamingResponse:
    if not body.filenames:
        raise HTTPException(status_code=400, detail="没有可打包的文件")

    zip_buffer = await asyncio.to_thread(image_store.build_zip_export, body.filenames)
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
    upstream_transport: UpstreamImageTransport | None = None,
    load_env: bool = True,
) -> FastAPI:
    if load_env:
        load_local_env()

    resolved_output_dir = (
        image_store.output_dir
        if output_dir is None and image_store is not None
        else resolve_output_dir(output_dir)
    )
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
    resolved_upstream_transport: UpstreamImageTransport = (
        upstream_transport
        if upstream_transport is not None
        else HttpxUpstreamImageTransport()
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            close_transport = cast(
                Callable[[], Awaitable[None]] | None,
                getattr(resolved_upstream_transport, "aclose", None),
            )
            if close_transport is not None:
                await close_transport()

    app = FastAPI(title="速卖通白底主图批量工作室", lifespan=lifespan)
    app.state.output_dir = resolved_output_dir
    app.state.image_store = resolved_image_store
    app.state.balance_ledger = resolved_ledger
    app.state.settings_store = resolved_settings_store
    app.state.upstream_gate = resolved_upstream_gate
    app.state.upstream_transport = resolved_upstream_transport
    app.state.refinement_guard = RefinementGuard()
    app.add_middleware(_SourceImageBodyLimitMiddleware)
    app.middleware("http")(basic_auth_middleware)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(router)
    return app
