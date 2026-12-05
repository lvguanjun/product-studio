from __future__ import annotations

import asyncio
import base64
import io
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import ClientFactory, FakeUpstreamTransport
from fastapi.testclient import TestClient
from PIL import Image

from product_studio import image_codec
from product_studio.balance import BalanceConfig, BalanceLedger
from product_studio.generation import (
    UPSTREAM_TIMEOUT_SECONDS,
    ApiNotConfiguredError,
    BalanceThresholdExceededError,
    GatewayConfig,
    GenerationOutcome,
    GenerationRequest,
    HttpxUpstreamImageTransport,
    InsufficientQuotaError,
    InvalidSourceImageError,
    ProductImageGenerator,
    UpstreamEditImage,
    UpstreamGatewayError,
    UpstreamImageEditRequest,
    UpstreamImageEditResponse,
    UpstreamQueueTimeoutError,
    UpstreamRateLimitedError,
    UpstreamRequestTimeoutError,
    UpstreamTimeoutError,
    UpstreamTransportError,
)
from product_studio.image_codec import EncodedProductImage, PreprocessReport
from product_studio.settings import ExportFormat, ExportSize
from product_studio.storage import ProductImageStore
from product_studio.upstream_gate import UpstreamGate, UpstreamGateConfig


def _encode_png(
    size: tuple[int, int] = (64, 64), color: tuple[int, int, int] = (200, 40, 40)
) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.anyio
async def test_generator_runs_full_product_image_pipeline_and_persists_output(
    tmp_path: Path,
) -> None:
    fixed_now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    image_store = ProductImageStore(tmp_path)
    ledger = BalanceLedger(
        tmp_path,
        image_store=image_store,
        config_loader=lambda: BalanceConfig(monthly_budget_usd=25.0),
        now_fn=lambda: fixed_now,
    )
    gate = UpstreamGate(
        UpstreamGateConfig(max_concurrency=2, ipm_limit=0, max_retries=0)
    )
    output_png = _encode_png((64, 64), (255, 255, 255))
    usage: dict[str, Any] = {
        "input_tokens": 1067,
        "input_tokens_details": {"image_tokens": 928, "text_tokens": 139},
        "output_tokens": 439,
        "output_tokens_details": {"image_tokens": 439, "text_tokens": 0},
        "total_tokens": 1506,
    }
    transport = FakeUpstreamTransport()
    upstream_response = transport.set_image_response(output_png, usage=usage)

    def respond_to_edit(
        _request: UpstreamImageEditRequest,
    ) -> UpstreamImageEditResponse:
        assert not (tmp_path / ".sources").exists()
        return upstream_response

    transport.set_handler(respond_to_edit)
    generator = ProductImageGenerator(
        image_store=image_store,
        ledger=ledger,
        upstream_gate=gate,
        upstream_transport=transport,
        config_loader=lambda: GatewayConfig(
            api_key="sk-test-key",
            base_url="https://gateway.example/v1",
            cf_aig_token="cf-token-123",
        ),
    )

    result = await generator.generate(
        GenerationRequest(
            source_bytes=_encode_png((100, 80), (20, 40, 60)),
            source_filename="SKU-01.png",
            prompt="  pure white background  ",
            model="gpt-image-2.5-sunburst",
            quality="medium",
            size="auto",
            export_size="800x800",
            export_format="png",
        )
    )

    assert len(transport.requests) == 1
    sent = transport.requests[0]
    assert sent.endpoint_url == "https://gateway.example/v1/images/edits"
    assert sent.prompt == "pure white background"
    assert sent.model == "gpt-image-2.5-sunburst"
    assert sent.quality == "medium"
    assert sent.size == "auto"
    assert sent.output_format == "png"
    assert sent.build_headers()["Authorization"] == "Bearer sk-test-key"
    assert sent.build_headers()["cf-aig-authorization"] == "Bearer cf-token-123"

    payload = result.to_response_payload()
    assert payload["export_filename"] == "SKU-01_white.png"
    assert payload["output_size"] == "800x800"
    assert payload["cost_usd"] == pytest.approx(0.021289, abs=1e-6)
    assert payload["cost_source"] == "usage"
    assert payload["balance"]["used_usd"] == pytest.approx(0.021289, abs=1e-6)
    assert (tmp_path / payload["filename"]).is_file()
    persisted = json.loads(
        (tmp_path / f"{payload['id']}.json").read_text(encoding="utf-8")
    )
    assert persisted["export_filename"] == "SKU-01_white.png"
    assert payload["prompt"] == persisted["prompt"] == sent.prompt
    assert payload["source_id"] == persisted["source_id"]
    source_path = tmp_path / ".sources" / f"{persisted['source_id']}.jpg"
    assert len(sent.images) == 1
    assert source_path.read_bytes() == sent.images[0].image_bytes


