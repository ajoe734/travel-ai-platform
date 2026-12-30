"""正式收件與回覆投遞共用的事件欄位驗證。"""
from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID


def validate_uuid(value: object, name: str) -> None:
    """僅驗證可解析性，保留事件與收據中的原始寫法。"""
    try:
        UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"{name} must be a UUID") from exc


def parse_required_timestamp(
    value: object, name: str, *, source: Literal["ingress", "delivery"],
) -> datetime:
    """保留來源的時區與錯誤契約，時間先後由呼叫端判斷。"""
    if type(value) is not str or (source == "ingress" and not value.strip()):
        raise ValueError(f"{name} must be an RFC3339 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{name} must be an RFC3339 timestamp") from exc
    if parsed.tzinfo is None:
        reason = "must include a timezone" if source == "ingress" else "must include timezone"
        raise ValueError(f"{name} {reason}")
    return parsed
