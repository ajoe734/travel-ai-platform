from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from common import parse_iso_utc


class FailureKind(str, Enum):
    AUTH = "auth"
    QUOTA_TERMINAL = "quota_terminal"
    CAPACITY = "capacity"
    TRANSIENT = "transient"
    UNKNOWN_CRITICAL = "unknown_critical"
    TERMINAL = "terminal"


@dataclass(frozen=True)
class FailureDecision:
    kind: FailureKind
    transient: bool
    label: str

    def as_mapping(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "transient": self.transient,
            "label": self.label,
        }


AUTH_MARKERS = frozenset(
    {
        "status: 401",
        "unauthorized",
        "authentication",
        "authentication_error",
        "failed to authenticate",
        "invalid authentication credentials",
        "auth failed",
        "invalid api key",
        "token_invalidated",
        "refresh_token_reused",
        "authentication token has been invalidated",
        "refresh_token_invalidated",
        "refresh token was revoked",
        "access token could not be refreshed",
        "forbidden",
        "permission denied",
        "ineligibletiererror",
        "not eligible for gemini code assist",
        "not eligible for antigravity",
        "eligibility check failed",
        "restricted_dasher_user",
    }
)


def is_model_group_quota_error(reason: str) -> bool:
    # Match the complete provider message, never prose quoting a rejection.
    return re.fullmatch(
        r"(?:Error:[ \t]*)?Model quota exhausted for [a-z0-9_-]+ group[.]?",
        reason.strip(), re.IGNORECASE,
    ) is not None


QUOTA_TERMINAL_MARKERS = frozenset(
    {
        "quota_exhausted",
        "terminalquotaerror",
        "you have exhausted your capacity",
        "exhausted your capacity",
        "status: 402",
        "you have no quota",
        "no quota remaining",
        "payment required",
        "free daily quota has been reached",
        "oauth quota exceeded",
        "daily quota",
        "individual quota reached",
        "hit your usage limit",
        "hit your chatgpt usage limit",
        "exceeded your monthly quota",
    }
)
CAPACITY_MARKERS = frozenset(
    {
        "status: 429",
        "resource_exhausted",
        "rate limit",
        "rate limited",
        "hit your limit",
        "no capacity available",
        "is at capacity",
        "retryablequotaerror",
    }
)
UNKNOWN_CRITICAL_MARKERS = frozenset(
    {"an unexpected critical error occurred", "[object object]"}
)
# Transport-layer outages that providers sometimes report through an
# auth-shaped message. The Antigravity CLI, for example, wraps a failed
# quota-summary fetch as "Eligibility check failed: ... UNAVAILABLE (code 503)",
# which matches AUTH_MARKERS and would otherwise pause the lane permanently.
SERVER_UNAVAILABLE_MARKERS = frozenset(
    {
        "bad gateway",
        "gateway timeout",
        "gateway time-out",
        "service unavailable",
        "service is currently unavailable",
        "service is temporarily unavailable",
        "currently unavailable",
        "temporarily unavailable",
        "server overloaded",
        "deadline exceeded",
    }
)
# Providers write the status code every which way -- "UNAVAILABLE (code 503)",
# "status: 502", but also bare forms like "502 Bad Gateway" or "Error 504" with
# no prefix at all. Match the standalone code instead of enumerating prefixes,
# and reject word/dot neighbours so request ids ("abc502def"), versions
# ("1.502"), and longer numbers ("5031") do not look like an outage.
SERVER_UNAVAILABLE_CODE_PATTERN = re.compile(r"(?<![\w.])50[234](?![\w.])")