@pytest.mark.anyio
async def test_cancelled_generation_does_not_persist_a_source_image(
    tmp_path: Path,
) -> None:
    dispatched = asyncio.Event()

    async def wait_for_upstream(
        _request: UpstreamImageEditRequest,
    ) -> UpstreamImageEditResponse:
        dispatched.set()
        await asyncio.Future()
        raise AssertionError("Expected the generation to be cancelled")

    image_store = ProductImageStore(tmp_path)
    generator = ProductImageGenerator(
        image_store=image_store,
        ledger=BalanceLedger(
            tmp_path, config_loader=lambda: BalanceConfig(monthly_budget_usd=25.0)
        ),
        upstream_gate=UpstreamGate(UpstreamGateConfig(max_concurrency=1, ipm_limit=0)),
        upstream_transport=FakeUpstreamTransport([wait_for_upstream]),
        config_loader=lambda: GatewayConfig(api_key="sk-test"),
    )
    task = asyncio.create_task(generator.generate(_make_request()))
    try:
        await asyncio.wait_for(dispatched.wait(), timeout=3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert not (tmp_path / ".sources").exists()
    assert image_store.list_history() == []


class _FakeClock:
    def __init__(self, initial: float = 0.0) -> None:
        self.now = initial
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _make_request(
    *,
    source_bytes: bytes | None = None,
    source_filename: str = "item.png",
) -> GenerationRequest:
    return GenerationRequest(
        source_bytes=(
            _encode_png((64, 64), (30, 50, 70))
            if source_bytes is None
            else source_bytes
        ),
        source_filename=source_filename,
        prompt="white background",
        model="gpt-image-2.5-sunburst",
        quality="medium",
        size="auto",
        export_size="1000x1000",
        export_format="png",
    )


@pytest.mark.anyio
async def test_generator_rejects_missing_api_key_before_transport(
    tmp_path: Path,
) -> None:
    transport = FakeUpstreamTransport()
    generator = ProductImageGenerator(
        image_store=ProductImageStore(tmp_path),
        ledger=BalanceLedger(tmp_path),
        upstream_gate=UpstreamGate(UpstreamGateConfig(max_concurrency=1, ipm_limit=0)),
        upstream_transport=transport,
        config_loader=lambda: GatewayConfig(api_key=""),
    )

    with pytest.raises(ApiNotConfiguredError) as exc_info:
        await generator.generate(_make_request())

    assert exc_info.value.status_code == 500
    assert transport.requests == []


@pytest.mark.anyio
async def test_generator_rejects_empty_and_corrupt_source_images(
    tmp_path: Path,
) -> None:
    transport = FakeUpstreamTransport()
    generator = ProductImageGenerator(
        image_store=ProductImageStore(tmp_path),
        ledger=BalanceLedger(
            tmp_path, config_loader=lambda: BalanceConfig(monthly_budget_usd=25.0)
        ),
        upstream_gate=UpstreamGate(UpstreamGateConfig(max_concurrency=1, ipm_limit=0)),
        upstream_transport=transport,
        config_loader=lambda: GatewayConfig(api_key="sk-test"),
    )

    with pytest.raises(InvalidSourceImageError) as empty_exc:
        await generator.generate(_make_request(source_bytes=b""))
    assert empty_exc.value.status_code == 400

    with pytest.raises(InvalidSourceImageError) as corrupt_exc:
        await generator.generate(_make_request(source_bytes=b"not-an-image"))
    assert corrupt_exc.value.status_code == 400
    assert transport.requests == []
    assert not (tmp_path / ".sources").exists()


@pytest.mark.anyio
async def test_generator_enforces_balance_precheck_and_under_slot_recheck(
    tmp_path: Path,
) -> None:
    transport = FakeUpstreamTransport()
    disabled_generator = ProductImageGenerator(
        image_store=ProductImageStore(tmp_path),
        ledger=BalanceLedger(
            tmp_path,
            config_loader=lambda: BalanceConfig(
                monthly_budget_usd=25.0,
                disable_threshold_usd=1.0,
                used_offset_usd=24.2,
            ),
        ),
        upstream_gate=UpstreamGate(UpstreamGateConfig(max_concurrency=1, ipm_limit=0)),
        upstream_transport=transport,
        config_loader=lambda: GatewayConfig(api_key="sk-test"),
    )

    with pytest.raises(BalanceThresholdExceededError) as pre_exc:
        await disabled_generator.generate(_make_request())
    assert pre_exc.value.status_code == 402
    assert pre_exc.value.code == "BALANCE_BELOW_THRESHOLD"
    assert transport.requests == []

    checks = 0

    def flip_below_threshold() -> BalanceConfig:
        nonlocal checks
        checks += 1
        return BalanceConfig(
            monthly_budget_usd=25.0,
            disable_threshold_usd=1.0,
            used_offset_usd=0.0 if checks == 1 else 24.5,
        )

    recheck_generator = ProductImageGenerator(
        image_store=ProductImageStore(tmp_path),
        ledger=BalanceLedger(tmp_path, config_loader=flip_below_threshold),
        upstream_gate=UpstreamGate(UpstreamGateConfig(max_concurrency=1, ipm_limit=0)),
        upstream_transport=transport,
        config_loader=lambda: GatewayConfig(api_key="sk-test"),
    )

    with pytest.raises(BalanceThresholdExceededError) as recheck_exc:
        await recheck_generator.generate(_make_request())
    assert recheck_exc.value.status_code == 402
    assert checks == 2
    assert transport.requests == []
    assert not (tmp_path / ".sources").exists()


@pytest.mark.anyio
async def test_generator_records_charge_before_releasing_gate_slot(
    tmp_path: Path,
) -> None:
    fixed_now = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    output_png_b64 = base64.b64encode(_encode_png((32, 32), (255, 255, 255))).decode(
        "ascii"
    )
    success_resp = UpstreamImageEditResponse(
        status_code=200,
        payload={"data": [{"b64_json": output_png_b64}], "usage": {}},
    )

    async def blocking_first(
        _request: UpstreamImageEditRequest,
    ) -> UpstreamImageEditResponse:
        first_started.set()
        await release_first.wait()
        return success_resp

    transport = FakeUpstreamTransport([blocking_first, success_resp])
    ledger = BalanceLedger(
        tmp_path,
        config_loader=lambda: BalanceConfig(
            monthly_budget_usd=1.02,
            warn_threshold_usd=1.02,
            disable_threshold_usd=1.0,
        ),
        now_fn=lambda: fixed_now,
    )
    generator = ProductImageGenerator(
        image_store=ProductImageStore(tmp_path),
        ledger=ledger,
        upstream_gate=UpstreamGate(
            UpstreamGateConfig(max_concurrency=1, ipm_limit=0, max_retries=0)
        ),
        upstream_transport=transport,
        config_loader=lambda: GatewayConfig(api_key="sk-serial-key"),
    )

    first_task = asyncio.create_task(generator.generate(_make_request()))
    await first_started.wait()
    second_task = asyncio.create_task(generator.generate(_make_request()))
    await asyncio.sleep(0.05)
    release_first.set()

    first_result = await first_task
    assert first_result.balance["disabled"] is True

    with pytest.raises(BalanceThresholdExceededError):
        await second_task

    assert transport.call_count == 1


@pytest.mark.anyio
async def test_generator_classifies_upstream_errors_and_retries_429(
    tmp_path: Path,
) -> None:
    clock = _FakeClock(initial=10.0)
    output_png_b64 = base64.b64encode(_encode_png((32, 32), (255, 255, 255))).decode(
        "ascii"
    )
    ledger = BalanceLedger(
        tmp_path,
        config_loader=lambda: BalanceConfig(monthly_budget_usd=25.0),
    )
    image_store = ProductImageStore(tmp_path)

    def build_generator(
        outcomes: list[UpstreamImageEditResponse | Exception],
        *,
        gate_config: UpstreamGateConfig | None = None,
    ) -> tuple[ProductImageGenerator, FakeUpstreamTransport]:
        transport = FakeUpstreamTransport(outcomes)
        gate = UpstreamGate(
            gate_config
            or UpstreamGateConfig(max_concurrency=2, ipm_limit=0, max_retries=1),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
        )
        return (
            ProductImageGenerator(
                image_store=image_store,
                ledger=ledger,
                upstream_gate=gate,
                upstream_transport=transport,
                config_loader=lambda: GatewayConfig(api_key="sk-errors"),
            ),
            transport,
        )

    rate_limit_resp = UpstreamImageEditResponse(
        status_code=429,
        headers={"Retry-After": "7"},
        payload={"error": {"message": "Slow down", "code": "rate_limit_exceeded"}},
    )
    rate_gen, rate_transport = build_generator([rate_limit_resp, rate_limit_resp])
    with pytest.raises(UpstreamRateLimitedError) as rl_exc:
        await rate_gen.generate(_make_request())
    assert rl_exc.value.status_code == 429
    assert rl_exc.value.code == "UPSTREAM_RATE_LIMITED"
    assert rl_exc.value.headers == {"Retry-After": "7"}
    assert len(rate_transport.requests) == 2

    quota_resp = UpstreamImageEditResponse(
        status_code=429,
        headers={"Retry-After": "15"},
        payload={"error": {"message": "No credits", "code": "insufficient_quota"}},
    )
    quota_gen, quota_transport = build_generator([quota_resp])
    with pytest.raises(InsufficientQuotaError) as quota_exc:
        await quota_gen.generate(_make_request())
    assert quota_exc.value.status_code == 429
    assert quota_exc.value.code == "INSUFFICIENT_QUOTA"
    assert quota_exc.value.headers is None
    assert len(quota_transport.requests) == 1
    assert not (tmp_path / ".sources").exists()

    queue_gen, _ = build_generator(
        [
            UpstreamImageEditResponse(
                status_code=200, payload={"data": [{"b64_json": output_png_b64}]}
            )
        ],
        gate_config=UpstreamGateConfig(
            max_concurrency=1, ipm_limit=1, max_retries=0, queue_timeout_seconds=5.0
        ),
    )
    await queue_gen.generate(_make_request())
    with pytest.raises(UpstreamQueueTimeoutError) as qt_exc:
        await queue_gen.generate(_make_request())
    assert qt_exc.value.status_code == 429
    assert qt_exc.value.code == "UPSTREAM_QUEUE_TIMEOUT"
    assert qt_exc.value.headers == {"Retry-After": "60"}

    timeout_gen, _ = build_generator([UpstreamTimeoutError("read timed out")])
    with pytest.raises(UpstreamRequestTimeoutError) as to_exc:
        await timeout_gen.generate(_make_request())
    assert to_exc.value.status_code == 504

    conn_gen, _ = build_generator([RuntimeError("connection reset")])
    with pytest.raises(UpstreamGatewayError) as conn_exc:
        await conn_gen.generate(_make_request())
    assert conn_exc.value.status_code == 502

    empty_data_gen, _ = build_generator(
        [UpstreamImageEditResponse(status_code=200, payload={"data": []})]
    )
    with pytest.raises(UpstreamGatewayError) as empty_data_exc:
        await empty_data_gen.generate(_make_request())
    assert empty_data_exc.value.status_code == 502

    server_err_gen, _ = build_generator(
        [
            UpstreamImageEditResponse(
                status_code=500,
                payload={"error": {"message": "Upstream internal error"}},
            )
        ]
    )
    with pytest.raises(UpstreamGatewayError) as server_exc:
        await server_err_gen.generate(_make_request())
    assert server_exc.value.status_code == 500
    assert "Upstream internal error" in server_exc.value.detail


@pytest.mark.anyio
async def test_generator_offloads_preprocess_and_postprocess_to_worker_threads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    output_png = _encode_png((64, 64), (255, 255, 255))
    event_loop_thread_id = threading.get_ident()
    observed_threads: dict[str, int] = {}
    real_preprocess = image_codec.preprocess_source_image
    real_postprocess = image_codec.postprocess_product_image

    def tracked_preprocess(raw_bytes: bytes) -> tuple[bytes, PreprocessReport]:
        observed_threads["preprocess"] = threading.get_ident()
        return real_preprocess(raw_bytes)

    def tracked_postprocess(
        raw_bytes: bytes,
        export_size: ExportSize = "native",
        export_format: ExportFormat = "png",
    ) -> EncodedProductImage:
        observed_threads["postprocess"] = threading.get_ident()
        return real_postprocess(
            raw_bytes, export_size=export_size, export_format=export_format
        )

    monkeypatch.setattr(
        "product_studio.generation.preprocess_source_image", tracked_preprocess
    )
    monkeypatch.setattr(
        "product_studio.generation.postprocess_product_image", tracked_postprocess
    )

    transport = FakeUpstreamTransport()
    transport.set_image_response(output_png)
    generator = ProductImageGenerator(
        image_store=ProductImageStore(tmp_path),
        ledger=BalanceLedger(
            tmp_path, config_loader=lambda: BalanceConfig(monthly_budget_usd=25.0)
        ),
        upstream_gate=UpstreamGate(UpstreamGateConfig(max_concurrency=1, ipm_limit=0)),
        upstream_transport=transport,
        config_loader=lambda: GatewayConfig(api_key="sk-threads"),
    )

    outcome = await generator.generate(_make_request())
    assert isinstance(outcome, GenerationOutcome)
    assert observed_threads["preprocess"] != event_loop_thread_id
    assert observed_threads["postprocess"] != event_loop_thread_id


@pytest.fixture
def upstream_edit_request() -> UpstreamImageEditRequest:
    return UpstreamImageEditRequest(
        base_url="https://gateway.example/v1",
        api_key="sk-test",
        model="gpt-image-2.5-sunburst",
        prompt="white background",
        size="auto",
        quality="medium",
        output_format="png",
        images=(UpstreamEditImage(b"source", "input.png", "image/png"),),
    )


@pytest.fixture
def http_clients(monkeypatch: pytest.MonkeyPatch) -> list[httpx.AsyncClient]:
    clients: list[httpx.AsyncClient] = []
    original_client = httpx.AsyncClient

    def make_http_client(**kwargs: Any) -> httpx.AsyncClient:
        client = original_client(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", make_http_client)
    return clients


@pytest.mark.anyio
async def test_httpx_transport_reuses_client_until_closed(
    http_clients: list[httpx.AsyncClient],
    upstream_edit_request: UpstreamImageEditRequest,
) -> None:
    transport = HttpxUpstreamImageTransport(
        http_transport=httpx.MockTransport(lambda _: httpx.Response(200))
    )
    assert http_clients == []
    assert (await transport.edit_image(upstream_edit_request)).status_code == 200
    assert (await transport.edit_image(upstream_edit_request)).status_code == 200
    assert len(http_clients) == 1
    assert not http_clients[0].is_closed

    await transport.aclose()
    await transport.aclose()
    assert http_clients[0].is_closed

    assert (await transport.edit_image(upstream_edit_request)).status_code == 200
    assert len(http_clients) == 2
    await transport.aclose()


@pytest.mark.anyio
async def test_httpx_transport_does_not_replay_upstream_cookies(
    upstream_edit_request: UpstreamImageEditRequest,
) -> None:
    received_headers: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        received_headers.append(
            (request.headers["Authorization"], request.headers.get("Cookie"))
        )
        return httpx.Response(200, headers={"Set-Cookie": "session=test; Path=/"})

    transport = HttpxUpstreamImageTransport(http_transport=httpx.MockTransport(handler))
    alternate_request = replace(
        upstream_edit_request, api_key=f"{upstream_edit_request.api_key}-alternate"
    )
    try:
        await transport.edit_image(upstream_edit_request)
        await transport.edit_image(upstream_edit_request)
        await transport.edit_image(alternate_request)
    finally:
        await transport.aclose()

    original_auth = f"Bearer {upstream_edit_request.api_key}"
    assert received_headers == [
        (original_auth, None),
        (original_auth, None),
        (f"Bearer {alternate_request.api_key}", None),
    ]


@pytest.mark.anyio
async def test_httpx_transport_reuses_separate_clients_on_overlapping_loops(
    http_clients: list[httpx.AsyncClient],
    upstream_edit_request: UpstreamImageEditRequest,
) -> None:
    main_loop = asyncio.get_running_loop()
    worker_ready: asyncio.Future[asyncio.AbstractEventLoop] = main_loop.create_future()
    release_worker = threading.Event()
    close_loops: list[asyncio.AbstractEventLoop] = []

    class LoopTrackingMockTransport(httpx.MockTransport):
        async def aclose(self) -> None:
            close_loops.append(asyncio.get_running_loop())

    transport = HttpxUpstreamImageTransport(
        http_transport=LoopTrackingMockTransport(lambda _: httpx.Response(200))
    )

    async def edit_on_worker_loop() -> None:
        assert (await transport.edit_image(upstream_edit_request)).status_code == 200
        assert (await transport.edit_image(upstream_edit_request)).status_code == 200
        main_loop.call_soon_threadsafe(
            worker_ready.set_result, asyncio.get_running_loop()
        )
        await asyncio.to_thread(release_worker.wait)

    assert (await transport.edit_image(upstream_edit_request)).status_code == 200
    worker = asyncio.create_task(
        asyncio.to_thread(lambda: asyncio.run(edit_on_worker_loop()))
    )
    try:
        worker_loop = await asyncio.wait_for(asyncio.shield(worker_ready), timeout=5)
        assert (await transport.edit_image(upstream_edit_request)).status_code == 200
        assert len(http_clients) == 2
        assert all(not client.is_closed for client in http_clients)

        await transport.aclose()
        assert all(client.is_closed for client in http_clients)
        assert len(close_loops) == 2
        assert set(close_loops) == {main_loop, worker_loop}
    finally:
        release_worker.set()
        await worker
        await transport.aclose()


def test_httpx_transport_replaces_client_when_its_loop_has_closed(
    http_clients: list[httpx.AsyncClient],
    upstream_edit_request: UpstreamImageEditRequest,
) -> None:
    previous_loop = asyncio.new_event_loop()

    class LoopBoundMockTransport(httpx.MockTransport):
        async def aclose(self) -> None:
            if len(http_clients) == 1:
                previous_loop.call_soon(lambda: None)

    transport = HttpxUpstreamImageTransport(
        http_transport=LoopBoundMockTransport(lambda _: httpx.Response(200))
    )
    try:
        response = previous_loop.run_until_complete(
            transport.edit_image(upstream_edit_request)
        )
        assert response.status_code == 200
    finally:
        previous_loop.close()

    async def edit_on_new_loop() -> None:
        assert (await transport.edit_image(upstream_edit_request)).status_code == 200
        assert len(http_clients) == 2
        assert http_clients[0].is_closed
        assert not http_clients[1].is_closed
        await transport.aclose()
        assert http_clients[1].is_closed

    asyncio.run(edit_on_new_loop())


@pytest.mark.anyio
async def test_httpx_transport_uses_180s_timeout_and_wraps_timeout_errors() -> None:
    transport = HttpxUpstreamImageTransport()
    assert transport.timeout_seconds == UPSTREAM_TIMEOUT_SECONDS == 180.0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    mock_transport = httpx.MockTransport(timeout_handler)
    custom = HttpxUpstreamImageTransport(
        timeout_seconds=180.0,
        http_transport=mock_transport,
    )
    with pytest.raises(UpstreamTimeoutError):
        await custom.edit_image(
            UpstreamImageEditRequest(
                base_url="https://api.openai.com/v1",
                api_key="sk-test",
                model="gpt-image-2.5-sunburst",
                prompt="white background",
                size="auto",
                quality="medium",
                output_format="png",
                images=(UpstreamEditImage(_encode_png(), "input.png", "image/png"),),
            )
        )
    await custom.aclose()


@pytest.mark.anyio
async def test_httpx_transport_wraps_connection_errors(
    upstream_edit_request: UpstreamImageEditRequest,
) -> None:
    def connect_failure(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection failed", request=request)

    transport = HttpxUpstreamImageTransport(
        http_transport=httpx.MockTransport(connect_failure)
    )
    try:
        with pytest.raises(UpstreamTransportError, match="connection failed"):
            await transport.edit_image(upstream_edit_request)
    finally:
        await transport.aclose()

    captured: dict[str, Any] = {}

    def ok_handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["cf"] = request.headers.get("cf-aig-authorization")
        return httpx.Response(
            200,
            headers={"x-request-id": "req-123"},
            json={"data": [{"b64_json": "AAAA"}]},
        )

    ok_transport = HttpxUpstreamImageTransport(
        http_transport=httpx.MockTransport(ok_handler)
    )
    aig_header_value = "aig-gateway-value"
    ok_response = await ok_transport.edit_image(
        UpstreamImageEditRequest(
            base_url="https://gateway.example/v1/",
            api_key="sk-test",
            cf_aig_token=aig_header_value,
            model="gpt-image-2.5-sunburst",
            prompt="white background",
            size="auto",
            quality="medium",
            output_format="png",
            images=(UpstreamEditImage(_encode_png(), "input.png", "image/png"),),
        )
    )
    assert captured["url"] == "https://gateway.example/v1/images/edits"
    assert captured["auth"] == "Bearer sk-test"
    assert captured["cf"] == f"Bearer {aig_header_value}"
    assert ok_response.status_code == 200
    assert ok_response.headers["x-request-id"] == "req-123"
    assert ok_response.json() == {"data": [{"b64_json": "AAAA"}]}
    await ok_transport.aclose()


@pytest.mark.parametrize(
    ("with_source", "expected"),
    [
        (False, [("image", "parent.png", "image/png", b"parent")]),
        (
            True,
            [
                ("image[]", "parent.png", "image/png", b"parent"),
                ("image[]", "source.jpg", "image/jpeg", b"source"),
            ],
        ),
    ],
)
@pytest.mark.anyio
async def test_httpx_transport_sends_ordered_image_parts(
    with_source: bool, expected: list[tuple[str, str, str, bytes]]
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        content_type = request.headers["Content-Type"].encode()
        multipart = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + content_type + b"\r\n\r\n" + request.content
        )
        assert [
            (
                part.get_param("name", header="Content-Disposition"),
                part.get_filename(),
                part.get_content_type(),
                part.get_payload(decode=True),
            )
            for part in multipart.iter_parts()
            if part.get_filename() is not None
        ] == expected
        return httpx.Response(200, json={})

    transport = HttpxUpstreamImageTransport(http_transport=httpx.MockTransport(handler))
    images = (UpstreamEditImage(b"parent", "parent.png", "image/png"),)
    if with_source:
        images += (UpstreamEditImage(b"source", "source.jpg", "image/jpeg"),)
    await transport.edit_image(
        UpstreamImageEditRequest(
            base_url="https://gateway.example/v1",
            api_key="sk-test",
            model="gpt-image-2.5-sunburst",
            prompt="Clean up the shadow",
            size="auto",
            quality="medium",
            output_format="png",
            images=images,
        )
    )
    await transport.aclose()


@pytest.mark.parametrize("size", ["auto", "1024x1024", "1024x1536", "1536x1024"])
def test_generate_endpoint_dispatches_supported_sizes(
    size: str,
    api_env: dict[str, str],
    make_client: ClientFactory,
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    fake_upstream_transport.set_image_response(_encode_png())

    response = make_client(None).post(
        "/api/generate",
        headers=api_env,
        files={"file": ("shoe.png", _encode_png(), "image/png")},
        data={"prompt": "white background", "size": size, "export_size": "native"},
    )

    assert response.status_code == 200
    assert fake_upstream_transport.requests[0].size == size


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("quality", "ultra"),
        ("size", "512x512"),
        ("size", ""),
        ("export_size", "500x500"),
        ("export_format", "bmp"),
    ],
)
def test_generate_endpoint_rejects_invalid_controlled_form_parameters(
    field_name: str,
    invalid_value: str,
    api_env: dict[str, str],
    make_client: ClientFactory,
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    client = make_client(None)
    resp = client.post(
        "/api/generate",
        headers=api_env,
        files={"file": ("shoe.png", _encode_png(), "image/png")},
        data={"prompt": "white background", field_name: invalid_value},
    )

    assert resp.status_code == 422
    assert fake_upstream_transport.call_count == 0


def test_generate_endpoint_maps_timeout_and_gateway_errors_to_504_and_502(
    api_env: dict[str, str],
    make_client: ClientFactory,
    fake_upstream_transport: FakeUpstreamTransport,
) -> None:
    client: TestClient = make_client(None)

    fake_upstream_transport.enqueue(UpstreamTimeoutError("upstream timeout"))
    timeout_resp = client.post(
        "/api/generate",
        headers=api_env,
        files={"file": ("shoe.png", _encode_png(), "image/png")},
        data={"prompt": "white background"},
    )
    assert timeout_resp.status_code == 504
    assert "超时" in timeout_resp.json()["detail"]

    fake_upstream_transport.enqueue(RuntimeError("socket closed"))
    gateway_resp = client.post(
        "/api/generate",
        headers=api_env,
        files={"file": ("shoe.png", _encode_png(), "image/png")},
        data={"prompt": "white background"},
    )
    assert gateway_resp.status_code == 502
    assert "请求网关失败" in gateway_resp.json()["detail"]

    fake_upstream_transport.set_response({"data": []})
    missing_image_resp = client.post(
        "/api/generate",
        headers=api_env,
        files={"file": ("shoe.png", _encode_png(), "image/png")},
        data={"prompt": "white background"},
    )
    assert missing_image_resp.status_code == 502
    assert missing_image_resp.json()["detail"] == "API 未返回图片数据"
