"""客訴決策規則。補救結果不能代替結案決定。"""
from datetime import datetime, timezone


def required(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} is required")
    return value.strip()


def response(value: bool | None) -> bool | None:
    if value is not None and type(value) is not bool:
        raise ValueError("customer_responded must be boolean or unknown")
    return value


def follow_up(unresolved_items: list[str], due_at: datetime) -> dict:
    if not isinstance(unresolved_items, list) or not unresolved_items:
        raise ValueError("follow-up requires unresolved_items")
    items = [required(item, "unresolved_items") for item in unresolved_items]
    if len(set(items)) != len(items):
        raise ValueError("duplicate unresolved_items")
    if not isinstance(due_at, datetime) or due_at.utcoffset() is None:
        raise ValueError("due_at must include a time zone")
    return {"unresolved_items": items, "due_at": due_at.astimezone(timezone.utc).isoformat()}


def resolution(reason: str, unresolved_items: list[str], customer_responded: bool | None,
               active_actions: list[str], now: datetime) -> dict:
    if unresolved_items != [] or active_actions:
        raise ValueError("unresolved_items or active remedies require follow-up")
    result = {"resolution_reason": required(reason, "resolution_reason"),
              "resolved_at": now.isoformat(), "unresolved_items": []}
    if response(customer_responded) is not None:
        result["customer_responded"] = customer_responded
    return result