LOCAL_TZ = ZoneInfo("Asia/Taipei")
ISO_RESET_HINT_PATTERN = re.compile(
    r"\b(?:retry time(?: of)?|retry at|resets?(?: at)?)\s+"
    r"(?P<iso>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)\b",
    re.IGNORECASE,
)
HUMAN_RESET_HINT_PATTERN = re.compile(
    # Providers write the day with an ordinal suffix and use "try again at" as
    # often as "retry at" (codex: "try again at Jul 31st, 2026 5:28 AM"), and the
    # comma after the day is optional. 6k+ occurrences in 4 days of logs went
    # unparsed before these were allowed.
    r"\b(?:retry time(?: of)?|retry at|try again at|resets?(?: at)?)\s+"
    r"(?P<month>[A-Z][a-z]+)\s+"
    r"(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*"
    r"(?:(?P<year>\d{4})\s*,?\s+)?"
    r"(?P<hour>\d{1,2})"
    r"(?::(?P<minute>\d{2}))?\s*"
    r"(?P<ampm>[AaPp])\.?\s*[Mm]\.?"
    r"(?:\s*\(?(?P<tz>UTC|GMT)\)?)?",
    re.IGNORECASE,
)
# Duration form, which is what the Antigravity CLI and several web consoles emit:
#   "Resets in 29h35m13s"  "Resets in 5m3s"  "refreshes in 1 day, 5 hours"
# pi approximates its ChatGPT reset: "Try again in ~42 min."
# These are relative to when the failure was observed, so they resolve against
# ``paused_at`` when the caller supplies it.
DURATION_RESET_HINT_PATTERN = re.compile(
    r"\b(?:resets?|refreshes?|retry|try again)\s+in\s+~?"
    r"(?P<body>\d+\s*(?:d(?:ays?)?|h(?:ours?|rs?)?|m(?:in(?:ute)?s?)?|s(?:ec(?:ond)?s?)?)"
    r"(?:[\s,]*\d+\s*(?:d(?:ays?)?|h(?:ours?|rs?)?|m(?:in(?:ute)?s?)?|s(?:ec(?:ond)?s?)?))*)",
    re.IGNORECASE,
)
_DURATION_UNIT_PATTERN = re.compile(
    r"(\d+)\s*(d(?:ays?)?|h(?:ours?|rs?)?|m(?:in(?:ute)?s?)?|s(?:ec(?:ond)?s?)?)",
    re.IGNORECASE,
)
_DURATION_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _parse_duration_seconds(body: str) -> int | None:
    """Sum a compact duration like '29h35m13s' or '1 day, 5 hours' into seconds."""
    total = 0
    matched = False
    for value, unit in _DURATION_UNIT_PATTERN.findall(body):
        try:
            amount = int(value)
        except ValueError:
            continue
        total += amount * _DURATION_UNIT_SECONDS[unit[0].lower()]
        matched = True
    return total if matched and total > 0 else None


def _is_transport_outage(normalized: str) -> bool:
    return any(
        marker in normalized for marker in SERVER_UNAVAILABLE_MARKERS
    ) or bool(SERVER_UNAVAILABLE_CODE_PATTERN.search(normalized))


def retry_settings(
    config: Mapping[str, Any], provider: str | None
) -> dict[str, Any]:
    retry = dict(config.get("worker_retry", {}) or {})
    if provider:
        retry.update(
            (config.get("providers", {}).get(provider, {}).get("retry", {}) or {})
        )
    retry.setdefault("enabled", True)
    retry.setdefault("max_attempts", 5)
    retry.setdefault("backoff_schedule_seconds", [5, 15, 30, 60, 120])
    retry.setdefault("jitter_seconds", 3)
    retry.setdefault("capacity_pause_seconds", 300)
    retry.setdefault(
        "transient_error_patterns",
        [
            "429",
            "resource_exhausted",
            "rate limit",
            "rate limited",
            "timed out",
            "etimedout",
            "econnreset",
            "temporarily unavailable",
            "try again later",
            "server overloaded",
            "deadline exceeded",
        ],
    )
    retry.setdefault("fallback_mode", "file_inbox")
    return retry


def _rejected_rate_limit_info(reason: str | None) -> dict[str, Any] | None:
    """Read the provider event itself, never JSON quoted in another event."""
    try:
        payload = json.loads(str(reason or ""))
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or payload.get("type") != "rate_limit_event":
        return None
    info = payload.get("rate_limit_info")
    if not isinstance(info, dict) or info.get("status") != "rejected":
        return None
    return info



def infer_rejected_rate_limit_resume_at(reason: str | None) -> float | None:
    """Only a native rejected event may override the terminal fallback floor."""
    info = _rejected_rate_limit_info(reason)
    if info is None:
        return None
    reset = info.get("resetsAt")
    if isinstance(reset, (int, float)) and not isinstance(reset, bool):
        if 0 < reset < 253402300800:  # finite epoch seconds, before year 10000
            return float(reset)
    return None


