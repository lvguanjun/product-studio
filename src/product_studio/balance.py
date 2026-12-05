from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, NotRequired, TypedDict, TypeGuard, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from product_studio import catalog
from product_studio.storage import ProductImageStore, atomic_write_json

DEFAULT_MONTHLY_BUDGET_USD = 25.0
DEFAULT_WARN_THRESHOLD_USD = 5.0
DEFAULT_DISABLE_THRESHOLD_USD = 1.0
DEFAULT_BILLING_TIMEZONE = "UTC"

BalanceState = Literal["ok", "warn", "disabled", "unconfigured"]

logger = logging.getLogger(__name__)


class BalanceStatus(TypedDict):
    configured: bool
    key_fingerprint: str
    billing_month: str
    timezone: str
    next_reset_at: str
    monthly_budget_usd: float
    tracked_used_usd: float
    offset_used_usd: float
    used_usd: float
    remaining_usd: float
    warn_threshold_usd: float
    disable_threshold_usd: float
    status: BalanceState
    disabled: bool
    disabled_reason: str
    request_count: int
    is_estimated: bool


class LedgerEntry(TypedDict):
    item_id: str
    model: str
    cost_usd: float
    cost_source: catalog.CostSource
    created_at: int


class _LedgerBucket(TypedDict):
    key_fingerprint: NotRequired[str]
    billing_month: NotRequired[str]
    tracked_used_usd: NotRequired[float]
    entries: list[LedgerEntry]


@dataclass(frozen=True)
class BalanceConfig:
    monthly_budget_usd: float = DEFAULT_MONTHLY_BUDGET_USD
    warn_threshold_usd: float = DEFAULT_WARN_THRESHOLD_USD
    disable_threshold_usd: float = DEFAULT_DISABLE_THRESHOLD_USD
    timezone_name: str = DEFAULT_BILLING_TIMEZONE
    used_offset_usd: float = 0.0
    used_offset_month: str = ""


@dataclass(frozen=True)
class BillingPeriod:
    month: str
    timezone_name: str
    start_ts: float
    next_reset_ts: float
    next_reset_iso: str


def _parse_non_negative_float(raw: str | None, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        parsed = float(raw.strip())
    except ValueError:
        return default
    if not math.isfinite(parsed):
        return default
    return max(0.0, parsed)


def load_balance_config_from_env() -> BalanceConfig:
    timezone_name = (os.getenv("BILLING_TIMEZONE") or DEFAULT_BILLING_TIMEZONE).strip()
    return BalanceConfig(
        monthly_budget_usd=_parse_non_negative_float(
            os.getenv("MONTHLY_BUDGET_USD"), DEFAULT_MONTHLY_BUDGET_USD
        ),
        warn_threshold_usd=_parse_non_negative_float(
            os.getenv("BALANCE_WARN_THRESHOLD_USD"), DEFAULT_WARN_THRESHOLD_USD
        ),
        disable_threshold_usd=_parse_non_negative_float(
            os.getenv("BALANCE_DISABLE_THRESHOLD_USD"), DEFAULT_DISABLE_THRESHOLD_USD
        ),
        timezone_name=timezone_name or DEFAULT_BILLING_TIMEZONE,
        used_offset_usd=_parse_non_negative_float(
            os.getenv("BALANCE_USED_OFFSET_USD"), 0.0
        ),
        used_offset_month=(os.getenv("BALANCE_USED_OFFSET_MONTH") or "").strip(),
    )


def compute_key_fingerprint(api_key: str) -> str:
    cleaned = api_key.strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]


def resolve_billing_period(now: datetime, timezone_name: str) -> BillingPeriod:
    resolved_name = timezone_name or DEFAULT_BILLING_TIMEZONE
    try:
        tz = ZoneInfo(resolved_name)
    except ZoneInfoNotFoundError:
        resolved_name = DEFAULT_BILLING_TIMEZONE
        tz = ZoneInfo(DEFAULT_BILLING_TIMEZONE)

    aware_now = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    local_now = aware_now.astimezone(tz)
    period_start = datetime(local_now.year, local_now.month, 1, 0, 0, 0, tzinfo=tz)
    if local_now.month == 12:
        next_reset = datetime(local_now.year + 1, 1, 1, 0, 0, 0, tzinfo=tz)
    else:
        next_reset = datetime(
            local_now.year, local_now.month + 1, 1, 0, 0, 0, tzinfo=tz
        )

    return BillingPeriod(
        month=f"{local_now.year:04d}-{local_now.month:02d}",
        timezone_name=resolved_name,
        start_ts=period_start.timestamp(),
        next_reset_ts=next_reset.timestamp(),
        next_reset_iso=next_reset.isoformat(),
    )


