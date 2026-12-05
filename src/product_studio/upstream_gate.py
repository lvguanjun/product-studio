from __future__ import annotations

import asyncio
import logging
import math
import os
import random
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Any, Protocol, TypeVar

DEFAULT_UPSTREAM_MAX_CONCURRENCY = 4
DEFAULT_UPSTREAM_IPM_LIMIT = 15
DEFAULT_UPSTREAM_MAX_RETRIES = 3
DEFAULT_UPSTREAM_MAX_BACKOFF_SECONDS = 30.0
DEFAULT_UPSTREAM_QUEUE_TIMEOUT_SECONDS = 90.0
BASE_BACKOFF_SECONDS = 2.0
IPM_WINDOW_SECONDS = 60.0

logger = logging.getLogger(__name__)

_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h)", re.IGNORECASE)
_DURATION_UNIT_SECONDS = {
    "ms": 0.001,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
}


class UpstreamResponseLike(Protocol):
    @property
    def status_code(self) -> int: ...

    @property
    def text(self) -> str: ...

    def json(self) -> Any: ...


ResponseT = TypeVar("ResponseT", bound=UpstreamResponseLike)


class GateQueueTimeoutError(Exception):
    def __init__(self, retry_after_seconds: int) -> None:
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__(
            f"上游排队或限流冷却等待超时，请约 {self.retry_after_seconds} 秒后重试"
        )


@dataclass(frozen=True)
class UpstreamGateConfig:
    max_concurrency: int = DEFAULT_UPSTREAM_MAX_CONCURRENCY
    ipm_limit: int = DEFAULT_UPSTREAM_IPM_LIMIT
    max_retries: int = DEFAULT_UPSTREAM_MAX_RETRIES
    max_backoff_seconds: float = DEFAULT_UPSTREAM_MAX_BACKOFF_SECONDS
    queue_timeout_seconds: float = DEFAULT_UPSTREAM_QUEUE_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_concurrency", max(1, int(self.max_concurrency)))
        object.__setattr__(self, "ipm_limit", max(0, int(self.ipm_limit)))
        object.__setattr__(self, "max_retries", max(0, int(self.max_retries)))
        if not math.isfinite(self.max_backoff_seconds) or self.max_backoff_seconds <= 0:
            object.__setattr__(
                self, "max_backoff_seconds", DEFAULT_UPSTREAM_MAX_BACKOFF_SECONDS
            )
        if (
            not math.isfinite(self.queue_timeout_seconds)
            or self.queue_timeout_seconds <= 0
        ):
            object.__setattr__(
                self, "queue_timeout_seconds", DEFAULT_UPSTREAM_QUEUE_TIMEOUT_SECONDS
            )


