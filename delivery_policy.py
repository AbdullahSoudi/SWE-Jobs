"""Pure delivery-state decisions shared by the queue and SQLite persistence.

Keep retry timing, topic readiness, and job-level status aggregation together.
This module does not open databases, contact Telegram, or read runtime settings.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from freshness import ensure_utc, iso_utc


@dataclass(frozen=True)
class DeliveryTransition:
    outcome: str
    status: str
    sent_at: str | None
    next_attempt_at: str | None


def parse_delivery_time(value: str) -> datetime:
    text = (value or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return ensure_utc(datetime.fromisoformat(text))


def retry_timestamp(received_at: datetime, delay_seconds: int) -> str:
    """Round up to stored second precision so cooldowns never end early."""
    deadline = received_at + timedelta(seconds=delay_seconds)
    if deadline.microsecond:
        deadline += timedelta(seconds=1)
    return iso_utc(deadline)


def delivery_transition(
    outcome: str,
    received_at: datetime,
    *,
    retry_after_s: int | None = None,
) -> DeliveryTransition:
    """Translate a transport outcome into the durable per-topic state."""
    normalized = (outcome or "RETRYABLE").upper()
    if normalized == "SENT":
        return DeliveryTransition(normalized, "sent", iso_utc(received_at), None)
    if normalized in {"RATE_LIMITED", "RETRYABLE"}:
        wait_seconds = max(1, int(retry_after_s or 60)) if normalized == "RATE_LIMITED" else 60
        return DeliveryTransition(normalized, "retry_wait", None, retry_timestamp(received_at, wait_seconds))
    status = {
        "UNKNOWN": "unknown",
        "CONFIG_ERROR": "config_error",
        "EXPIRED": "expired",
    }.get(normalized, "failed_permanent")
    return DeliveryTransition(normalized, status, None, None)


def topic_ready(state: dict | None, reference_time: datetime) -> bool:
    if not state:
        return True
    status = str(state.get("status") or "queued")
    if status == "queued":
        return True
    if status != "retry_wait":
        return False
    next_attempt = state.get("next_attempt_at")
    if not next_attempt:
        return True
    return parse_delivery_time(str(next_attempt)) <= reference_time


def aggregate_delivery_status(target_topics: list[str], states: dict[str, dict]) -> str:
    """Derive the job-level status from durable per-topic delivery rows."""
    if not target_topics:
        return "skipped"
    statuses = [str((states.get(topic) or {}).get("status") or "queued") for topic in target_topics]
    if all(status == "sent" for status in statuses):
        return "sent"
    if all(status == "expired" for status in statuses):
        return "expired"

    has_sent = any(status == "sent" for status in statuses)
    has_retryable = any(status in {"queued", "retry_wait", "sending"} for status in statuses)
    if has_retryable:
        return "partial" if has_sent else "retry"

    if any(status == "unknown" for status in statuses):
        return "partial_failed" if has_sent else "unknown"

    return "partial_failed" if has_sent else "failed"