def _sum_entries_cost(entries: list[LedgerEntry]) -> float:
    return round(sum(float(entry["cost_usd"]) for entry in entries), 6)


def _is_valid_ledger_entry(entry: object) -> TypeGuard[LedgerEntry]:
    if not isinstance(entry, dict):
        return False
    cost_usd = entry.get("cost_usd")
    created_at = entry.get("created_at")
    if (
        not isinstance(entry.get("item_id"), str)
        or not isinstance(entry.get("model"), str)
        or entry.get("cost_source") not in ("usage", "fallback")
        or isinstance(created_at, bool)
        or not isinstance(created_at, int)
        or isinstance(cost_usd, bool)
        or not isinstance(cost_usd, (int, float))
    ):
        return False
    try:
        return cost_usd >= 0 and math.isfinite(cost_usd)
    except OverflowError:
        return False


class BalanceLedger:
    def __init__(
        self,
        outputs_dir: Path,
        *,
        image_store: ProductImageStore | None = None,
        config_loader: Callable[[], BalanceConfig] = load_balance_config_from_env,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._outputs_dir = Path(outputs_dir)
        self._ledger_dir = self._outputs_dir / ".balance"
        self._image_store = (
            image_store
            if image_store is not None
            else ProductImageStore(self._outputs_dir)
        )
        self._config_loader = config_loader
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()

    def _bucket_path(self, key_fp: str, billing_month: str) -> Path:
        return self._ledger_dir / f"{key_fp}_{billing_month}.json"

    def _load_or_init_bucket(self, key_fp: str, period: BillingPeriod) -> _LedgerBucket:
        bucket_path = self._bucket_path(key_fp, period.month)
        entries_by_id: dict[str, LedgerEntry] = {}
        try:
            loaded: object = json.loads(bucket_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            logger.warning(
                "Rebuilding balance ledger after failing to read %s (%s)",
                bucket_path,
                type(exc).__name__,
            )
        else:
            loaded_entries = loaded.get("entries") if isinstance(loaded, dict) else None
            if isinstance(loaded_entries, list):
                valid_entries = [
                    entry for entry in loaded_entries if _is_valid_ledger_entry(entry)
                ]
                if len(valid_entries) == len(loaded_entries):
                    return cast(_LedgerBucket, loaded)
                for entry in valid_entries:
                    entries_by_id.setdefault(entry["item_id"], entry)
            logger.warning(
                "Rebuilding balance ledger with invalid entries in %s", bucket_path
            )

        other_month_ledgers = (
            [
                candidate
                for candidate in self._ledger_dir.glob(f"*_{period.month}.json")
                if candidate != bucket_path
            ]
            if self._ledger_dir.exists()
            else []
        )
        allow_legacy_without_fp = len(other_month_ledgers) == 0

        period_records = self._image_store.list_records_in_period(
            start_ts=period.start_ts,
            end_ts=period.next_reset_ts,
            key_fingerprint=key_fp,
            include_unfingerprinted=allow_legacy_without_fp,
        )
        for record in period_records:
            item_id = record["id"]
            if item_id in entries_by_id:
                continue
            cost_usd, cost_source = catalog.resolve_record_cost(record)
            entries_by_id[item_id] = {
                "item_id": item_id,
                "model": str(record.get("model") or ""),
                "cost_usd": cost_usd,
                "cost_source": cost_source,
                "created_at": int(record["created_at"]),
            }

        entries = list(entries_by_id.values())
        tracked_used_usd = _sum_entries_cost(entries)
        bucket: _LedgerBucket = {
            "key_fingerprint": key_fp,
            "billing_month": period.month,
            "tracked_used_usd": tracked_used_usd,
            "entries": entries,
        }
        atomic_write_json(bucket_path, bucket)
        return bucket

    def _build_status(
        self,
        *,
        api_key: str,
        config: BalanceConfig,
        period: BillingPeriod,
        bucket: _LedgerBucket | None,
    ) -> BalanceStatus:
        key_fp = compute_key_fingerprint(api_key)
        configured = bool(key_fp and bucket is not None)
        tracked_used = 0.0
        offset_used = 0.0
        used_usd = 0.0
        remaining_usd = 0.0
        request_count = 0
        status: BalanceState = "unconfigured"
        disabled = True
        disabled_reason = "未在 .env 中检测到 API_KEY 或 OPENAI_API_KEY"

        if configured and bucket is not None:
            entries = bucket["entries"]
            request_count = len(entries)
            tracked_used = _sum_entries_cost(entries)
            offset_applies = (
                not config.used_offset_month or config.used_offset_month == period.month
            )
            offset_used = round(config.used_offset_usd if offset_applies else 0.0, 6)
            used_usd = round(tracked_used + offset_used, 6)
            raw_remaining = config.monthly_budget_usd - used_usd
            remaining_usd = round(max(0.0, raw_remaining), 6)

            if raw_remaining <= config.disable_threshold_usd:
                status = "disabled"
                disabled = True
                disabled_reason = (
                    f"当前 Key 估算余额 (${remaining_usd:.2f}) 已低于或等于禁用阈值 "
                    f"(${config.disable_threshold_usd:.2f})，已暂停生图，将于 {period.next_reset_iso} 自动重置"
                )
            elif raw_remaining <= config.warn_threshold_usd:
                status = "warn"
                disabled = False
                disabled_reason = ""
            else:
                status = "ok"
                disabled = False
                disabled_reason = ""

        return {
            "configured": configured,
            "key_fingerprint": key_fp if configured else "",
            "billing_month": period.month,
            "timezone": period.timezone_name,
            "next_reset_at": period.next_reset_iso,
            "monthly_budget_usd": round(config.monthly_budget_usd, 6),
            "tracked_used_usd": tracked_used,
            "offset_used_usd": offset_used,
            "used_usd": used_usd,
            "remaining_usd": remaining_usd,
            "warn_threshold_usd": round(config.warn_threshold_usd, 6),
            "disable_threshold_usd": round(config.disable_threshold_usd, 6),
            "status": status,
            "disabled": disabled,
            "disabled_reason": disabled_reason,
            "request_count": request_count,
            "is_estimated": True,
        }

    def get_status(self, api_key: str) -> BalanceStatus:
        with self._lock:
            config = self._config_loader()
            period = resolve_billing_period(self._now_fn(), config.timezone_name)
            key_fp = compute_key_fingerprint(api_key)
            bucket = self._load_or_init_bucket(key_fp, period) if key_fp else None
            return self._build_status(
                api_key=api_key,
                config=config,
                period=period,
                bucket=bucket,
            )

    def record_charge(
        self,
        api_key: str,
        *,
        item_id: str,
        model: str,
        cost_usd: float,
        cost_source: catalog.CostSource,
        created_at: int,
    ) -> BalanceStatus:
        with self._lock:
            config = self._config_loader()
            period = resolve_billing_period(self._now_fn(), config.timezone_name)
            key_fp = compute_key_fingerprint(api_key)
            if not key_fp:
                return self._build_status(
                    api_key=api_key,
                    config=config,
                    period=period,
                    bucket=None,
                )
            bucket = self._load_or_init_bucket(key_fp, period)
            entries = bucket["entries"]
            if not any(entry.get("item_id") == item_id for entry in entries):
                entries.append(
                    {
                        "item_id": item_id,
                        "model": model,
                        "cost_usd": round(max(0.0, float(cost_usd)), 6),
                        "cost_source": cost_source,
                        "created_at": int(created_at),
                    }
                )
                bucket["tracked_used_usd"] = _sum_entries_cost(entries)
                atomic_write_json(self._bucket_path(key_fp, period.month), bucket)
            return self._build_status(
                api_key=api_key,
                config=config,
                period=period,
                bucket=bucket,
            )