def _parse_int(raw: str | None, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _parse_float(raw: str | None, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


def _get_header_ci(headers: Mapping[str, str], target: str) -> str | None:
    target_lower = target.lower()
    for key, value in headers.items():
        if key.lower() == target_lower:
            cleaned = str(value).strip()
            return cleaned or None
    return None


def _parse_non_negative_float(raw: str) -> float | None:
    try:
        numeric = float(raw)
    except ValueError:
        return None
    if not math.isfinite(numeric):
        return None
    return max(0.0, numeric)


def _parse_retry_after_header(
    raw: str, *, wall_clock: Callable[[], float]
) -> float | None:
    numeric = _parse_non_negative_float(raw)
    if numeric is not None:
        return numeric

    try:
        parsed_dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed_dt.tzinfo is None:
        parsed_dt = parsed_dt.replace(tzinfo=UTC)
    return max(0.0, parsed_dt.timestamp() - wall_clock())


def _parse_reset_duration_header(raw: str) -> float | None:
    plain_seconds = _parse_non_negative_float(raw)
    if plain_seconds is not None:
        return plain_seconds

    matches = list(_DURATION_TOKEN_RE.finditer(raw))
    if not matches:
        return None
    consumed = "".join(match.group(0) for match in matches)
    if consumed.replace(" ", "") != raw.replace(" ", ""):
        return None
    total = 0.0
    for match in matches:
        amount = float(match.group(1))
        unit = match.group(2).lower()
        total += amount * _DURATION_UNIT_SECONDS[unit]
    return max(0.0, total)


def _parse_explicit_retry_delay_seconds(
    headers: Mapping[str, str] | None,
    *,
    wall_clock: Callable[[], float] = time.time,
) -> float | None:
    if headers:
        retry_after_raw = _get_header_ci(headers, "retry-after")
        if retry_after_raw is not None:
            parsed_retry_after = _parse_retry_after_header(
                retry_after_raw, wall_clock=wall_clock
            )
            if parsed_retry_after is not None:
                return parsed_retry_after

        reset_candidates: list[float] = []
        for header_name in (
            "x-ratelimit-reset-requests",
            "x-ratelimit-reset-tokens",
        ):
            raw_reset = _get_header_ci(headers, header_name)
            if raw_reset is None:
                continue
            parsed_reset = _parse_reset_duration_header(raw_reset)
            if parsed_reset is not None:
                reset_candidates.append(parsed_reset)
        if reset_candidates:
            return max(reset_candidates)
    return None


def compute_retry_delay_seconds(
    headers: Mapping[str, str] | None,
    attempt: int,
    *,
    max_backoff_seconds: float,
    jitter_fn: Callable[[], float] = random.random,
    wall_clock: Callable[[], float] = time.time,
) -> float:
    explicit_delay = _parse_explicit_retry_delay_seconds(headers, wall_clock=wall_clock)
    if explicit_delay is not None:
        return explicit_delay

    base_delay = BASE_BACKOFF_SECONDS * (2**attempt)
    jitter = max(0.0, min(1.0, float(jitter_fn())))
    return min(max_backoff_seconds, base_delay * (1.0 + 0.25 * jitter))


def is_retryable_status(status_code: int) -> bool:
    return status_code in (429, 503)


def is_insufficient_quota_response(response: UpstreamResponseLike) -> bool:
    if response.status_code != 429:
        return False
    try:
        body = response.json()
    except Exception:
        body = None
    if isinstance(body, dict):
        error_obj = body.get("error")
        if isinstance(error_obj, dict):
            for field in ("code", "type"):
                value = str(error_obj.get(field) or "").strip().lower()
                if value == "insufficient_quota":
                    return True
    text = str(getattr(response, "text", "") or "").lower()
    return "insufficient_quota" in text


def load_upstream_gate_config_from_env() -> UpstreamGateConfig:
    return UpstreamGateConfig(
        max_concurrency=_parse_int(
            os.getenv("UPSTREAM_MAX_CONCURRENCY"),
            DEFAULT_UPSTREAM_MAX_CONCURRENCY,
        ),
        ipm_limit=_parse_int(
            os.getenv("UPSTREAM_IPM_LIMIT"),
            DEFAULT_UPSTREAM_IPM_LIMIT,
        ),
        max_retries=_parse_int(
            os.getenv("UPSTREAM_MAX_RETRIES"),
            DEFAULT_UPSTREAM_MAX_RETRIES,
        ),
        max_backoff_seconds=_parse_float(
            os.getenv("UPSTREAM_MAX_BACKOFF_SECONDS"),
            DEFAULT_UPSTREAM_MAX_BACKOFF_SECONDS,
        ),
        queue_timeout_seconds=_parse_float(
            os.getenv("UPSTREAM_QUEUE_TIMEOUT_SECONDS"),
            DEFAULT_UPSTREAM_QUEUE_TIMEOUT_SECONDS,
        ),
    )


class UpstreamGate:
    def __init__(
        self,
        config: UpstreamGateConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter_fn: Callable[[], float] = random.random,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self._config = config if config is not None else UpstreamGateConfig()
        self._clock = clock
        self._sleep = sleep_fn
        self._jitter = jitter_fn
        self._wall_clock = wall_clock
        self._bound_loop: asyncio.AbstractEventLoop | None = None
        self._semaphore: asyncio.Semaphore | None = None
        self._dispatch_timestamps: deque[float] = deque()
        self._cooldown_until = 0.0

    def _get_semaphore(self) -> asyncio.Semaphore:
        running_loop = asyncio.get_running_loop()
        if self._semaphore is None or self._bound_loop is not running_loop:
            self._bound_loop = running_loop
            self._semaphore = asyncio.Semaphore(self._config.max_concurrency)
        return self._semaphore

    def _ipm_wait_seconds(self, now: float) -> float:
        if self._config.ipm_limit <= 0:
            return 0.0
        cutoff = now - IPM_WINDOW_SECONDS
        while self._dispatch_timestamps and self._dispatch_timestamps[0] <= cutoff:
            self._dispatch_timestamps.popleft()
        if len(self._dispatch_timestamps) < self._config.ipm_limit:
            return 0.0
        return max(0.0, (self._dispatch_timestamps[0] + IPM_WINDOW_SECONDS) - now)

    def _local_wait_seconds(self) -> float:
        now = self._clock()
        return max(
            max(0.0, self._cooldown_until - now),
            self._ipm_wait_seconds(now),
        )

    def _suggested_retry_after(self, fallback_seconds: float = 5.0) -> int:
        best = self._local_wait_seconds()
        if best <= 0:
            best = fallback_seconds
        return max(1, math.ceil(best))

    def retry_after_seconds_for(self, response: UpstreamResponseLike) -> int | None:
        if response.status_code != 429 or is_insufficient_quota_response(response):
            return None
        local_wait = self._local_wait_seconds()
        if local_wait > 0:
            return max(1, math.ceil(local_wait))
        headers = getattr(response, "headers", None)
        explicit_delay = _parse_explicit_retry_delay_seconds(
            headers, wall_clock=self._wall_clock
        )
        if explicit_delay is not None:
            if explicit_delay <= 0:
                return 0
            return max(1, math.ceil(explicit_delay))
        return None

    async def _sleep_within_budget(
        self,
        seconds: float,
        remaining_wait_budget: float,
    ) -> float:
        if seconds > remaining_wait_budget:
            raise GateQueueTimeoutError(self._suggested_retry_after(seconds))
        before = self._clock()
        await self._sleep(seconds)
        elapsed = max(0.0, self._clock() - before)
        return remaining_wait_budget - elapsed

    async def _acquire_dispatch_slot(
        self,
        semaphore: asyncio.Semaphore,
        remaining_wait_budget: float,
    ) -> float:
        while True:
            now = self._clock()
            cooldown_wait = max(0.0, self._cooldown_until - now)
            if cooldown_wait > 0:
                remaining_wait_budget = await self._sleep_within_budget(
                    cooldown_wait, remaining_wait_budget
                )
                continue

            if remaining_wait_budget <= 0:
                raise GateQueueTimeoutError(self._suggested_retry_after())
            acquire_started = self._clock()
            try:
                await asyncio.wait_for(
                    semaphore.acquire(), timeout=remaining_wait_budget
                )
            except TimeoutError as exc:
                raise GateQueueTimeoutError(self._suggested_retry_after()) from exc
            remaining_wait_budget -= max(0.0, self._clock() - acquire_started)
            if remaining_wait_budget < 0:
                semaphore.release()
                raise GateQueueTimeoutError(self._suggested_retry_after())

            now = self._clock()
            cooldown_wait = max(0.0, self._cooldown_until - now)
            if cooldown_wait > 0:
                semaphore.release()
                remaining_wait_budget = await self._sleep_within_budget(
                    cooldown_wait, remaining_wait_budget
                )
                continue

            ipm_wait = self._ipm_wait_seconds(now)
            if ipm_wait > 0:
                semaphore.release()
                remaining_wait_budget = await self._sleep_within_budget(
                    ipm_wait, remaining_wait_budget
                )
                continue
            return remaining_wait_budget

    async def execute(
        self,
        dispatch: Callable[[], Awaitable[ResponseT]],
        *,
        before_dispatch: Callable[[], None] | None = None,
        on_final_response: Callable[[ResponseT], None] | None = None,
    ) -> ResponseT:
        semaphore = self._get_semaphore()
        remaining_wait_budget = self._config.queue_timeout_seconds
        attempt = 0
        while True:
            try:
                remaining_wait_budget = await self._acquire_dispatch_slot(
                    semaphore, remaining_wait_budget
                )
            except GateQueueTimeoutError as exc:
                logger.warning(
                    "Upstream queue timeout (retry_after=%ds)", exc.retry_after_seconds
                )
                raise

            should_retry = False
            try:
                if before_dispatch is not None:
                    before_dispatch()
                if self._config.ipm_limit > 0:
                    self._dispatch_timestamps.append(self._clock())
                response = await dispatch()
                if is_retryable_status(
                    response.status_code
                ) and not is_insufficient_quota_response(response):
                    headers = getattr(response, "headers", None)
                    delay = compute_retry_delay_seconds(
                        headers,
                        attempt,
                        max_backoff_seconds=self._config.max_backoff_seconds,
                        jitter_fn=self._jitter,
                        wall_clock=self._wall_clock,
                    )
                    now = self._clock()
                    self._cooldown_until = max(self._cooldown_until, now + delay)
                    should_retry = attempt < self._config.max_retries
                    logger.warning(
                        "Upstream backoff (status=%d, attempt=%d, delay=%.2fs, "
                        "cooldown=%.2fs, retrying=%s)",
                        response.status_code,
                        attempt + 1,
                        delay,
                        self._cooldown_until - now,
                        should_retry,
                    )
                if not should_retry:
                    if on_final_response is not None:
                        on_final_response(response)
                    return response
            finally:
                semaphore.release()

            attempt += 1
