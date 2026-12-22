"""Credential/PII-redacting structured operation log envelope."""
from __future__ import annotations

import re
from typing import Any

SENSITIVE_KEYS = {
    "authorization", "cookie", "credential", "password", "secret", "token",
    "api_key", "card_number", "raw_payload", "traveler_name", "email", "phone",
    "audio", "audio_bytes", "recording", "recording_url", "transcript",
    "prompt", "model_output", "raw_model_output", "llm_response", "completion",
    "message_body", "pii",
}
_SENSITIVE_SUBSTRINGS = (
    "password", "secret", "token", "credential",
    "audio", "recording", "transcript", "prompt", "model_output", "llm_response",
)
ALLOWED_KEYS = {
    "tenant_id", "case_id", "work_id", "task_id", "attempt_id", "operation",
    "business_key", "environment", "correlation_id", "causation_id", "event",
    "outcome", "external_ref", "thread_id", "channel_session_id", "event_id",
    "owner_epoch", "operation_ref", "channel", "policy_version",
}
ENVIRONMENTS = frozenset({"MOCK", "TEST", "SANDBOX", "PRODUCTION"})

# 保留 UUID 與既有短代碼。日誌只接收單一識別碼，不接收自由文字或序列化內容。
_LOG_TOKEN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]*")


def _valid_log_value(key: str, value: Any) -> bool:
    if key == "owner_epoch":
        # 共用 OwnerRevision 以 0 表示尚未換手，排除 bool。
        return type(value) is int and value >= 0
    if type(value) is not str:
        return False
    if key == "environment":
        return value in ENVIRONMENTS
    return _LOG_TOKEN.fullmatch(value) is not None


def structured_operation_log(**fields: Any) -> dict[str, Any]:
    """Return a whitelisted, redacted log record suitable for an exporter."""
    record: dict[str, Any] = {}
    for key, value in fields.items():
        lowered = key.lower()
        if lowered in SENSITIVE_KEYS or any(part in lowered for part in _SENSITIVE_SUBSTRINGS):
            record[key] = "[REDACTED]"
        elif key in ALLOWED_KEYS and _valid_log_value(key, value):
            record[key] = value
    return record
