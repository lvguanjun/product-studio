from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import pytest
from fastapi.testclient import TestClient

from product_studio.app import create_app
from product_studio.balance import BalanceConfig, BalanceLedger
from product_studio.generation import (
    UpstreamImageEditRequest,
    UpstreamImageEditResponse,
)
from product_studio.upstream_gate import UpstreamGate

UpstreamDispatchHandler = Callable[
    [UpstreamImageEditRequest],
    UpstreamImageEditResponse | Awaitable[UpstreamImageEditResponse],
]
UpstreamOutcome = UpstreamImageEditResponse | Exception | UpstreamDispatchHandler


class FakeUpstreamTransport:
    def __init__(
        self,
        outcomes: Iterable[UpstreamOutcome] = (),
        *,
        default_response: UpstreamImageEditResponse | None = None,
    ) -> None:
        self._queue: list[UpstreamOutcome] = list(outcomes)
        self._default_response = default_response
        self.requests: list[UpstreamImageEditRequest] = []

    @property
    def call_count(self) -> int:
        return len(self.requests)

    def reset(self) -> None:
        self._queue.clear()
        self._default_response = None
        self.requests.clear()

    def set_response(
        self,
        payload: Any = None,
        *,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
        text: str = "",
    ) -> UpstreamImageEditResponse:
        response = UpstreamImageEditResponse(
            status_code=status_code,
            headers=dict(headers) if headers else {},
            payload=payload,
            text=text,
        )
        self._queue.clear()
        self._default_response = response
        return response

    def set_image_response(
        self,
        image_bytes: bytes,
        *,
        usage: dict[str, Any] | None = None,
        status_code: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> UpstreamImageEditResponse:
        payload: dict[str, Any] = {
            "data": [{"b64_json": base64.b64encode(image_bytes).decode("ascii")}]
        }
        if usage is not None:
            payload["usage"] = usage
        return self.set_response(payload, status_code=status_code, headers=headers)

    def enqueue(self, *outcomes: UpstreamOutcome) -> None:
        self._queue.extend(outcomes)

    def set_handler(self, handler: UpstreamDispatchHandler) -> None:
        self._queue = [handler]
        self._default_response = None

    async def edit_image(
        self, request: UpstreamImageEditRequest
    ) -> UpstreamImageEditResponse:
        self.requests.append(request)
        outcome: UpstreamOutcome
        if self._queue:
            outcome = self._queue.pop(0)
        elif self._default_response is not None:
            outcome = self._default_response
        else:
            raise AssertionError(
                "FakeUpstreamTransport received an unexpected upstream call with no configured response."
            )
        if isinstance(outcome, Exception):
            raise outcome
        if callable(outcome):
            result = outcome(request)
            if isinstance(result, UpstreamImageEditResponse):
                return result
            return await result
        return outcome


class ClientFactory(Protocol):
    def __call__(
        self,
        config: BalanceConfig | None = None,
        *,
        upstream_gate: UpstreamGate | None = None,
        upstream_transport: FakeUpstreamTransport | None = None,
    ) -> TestClient: ...


def _build_basic_auth_headers(access_key: str) -> dict[str, str]:
    token = base64.b64encode(f"{access_key}:{access_key}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}"}


@pytest.fixture
def make_auth_headers() -> Callable[[str], dict[str, str]]:
    return _build_basic_auth_headers


@pytest.fixture
def auth_headers(
    monkeypatch: pytest.MonkeyPatch,
    make_auth_headers: Callable[[str], dict[str, str]],
) -> dict[str, str]:
    monkeypatch.setenv("ACCESS_KEY", "test-access")
    return make_auth_headers("test-access")


@pytest.fixture
def api_env(
    monkeypatch: pytest.MonkeyPatch,
    auth_headers: dict[str, str],
) -> dict[str, str]:
    monkeypatch.setenv("API_KEY", "sk-proj-test-balance-key")
    monkeypatch.setenv("MONTHLY_BUDGET_USD", "25")
    monkeypatch.setenv("BALANCE_WARN_THRESHOLD_USD", "5")
    monkeypatch.setenv("BALANCE_DISABLE_THRESHOLD_USD", "1")
    monkeypatch.setenv("BILLING_TIMEZONE", "UTC")
    monkeypatch.delenv("BALANCE_USED_OFFSET_USD", raising=False)
    monkeypatch.delenv("BALANCE_USED_OFFSET_MONTH", raising=False)
    return auth_headers


@pytest.fixture
def fixed_now() -> datetime:
    return datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


@pytest.fixture
def fake_upstream_transport() -> FakeUpstreamTransport:
    return FakeUpstreamTransport()


@pytest.fixture
def make_client(
    tmp_path: Path,
    fixed_now: datetime,
    fake_upstream_transport: FakeUpstreamTransport,
) -> ClientFactory:
    def _factory(
        config: BalanceConfig | None = None,
        *,
        upstream_gate: UpstreamGate | None = None,
        upstream_transport: FakeUpstreamTransport | None = None,
    ) -> TestClient:
        ledger = (
            BalanceLedger(tmp_path, now_fn=lambda: fixed_now)
            if config is None
            else BalanceLedger(
                tmp_path,
                config_loader=lambda: config,
                now_fn=lambda: fixed_now,
            )
        )
        app = create_app(
            output_dir=tmp_path,
            ledger=ledger,
            upstream_gate=upstream_gate,
            upstream_transport=(
                upstream_transport
                if upstream_transport is not None
                else fake_upstream_transport
            ),
            load_env=False,
        )
        return TestClient(app)

    return _factory
