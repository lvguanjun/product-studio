from __future__ import annotations

import asyncio
import base64
import io
import logging
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeUpstreamTransport
from fastapi.testclient import TestClient
from PIL import Image

from product_studio.app import create_app
from product_studio.balance import BalanceConfig, BalanceLedger
from product_studio.generation import UpstreamImageEditResponse
from product_studio.upstream_gate import (
    GateQueueTimeoutError,
    UpstreamGate,
    UpstreamGateConfig,
    load_upstream_gate_config_from_env,
)


def test_load_upstream_gate_config_defaults_and_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "UPSTREAM_MAX_CONCURRENCY",
        "UPSTREAM_IPM_LIMIT",
        "UPSTREAM_MAX_RETRIES",
        "UPSTREAM_MAX_BACKOFF_SECONDS",
        "UPSTREAM_QUEUE_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)

    defaults = load_upstream_gate_config_from_env()
    assert defaults == UpstreamGateConfig(
        max_concurrency=4,
        ipm_limit=15,
        max_retries=3,
        max_backoff_seconds=30.0,
        queue_timeout_seconds=90.0,
    )

    monkeypatch.setenv("UPSTREAM_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("UPSTREAM_IPM_LIMIT", "0")
    monkeypatch.setenv("UPSTREAM_MAX_RETRIES", "5")
    monkeypatch.setenv("UPSTREAM_MAX_BACKOFF_SECONDS", "20")
    monkeypatch.setenv("UPSTREAM_QUEUE_TIMEOUT_SECONDS", "45.5")
    custom = load_upstream_gate_config_from_env()
    assert custom == UpstreamGateConfig(
        max_concurrency=2,
        ipm_limit=0,
        max_retries=5,
        max_backoff_seconds=20.0,
        queue_timeout_seconds=45.5,
    )

    monkeypatch.setenv("UPSTREAM_MAX_CONCURRENCY", "0")
    monkeypatch.setenv("UPSTREAM_IPM_LIMIT", "-3")
    monkeypatch.setenv("UPSTREAM_MAX_RETRIES", "not-a-number")
    monkeypatch.setenv("UPSTREAM_MAX_BACKOFF_SECONDS", "-5")
    monkeypatch.setenv("UPSTREAM_QUEUE_TIMEOUT_SECONDS", "nan")
    sanitized = load_upstream_gate_config_from_env()
    assert sanitized == UpstreamGateConfig(
        max_concurrency=1,
        ipm_limit=0,
        max_retries=3,
        max_backoff_seconds=30.0,
        queue_timeout_seconds=90.0,
    )


def test_gate_enforces_global_concurrency_cap_and_releases_on_error() -> None:
    async def scenario() -> None:
        gate = UpstreamGate(
            UpstreamGateConfig(max_concurrency=2, ipm_limit=0, max_retries=0)
        )
        in_flight = 0
        peak_in_flight = 0
        release_first_wave = asyncio.Event()
        entered_two = asyncio.Event()

        async def dispatch(index: int) -> UpstreamImageEditResponse:
            nonlocal in_flight, peak_in_flight
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            try:
                if in_flight == 2:
                    entered_two.set()
                if index < 2:
                    await release_first_wave.wait()
                if index == 1:
                    raise RuntimeError("boom")
                return UpstreamImageEditResponse(
                    status_code=200, payload={"index": index}
                )
            finally:
                in_flight -= 1

        tasks = [
            asyncio.create_task(gate.execute(lambda idx=idx: dispatch(idx)))
            for idx in range(4)
        ]
        await asyncio.wait_for(entered_two.wait(), timeout=1.0)
        await asyncio.sleep(0.02)
        assert peak_in_flight == 2
        assert in_flight == 2

        release_first_wave.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert peak_in_flight == 2
        assert in_flight == 0
        assert isinstance(results[1], RuntimeError)
        assert [
            res.payload["index"]
            for res in results
            if isinstance(res, UpstreamImageEditResponse)
        ] == [0, 2, 3]

    asyncio.run(scenario())


class _FakeClock:
    def __init__(self, initial: float = 100.0) -> None:
        self.now = initial
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


def test_gate_enforces_sliding_window_ipm_and_allows_zero_to_disable() -> None:
    async def scenario() -> None:
        clock = _FakeClock(initial=100.0)
        gate = UpstreamGate(
            UpstreamGateConfig(max_concurrency=4, ipm_limit=2, max_retries=0),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
        )
        dispatched_at: list[float] = []

        async def dispatch() -> UpstreamImageEditResponse:
            dispatched_at.append(clock.now)
            return UpstreamImageEditResponse(status_code=200)

        await gate.execute(dispatch)
        clock.now += 10.0
        await gate.execute(dispatch)
        clock.now += 5.0
        await gate.execute(dispatch)

        assert dispatched_at == [100.0, 110.0, 160.0]
        assert clock.sleeps == [45.0]

        disabled_clock = _FakeClock(initial=200.0)
        unlimited_gate = UpstreamGate(
            UpstreamGateConfig(max_concurrency=4, ipm_limit=0, max_retries=0),
            clock=disabled_clock.monotonic,
            sleep_fn=disabled_clock.sleep,
        )
        for _ in range(5):
            await unlimited_gate.execute(
                lambda: asyncio.sleep(0, UpstreamImageEditResponse())
            )
        assert disabled_clock.sleeps == []

    asyncio.run(scenario())


def test_gate_retries_429_and_503_honoring_headers_and_capped_backoff(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        clock = _FakeClock(initial=100.0)
        gate = UpstreamGate(
            UpstreamGateConfig(
                max_concurrency=4,
                ipm_limit=0,
                max_retries=3,
                max_backoff_seconds=30.0,
                queue_timeout_seconds=120.0,
            ),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
            wall_clock=lambda: 1_700_000_000.0,
        )
        responses = iter(
            [
                UpstreamImageEditResponse(
                    status_code=429, headers={"Retry-After": "7"}
                ),
                UpstreamImageEditResponse(
                    status_code=503,
                    headers={"x-ratelimit-reset-requests": "1m5s"},
                ),
                UpstreamImageEditResponse(
                    status_code=429,
                    headers={"Retry-After": "Tue, 14 Nov 2023 22:13:32 GMT"},
                ),
                UpstreamImageEditResponse(status_code=200, payload={"ok": True}),
            ]
        )
        calls = 0

        async def dispatch() -> UpstreamImageEditResponse:
            nonlocal calls
            calls += 1
            return next(responses)

        result = await gate.execute(dispatch)
        assert result.status_code == 200
        assert calls == 4
        # Explicit reset headers are honored without 30s fallback cap;
        # 1_700_000_000.0 == Tue, 14 Nov 2023 22:13:20 GMT -> +12s.
        assert clock.sleeps == [7.0, 65.0, 12.0]

    asyncio.run(scenario())
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "product_studio.upstream_gate"
        and record.levelno == logging.WARNING
    ]
    assert len(messages) == 3
    for attempt, (message, status, delay) in enumerate(
        zip(messages, (429, 503, 429), (7, 65, 12), strict=True), start=1
    ):
        assert f"status={status}" in message
        assert f"attempt={attempt}" in message
        assert f"delay={delay:.2f}s" in message
        assert f"cooldown={delay:.2f}s" in message


def test_gate_falls_back_to_jittered_exponential_backoff_and_stops_at_max_retries() -> (
    None
):
    async def scenario() -> None:
        clock = _FakeClock(initial=0.0)
        gate = UpstreamGate(
            UpstreamGateConfig(
                max_concurrency=2,
                ipm_limit=0,
                max_retries=3,
                max_backoff_seconds=30.0,
                queue_timeout_seconds=90.0,
            ),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.5,
        )
        attempts = 0

        async def dispatch() -> UpstreamImageEditResponse:
            nonlocal attempts
            attempts += 1
            return UpstreamImageEditResponse(status_code=429, text="rate limited")

        result = await gate.execute(dispatch)
        assert result.status_code == 429
        assert attempts == 4
        # base 2, 4, 8 with +25% * 0.5 jitter -> 2.25, 4.5, 9.0
        assert clock.sleeps == pytest.approx([2.25, 4.5, 9.0])

        capped_clock = _FakeClock(initial=0.0)
        capped_gate = UpstreamGate(
            UpstreamGateConfig(
                max_concurrency=2,
                ipm_limit=0,
                max_retries=5,
                max_backoff_seconds=10.0,
                queue_timeout_seconds=100.0,
            ),
            clock=capped_clock.monotonic,
            sleep_fn=capped_clock.sleep,
            jitter_fn=lambda: 0.0,
        )
        res = await capped_gate.execute(
            lambda: asyncio.sleep(0, UpstreamImageEditResponse(status_code=429))
        )
        assert res.status_code == 429
        assert capped_clock.sleeps == [2.0, 4.0, 8.0, 10.0, 10.0]

    asyncio.run(scenario())


def test_ipm_timestamp_recorded_after_before_dispatch_and_included_in_retry_after() -> (
    None
):
    async def scenario() -> None:
        clock = _FakeClock(initial=100.0)
        gate = UpstreamGate(
            UpstreamGateConfig(
                max_concurrency=2,
                ipm_limit=1,
                max_retries=0,
                queue_timeout_seconds=90.0,
            ),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
        )
        dispatched_at: list[float] = []

        def slow_before_dispatch() -> None:
            clock.now += 3.0

        async def dispatch_429() -> UpstreamImageEditResponse:
            dispatched_at.append(clock.now)
            return UpstreamImageEditResponse(
                status_code=429, headers={"Retry-After": "2"}
            )

        resp = await gate.execute(dispatch_429, before_dispatch=slow_before_dispatch)
        # Dispatched at 103.0 -> local 1 IPM window requires 60s wait even though header says 2s
        assert dispatched_at == [103.0]
        assert gate.retry_after_seconds_for(resp) == 60

        clock.now += 57.0  # 160.0 -> still 3s left in IPM window from 103.0
        await gate.execute(lambda: asyncio.sleep(0, UpstreamImageEditResponse(200)))
        assert clock.sleeps == [3.0]

    asyncio.run(scenario())


def test_gate_rejects_dispatch_when_semaphore_wait_overshoots_budget() -> None:
    async def scenario() -> None:
        clock = _FakeClock(initial=10.0)
        gate = UpstreamGate(
            UpstreamGateConfig(
                max_concurrency=1,
                ipm_limit=0,
                max_retries=0,
                queue_timeout_seconds=5.0,
            ),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
        )
        entered = asyncio.Event()
        release = asyncio.Event()
        second_dispatched = False

        async def hold_slot() -> UpstreamImageEditResponse:
            entered.set()
            await release.wait()
            clock.now += 6.0
            return UpstreamImageEditResponse(status_code=200)

        async def second_call() -> UpstreamImageEditResponse:
            nonlocal second_dispatched
            second_dispatched = True
            return UpstreamImageEditResponse(status_code=200)

        first = asyncio.create_task(gate.execute(hold_slot))
        await entered.wait()
        second = asyncio.create_task(gate.execute(second_call))
        await asyncio.sleep(0)
        release.set()

        assert (await first).status_code == 200
        with pytest.raises(GateQueueTimeoutError):
            await second
        assert second_dispatched is False

    asyncio.run(scenario())


def test_shared_cooldown_pauses_other_callers_until_expiry() -> None:
    async def scenario() -> None:
        clock = _FakeClock(initial=50.0)
        gate = UpstreamGate(
            UpstreamGateConfig(max_concurrency=4, ipm_limit=0, max_retries=1),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
        )
        dispatch_times: list[tuple[str, float]] = []
        first_hit_429 = asyncio.Event()

        async def dispatch_a() -> UpstreamImageEditResponse:
            dispatch_times.append(("A", clock.now))
            if len([tag for tag, _ in dispatch_times if tag == "A"]) == 1:
                first_hit_429.set()
                return UpstreamImageEditResponse(
                    status_code=429, headers={"Retry-After": "10"}
                )
            return UpstreamImageEditResponse(status_code=200)

        async def dispatch_b() -> UpstreamImageEditResponse:
            dispatch_times.append(("B", clock.now))
            return UpstreamImageEditResponse(status_code=200)

        task_a = asyncio.create_task(gate.execute(dispatch_a))
        await first_hit_429.wait()
        # Yield once so task_a records cooldown before task_b starts
        await asyncio.sleep(0)
        task_b = asyncio.create_task(gate.execute(dispatch_b))

        res_a, res_b = await asyncio.gather(task_a, task_b)
        assert res_a.status_code == 200
        assert res_b.status_code == 200
        b_times = [ts for tag, ts in dispatch_times if tag == "B"]
        assert b_times == [60.0]

    asyncio.run(scenario())


def test_insufficient_quota_429_fails_fast_without_retry_or_shared_cooldown() -> None:
    async def scenario() -> None:
        clock = _FakeClock(initial=10.0)
        gate = UpstreamGate(
            UpstreamGateConfig(max_concurrency=4, ipm_limit=0, max_retries=3),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
        )
        calls = 0

        async def quota_dispatch() -> UpstreamImageEditResponse:
            nonlocal calls
            calls += 1
            return UpstreamImageEditResponse(
                status_code=429,
                headers={"Retry-After": "20"},
                payload={
                    "error": {
                        "message": "You exceeded your current quota",
                        "type": "insufficient_quota",
                        "code": "insufficient_quota",
                    }
                },
                text="insufficient_quota",
            )

        resp = await gate.execute(quota_dispatch)
        assert resp.status_code == 429
        assert calls == 1
        assert clock.sleeps == []

        # Subsequent caller should not be paused by any shared cooldown
        followup = await gate.execute(
            lambda: asyncio.sleep(0, UpstreamImageEditResponse(200))
        )
        assert followup.status_code == 200
        assert clock.sleeps == []

    asyncio.run(scenario())


@pytest.mark.parametrize("status_code", [500, 502, 504])
def test_ambiguous_server_errors_do_not_retry(status_code: int) -> None:
    async def scenario() -> None:
        clock = _FakeClock(initial=10.0)
        gate = UpstreamGate(
            UpstreamGateConfig(max_concurrency=2, ipm_limit=0, max_retries=3),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
        )
        calls = 0

        async def dispatch() -> UpstreamImageEditResponse:
            nonlocal calls
            calls += 1
            return UpstreamImageEditResponse(
                status_code=status_code, text="upstream error"
            )

        resp = await gate.execute(dispatch)
        assert resp.status_code == status_code
        assert calls == 1
        assert clock.sleeps == []

    asyncio.run(scenario())


def test_queue_timeout_caps_wait_time_but_excludes_upstream_generation_duration() -> (
    None
):
    async def scenario() -> None:
        clock = _FakeClock(initial=100.0)
        gate = UpstreamGate(
            UpstreamGateConfig(
                max_concurrency=2,
                ipm_limit=1,
                max_retries=2,
                max_backoff_seconds=30.0,
                queue_timeout_seconds=25.0,
            ),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
            jitter_fn=lambda: 0.0,
        )

        # First request takes 40s in upstream generation (> queue_timeout_seconds=25s)
        # and succeeds because upstream latency is excluded from queue wait budget.
        async def slow_upstream() -> UpstreamImageEditResponse:
            clock.now += 40.0
            return UpstreamImageEditResponse(status_code=200)

        ok = await gate.execute(slow_upstream)
        assert ok.status_code == 200

        # Second request needs to wait 20s for IPM window (100+60 - 140 = 20s) -> within 25s
        # Then gets 429 Retry-After: 10 -> total wait 30s > 25s -> raises GateQueueTimeoutError
        calls = 0

        async def hit_429() -> UpstreamImageEditResponse:
            nonlocal calls
            calls += 1
            return UpstreamImageEditResponse(
                status_code=429, headers={"Retry-After": "10"}
            )

        with pytest.raises(GateQueueTimeoutError) as exc_info:
            await gate.execute(hit_429)

        assert calls == 1
        assert exc_info.value.retry_after_seconds >= 1

    asyncio.run(scenario())


def test_before_dispatch_runs_after_acquiring_slot_and_skips_upstream_on_abort() -> (
    None
):
    async def scenario() -> None:
        gate = UpstreamGate(
            UpstreamGateConfig(max_concurrency=1, ipm_limit=0, max_retries=0)
        )
        slot_busy = asyncio.Event()
        release_first = asyncio.Event()
        balance_exhausted = False
        dispatched: list[str] = []

        async def first_dispatch() -> UpstreamImageEditResponse:
            nonlocal balance_exhausted
            dispatched.append("first")
            slot_busy.set()
            await release_first.wait()
            balance_exhausted = True
            return UpstreamImageEditResponse(status_code=200)

        def check_balance() -> None:
            if balance_exhausted:
                raise ValueError("balance exhausted")

        async def second_dispatch() -> UpstreamImageEditResponse:
            dispatched.append("second")
            return UpstreamImageEditResponse(status_code=200)

        first_task = asyncio.create_task(gate.execute(first_dispatch))
        await slot_busy.wait()
        second_task = asyncio.create_task(
            gate.execute(second_dispatch, before_dispatch=check_balance)
        )
        await asyncio.sleep(0.02)
        release_first.set()

        assert (await first_task).status_code == 200
        with pytest.raises(ValueError, match="balance exhausted"):
            await second_task
        assert dispatched == ["first"]

    asyncio.run(scenario())


def test_semaphore_wait_timeout_raises_queue_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        gate = UpstreamGate(
            UpstreamGateConfig(
                max_concurrency=1,
                ipm_limit=0,
                max_retries=0,
                queue_timeout_seconds=0.05,
            )
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def hold_slot() -> UpstreamImageEditResponse:
            entered.set()
            await release.wait()
            return UpstreamImageEditResponse(status_code=200)

        holder = asyncio.create_task(gate.execute(hold_slot))
        await entered.wait()
        with pytest.raises(GateQueueTimeoutError):
            await gate.execute(lambda: asyncio.sleep(0, UpstreamImageEditResponse(200)))
        release.set()
        assert (await holder).status_code == 200

    asyncio.run(scenario())
    assert caplog.text.count("Upstream queue timeout") == 1


def _make_png_bytes(color: tuple[int, int, int] = (255, 0, 0)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="PNG")
    return buf.getvalue()


def _post_generate(
    client: TestClient,
    headers: dict[str, str],
    *,
    filename: str = "cup.png",
) -> Any:
    return client.post(
        "/api/generate",
        headers=headers,
        files={"file": (filename, _make_png_bytes(), "image/png")},
        data={"prompt": "white background"},
    )


def test_generate_endpoint_retries_429_and_succeeds(
    tmp_path: Path,
    api_env: dict[str, str],
) -> None:
    clock = _FakeClock(initial=10.0)
    gate = UpstreamGate(
        UpstreamGateConfig(max_concurrency=2, ipm_limit=0, max_retries=2),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        jitter_fn=lambda: 0.0,
    )
    fake_png_b64 = base64.b64encode(_make_png_bytes((255, 255, 255))).decode("ascii")
    transport = FakeUpstreamTransport(
        [
            UpstreamImageEditResponse(
                status_code=429,
                headers={"Retry-After": "3"},
                payload={
                    "error": {
                        "message": "Rate limit reached",
                        "code": "rate_limit_exceeded",
                    }
                },
                text="rate limit",
            ),
            UpstreamImageEditResponse(
                status_code=200,
                payload={"data": [{"b64_json": fake_png_b64}]},
            ),
        ]
    )
    app = create_app(
        output_dir=tmp_path,
        upstream_gate=gate,
        upstream_transport=transport,
        load_env=False,
    )
    client = TestClient(app)
    resp = _post_generate(client, api_env)

    assert resp.status_code == 200
    assert transport.call_count == 2
    assert clock.sleeps == [3.0]


def test_generate_endpoint_returns_retry_after_when_429_exhausted_and_fast_fails_quota(
    tmp_path: Path,
    api_env: dict[str, str],
) -> None:
    clock = _FakeClock(initial=10.0)
    gate = UpstreamGate(
        UpstreamGateConfig(max_concurrency=2, ipm_limit=0, max_retries=1),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
        jitter_fn=lambda: 0.0,
    )
    transport = FakeUpstreamTransport()
    app = create_app(
        output_dir=tmp_path,
        upstream_gate=gate,
        upstream_transport=transport,
        load_env=False,
    )
    client = TestClient(app)

    transport.set_response(
        {"error": {"message": "Rate limit reached", "code": "rate_limit_exceeded"}},
        status_code=429,
        headers={"Retry-After": "9"},
        text="rate limit",
    )
    resp = _post_generate(client, api_env)

    assert resp.status_code == 429
    assert transport.call_count == 2
    assert resp.headers.get("retry-after") == "9"
    assert resp.json()["code"] == "UPSTREAM_RATE_LIMITED"

    transport.reset()
    transport.set_response(
        {
            "error": {
                "message": "Billing limit reached",
                "code": "insufficient_quota",
            }
        },
        status_code=429,
        headers={"Retry-After": "12"},
        text="Billing limit reached",
    )
    # Reset cooldown window by advancing fake clock
    clock.now += 20.0
    quota_resp = _post_generate(client, api_env)

    assert quota_resp.status_code == 429
    assert transport.call_count == 1
    assert "retry-after" not in quota_resp.headers
    assert quota_resp.json()["code"] == "INSUFFICIENT_QUOTA"


def test_generate_endpoint_rechecks_balance_after_acquiring_gate_slot(
    tmp_path: Path,
    api_env: dict[str, str],
) -> None:
    checks = 0

    def dynamic_config() -> BalanceConfig:
        nonlocal checks
        checks += 1
        # Entry check passes ($25 remaining); slot-acquired check hits threshold ($0.5 remaining)
        used = 0.0 if checks == 1 else 24.5
        return BalanceConfig(
            monthly_budget_usd=25.0,
            warn_threshold_usd=5.0,
            disable_threshold_usd=1.0,
            used_offset_usd=used,
        )

    ledger = BalanceLedger(tmp_path, config_loader=dynamic_config)
    gate = UpstreamGate(
        UpstreamGateConfig(max_concurrency=1, ipm_limit=0, max_retries=0)
    )
    transport = FakeUpstreamTransport()
    app = create_app(
        output_dir=tmp_path,
        ledger=ledger,
        upstream_gate=gate,
        upstream_transport=transport,
        load_env=False,
    )
    client = TestClient(app)

    resp = _post_generate(client, api_env)

    assert resp.status_code == 402
    assert resp.json()["code"] == "BALANCE_BELOW_THRESHOLD"
    assert checks == 2
    assert transport.call_count == 0


def test_generate_endpoint_returns_429_with_retry_after_on_queue_timeout(
    tmp_path: Path,
    api_env: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    clock = _FakeClock(initial=100.0)
    gate = UpstreamGate(
        UpstreamGateConfig(
            max_concurrency=2,
            ipm_limit=1,
            max_retries=0,
            queue_timeout_seconds=10.0,
        ),
        clock=clock.monotonic,
        sleep_fn=clock.sleep,
    )
    transport = FakeUpstreamTransport()
    transport.set_image_response(_make_png_bytes((255, 255, 255)))
    app = create_app(
        output_dir=tmp_path,
        upstream_gate=gate,
        upstream_transport=transport,
        load_env=False,
    )
    client = TestClient(app)

    first = _post_generate(client, api_env)
    assert first.status_code == 200

    second = _post_generate(client, api_env, filename="cup2.png")

    assert second.status_code == 429
    assert second.json()["code"] == "UPSTREAM_QUEUE_TIMEOUT"
    assert int(second.headers["retry-after"]) == 60
    assert transport.call_count == 1
    assert "Upstream queue timeout" in caplog.text
    assert "retry_after=60s" in caplog.text


def test_retry_after_hint_uses_remaining_cooldown_without_reapplying_elapsed_header() -> (
    None
):
    async def scenario() -> None:
        clock = _FakeClock(initial=100.0)
        gate = UpstreamGate(
            UpstreamGateConfig(max_concurrency=2, ipm_limit=0, max_retries=0),
            clock=clock.monotonic,
            sleep_fn=clock.sleep,
        )
        resp = await gate.execute(
            lambda: asyncio.sleep(
                0,
                UpstreamImageEditResponse(
                    status_code=429, headers={"Retry-After": "9"}
                ),
            )
        )
        clock.now += 8.0
        assert gate.retry_after_seconds_for(resp) == 1

        clock.now += 5.0
        zero_resp = await gate.execute(
            lambda: asyncio.sleep(
                0,
                UpstreamImageEditResponse(
                    status_code=429, headers={"Retry-After": "0"}
                ),
            )
        )
        assert gate.retry_after_seconds_for(zero_resp) == 0

        unrelated_header_resp = UpstreamImageEditResponse(
            status_code=429, headers={"Content-Type": "application/json"}
        )
        assert gate.retry_after_seconds_for(unrelated_header_resp) is None

    asyncio.run(scenario())


def test_charge_is_recorded_before_gate_slot_is_released() -> None:
    async def scenario() -> None:
        gate = UpstreamGate(
            UpstreamGateConfig(max_concurrency=1, ipm_limit=0, max_retries=0)
        )
        charged = False
        second_saw_charged = False
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async def first_dispatch() -> UpstreamImageEditResponse:
            first_entered.set()
            await release_first.wait()
            return UpstreamImageEditResponse(status_code=200)

        def record_charge(_resp: UpstreamImageEditResponse) -> None:
            nonlocal charged
            charged = True

        def second_before_dispatch() -> None:
            nonlocal second_saw_charged
            second_saw_charged = charged

        first_task = asyncio.create_task(
            gate.execute(first_dispatch, on_final_response=record_charge)
        )
        await first_entered.wait()
        second_task = asyncio.create_task(
            gate.execute(
                lambda: asyncio.sleep(0, UpstreamImageEditResponse(200)),
                before_dispatch=second_before_dispatch,
            )
        )
        await asyncio.sleep(0)
        release_first.set()
        await asyncio.gather(first_task, second_task)
        assert second_saw_charged is True

    asyncio.run(scenario())