def classify_failure(
    config: Mapping[str, Any], worker: Mapping[str, Any], reason: str | None
) -> FailureDecision:
    provider = str(worker.get("provider") or worker.get("agent_id") or "").strip().lower()
    normalized = str(reason or "").lower()
    rate_info = _rejected_rate_limit_info(reason)
    if rate_info is not None:
        if str(rate_info.get("rateLimitType") or "") in {"five_hour", "seven_day"}:
            return FailureDecision(FailureKind.QUOTA_TERMINAL, False, "quota/terminal")
        return FailureDecision(FailureKind.CAPACITY, True, "capacity/429")
    transient_patterns = [
        str(pattern).lower()
        for pattern in retry_settings(config, str(worker.get("provider") or "")).get(
            "transient_error_patterns", []
        )
    ]

    # A transport-layer outage is retryable even when the provider phrases it as
    # an eligibility or permission failure. Check it first so a one-off 503 does
    # not land in the auth bucket, which never auto-expires. Quota exhaustion
    # still wins, since that is a real terminal state regardless of transport.
    if is_model_group_quota_error(normalized) or any(
        marker in normalized for marker in QUOTA_TERMINAL_MARKERS
    ):
        return FailureDecision(FailureKind.QUOTA_TERMINAL, False, "quota/terminal")
    if _is_transport_outage(normalized):
        return FailureDecision(FailureKind.CAPACITY, True, "capacity/unavailable")
    if any(marker in normalized for marker in CAPACITY_MARKERS):
        return FailureDecision(FailureKind.CAPACITY, True, "capacity/429")
    if any(marker in normalized for marker in AUTH_MARKERS):
        return FailureDecision(FailureKind.AUTH, False, "auth")
    if provider == "gemini" and any(
        marker in normalized for marker in UNKNOWN_CRITICAL_MARKERS
    ):
        return FailureDecision(
            FailureKind.UNKNOWN_CRITICAL, False, "unknown critical error"
        )
    if any(pattern in normalized for pattern in transient_patterns):
        return FailureDecision(FailureKind.TRANSIENT, True, "transient")
    if any(marker in normalized for marker in UNKNOWN_CRITICAL_MARKERS):
        return FailureDecision(
            FailureKind.UNKNOWN_CRITICAL, False, "unknown critical error"
        )
    return FailureDecision(FailureKind.TERMINAL, False, "terminal")


def _parse_month(value: str) -> int | None:
    for fmt in ("%b", "%B"):
        try:
            return datetime.strptime(value.strip(), fmt).month
        except ValueError:
            continue
    return None


def infer_pause_resume_at(
    reason: str | None, *, paused_at: datetime | None = None
) -> float | None:
    text = str(reason or "").strip()
    if not text:
        return None

    rate_info = _rejected_rate_limit_info(text)
    if rate_info is not None:
        # This is the reset of the rejected window. A later, non-exhausted
        # unifiedWindows entry must not extend the pause to a different limit.
        return infer_rejected_rate_limit_resume_at(text)

    iso_match = ISO_RESET_HINT_PATTERN.search(text)
    if iso_match:
        parsed = parse_iso_utc(iso_match.group("iso"))
        if parsed is not None:
            return parsed.timestamp()

    # Duration hints ("Resets in 29h35m13s") are relative to the moment the
    # failure was observed, so anchor them to paused_at when we have it.
    duration_match = DURATION_RESET_HINT_PATTERN.search(text)
    if duration_match:
        seconds = _parse_duration_seconds(duration_match.group("body"))
        if seconds is not None:
            anchor = paused_at or datetime.now(timezone.utc)
            return (anchor + timedelta(seconds=seconds)).timestamp()

    match = HUMAN_RESET_HINT_PATTERN.search(text)
    if not match:
        return None
    month = _parse_month(match.group("month"))
    if month is None:
        return None
    hour = int(match.group("hour")) % 12
    if str(match.group("ampm") or "").lower() == "p":
        hour += 12
    tz_name = str(match.group("tz") or "").upper()
    tzinfo = timezone.utc if tz_name in {"UTC", "GMT"} else LOCAL_TZ
    reference = (
        paused_at.astimezone(tzinfo) if paused_at is not None else datetime.now(tzinfo)
    )
    year_text = str(match.group("year") or "").strip()
    year = int(year_text) if year_text else reference.year
    try:
        parsed = datetime(
            year,
            month,
            int(match.group("day")),
            hour,
            int(match.group("minute") or 0),
            tzinfo=tzinfo,
        )
    except ValueError:
        return None
    if not year_text and parsed < reference - timedelta(days=180):
        try:
            parsed = parsed.replace(year=parsed.year + 1)
        except ValueError:
            return None
    return parsed.timestamp()
