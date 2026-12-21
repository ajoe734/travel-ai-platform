from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.domain.failure_policy import is_model_group_quota_error


@dataclass(frozen=True)
class WorkerFailureSignal:
    reason: str
    source: str
    provider_pause_authorized: bool


WORKER_FAILURE_PATTERNS = (
    re.compile(r"^Error when talking to gemini api\b", re.IGNORECASE),
    re.compile(r"^Error authenticating:\s*IneligibleTierError\b", re.IGNORECASE),
    re.compile(r"^reasonCode:\s*['\"]?RESTRICTED_DASHER_USER\b", re.IGNORECASE),
    re.compile(r'"error"\s*:\s*"rate_limit"', re.IGNORECASE),
    re.compile(r'"type"\s*:\s*"rate_limit_event"', re.IGNORECASE),
    re.compile(
        r"^reason:\s*.*\b(terminalquotaerror|retryablequotaerror|quota_exhausted|"
        r"resource_exhausted|you have exhausted your capacity|no capacity available for model|"
        r"timed out|etimedout|econnreset|unauthorized)\b",
        re.IGNORECASE,
    ),
    re.compile(r"^status:\s*(401|429)\b", re.IGNORECASE),
    re.compile(r"\[API Error:\s*401\b", re.IGNORECASE),
    re.compile(r"\bAPI Error:\s*401\b", re.IGNORECASE),
    re.compile(r"\bFailed to authenticate\b", re.IGNORECASE),
    re.compile(r"\bauthentication_error\b", re.IGNORECASE),
    re.compile(r"\bInvalid authentication credentials\b", re.IGNORECASE),
    re.compile(
        r"^(?:reason|code|error|error_code|type):\s*['\"]?(?:token_invalidated|refresh_token_reused)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:Error:\s*)?(?:Your\s+)?authentication token has been invalidated\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bfailed to refresh token:\s*401\b", re.IGNORECASE),
    re.compile(r"\bresponses_websocket\b.*\bHTTP error:\s*401\b", re.IGNORECASE),
    re.compile(r"\brefresh_token_invalidated\b", re.IGNORECASE),
    re.compile(r"\brefresh token was revoked\b", re.IGNORECASE),
    re.compile(r"\baccess token could not be refreshed\b", re.IGNORECASE),
    re.compile(r'^Error:\s*Model\s+".+"\s+from --model flag is not available\.', re.IGNORECASE),
    re.compile(r"^402\b.*\byou have no quota\b", re.IGNORECASE),
    re.compile(
        r"^(?:error:\s*)?\b(?:you have no quota|no quota remaining|payment required)\b",
        re.IGNORECASE,
    ),
    re.compile(r"^(?:you(?:'ve| have)\s+)?hit your limit\b", re.IGNORECASE),
    re.compile(r"^Error:\s*Individual quota reached\b", re.IGNORECASE),
    re.compile(r"^Error:\s*Eligibility check failed\b", re.IGNORECASE),
    re.compile(r"\bnot eligible for Antigravity\b", re.IGNORECASE),
    # pi words the ChatGPT subscription wall "You have hit your ChatGPT usage limit".
    re.compile(r"\bhit your (?:chatgpt )?usage limit\b", re.IGNORECASE),
    re.compile(r"\bexceeded your monthly quota\b", re.IGNORECASE),
    re.compile(r"\b(?:selected )?model is at capacity\b", re.IGNORECASE),
    re.compile(r"^An unexpected critical error occurred", re.IGNORECASE),
    re.compile(r"^fatal:", re.IGNORECASE),
)
JSON_WORKER_FAILURE_PATTERN = re.compile(
    r"quota_exhausted|oauth quota exceeded|free daily quota has been reached|"
    r"you have no quota|no quota remaining|payment required|"
    r"you have exhausted your capacity|exhausted your capacity|resource_exhausted|"
    r"rate limit|rate limited|hit your limit|an unexpected critical error occurred|"
    r"permission denied|invalid api key|auth failed|failed to authenticate|"
    r"authentication_error|invalid authentication credentials|status:\s*401|"
    r"\[api error:\s*401\b|api error:\s*401\b|invalid access token|"
    r"token_invalidated|refresh_token_reused|authentication token has been invalidated|"
    r"refresh_token_invalidated|refresh token was revoked|access token could not be refreshed|"
    r"ineligibletiererror|not eligible for gemini code assist|restricted_dasher_user|"
    r"individual quota reached|hit your usage limit|exceeded your monthly quota|"
    r"not eligible for antigravity|eligibility check failed|model is at capacity",
    re.IGNORECASE,
)


def _iter_json_string_values(payload: Any) -> list[str]:
    values: list[str] = []
    if isinstance(payload, str):
        values.append(payload)
    elif isinstance(payload, dict):
        for key, item in payload.items():
            if key in {"thinking", "signature"}:
                continue
            values.extend(_iter_json_string_values(item))
    elif isinstance(payload, list):
        for item in payload:
            values.extend(_iter_json_string_values(item))
    return values


def _ignore_embedded_failure_line(stripped: str) -> bool:
    embedded_state_key = r"(?:summary|reason|last_error|last_failure_summary|next)"
    if stripped.startswith(("/bin/bash -lc ", "bash -lc ", "/bin/sh -c ", "sh -c ", "rg ", "grep ")):
        return True
    ignored_patterns = (
        r"^\d+\t",
        r"^\d+:\s+",
        r"^\d+-\s+",
        rf'^"{embedded_state_key}"\s*:',
        r"^(?:Error|error):\s*\{\s*[a-z]{2}\s*:",
        r"^\d+\.\s+",
        r"^[-*]\s+",
        r"^[-*]\s+`[^`]+`:",
        r"^(diff --git|index [0-9a-f]+\.\.[0-9a-f]+|@@|--- |\+\+\+ )",
        r"^[+-](?:\s|`|\*|$)",
        r"^[A-Za-z0-9_./-]+\.(?:md|json|jsonl|ya?ml|ts|tsx|js|jsx|py|sql|sh|log|txt):\d+[: -]",
    )
    if stripped.startswith("|") or any(re.match(pattern, stripped) for pattern in ignored_patterns):
        return True
    if stripped.startswith(("Reviewer note:", "Review Outcome:", "Impact On Consensus:", "Remaining Question:")):
        return True
    embedded_markers = (
        "current-work.md:",
        "shared L0",
        "machine truth",
        "task object `last_update=",
        "Auto-reassigned review from",
        "Auto-reassigned ownership from",
        "Owner finalized",
        "Handoff to ",
        "reviewer-routing",
    )
    return any(marker in stripped for marker in embedded_markers)


def _extract_failure_candidate(text: str) -> str | None:
    for line in reversed(text.splitlines() or [text]):
        stripped = line.strip()
        if not stripped or _ignore_embedded_failure_line(stripped):
            continue
        if any(pattern.search(stripped) for pattern in WORKER_FAILURE_PATTERNS):
            return stripped
        if JSON_WORKER_FAILURE_PATTERN.search(stripped) and re.match(
            r"^(reason:|status:|error:|fatal:|402\b|quota_exhausted\b|resource_exhausted\b|"
            r"token_invalidated\b|refresh_token_reused\b|oauth quota exceeded\b|"
            r"you(?:'ve| have)\s+hit your limit\b|an unexpected critical error occurred\b)",
            stripped,
            re.IGNORECASE,
        ):
            return stripped
    return None


def _captured_tool_log_line_indexes(lines: list[str]) -> set[int]:
    ignored: set[int] = set()
    in_exec_block = False
    in_final_response = False
    runtime_log_pattern = re.compile(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s+(?:DEBUG|INFO|WARN|ERROR)\b"
    )
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "tokens used":
            in_final_response = True
            ignored.add(index)
            continue
        if in_final_response:
            ignored.add(index)
            continue
        if stripped == "exec":
            in_exec_block = True
            ignored.add(index)
            continue
        if in_exec_block and runtime_log_pattern.match(stripped):
            in_exec_block = False
        if in_exec_block:
            ignored.add(index)
    return ignored


def _is_result_level_provider_blocker(candidate: str) -> bool:
    normalized = candidate.lower()
    markers = (
        "quota_exhausted",
        "resource_exhausted",
        "oauth quota exceeded",
        "free daily quota has been reached",
        "you have no quota",
        "no quota remaining",
        "payment required",
        "hit your limit",
        "exhausted your capacity",
        "no capacity available",
        "rate limit",
        "rate limited",
        "invalid api key",
        "failed to authenticate",
        "authentication_error",
        "invalid authentication credentials",
        "auth failed",
        "invalid access token",
        "token_invalidated",
        "refresh_token_reused",
        "authentication token has been invalidated",
        "[api error: 401",
        "api error: 401",
        "ineligibletiererror",
        "not eligible for gemini code assist",
        "restricted_dasher_user",
    )
    return any(marker in normalized for marker in markers)


def _is_antigravity_result_event(payload: dict[str, Any]) -> bool:
    """True only for agy's `--output-format stream-json` terminal event shape.

    Shape: `{"event": "result", "result": {"status": "ERROR"|"DONE", ...}}` --
    `result` must be a dict carrying a `status` key. Other providers/tools can
    reuse `{"event": "result", ...}` with an unrelated shape (a plain string,
    or a dict with no `status`, e.g. `{"error": "..."}`); those are not the
    agy schema and must fall through to generic detection instead of being
    swallowed as an (incorrectly) authoritative non-failure.
    """
    if payload.get("event") != "result":
        return False
    result = payload.get("result")
    return isinstance(result, dict) and "status" in result


def _detect_antigravity_result_signal(payload: dict[str, Any]) -> WorkerFailureSignal | None:
    """Recognize agy's `--output-format stream-json` terminal event.

    Shape: `{"event": "result", "result": {"status": "ERROR"|"DONE", ...}}`.
    This is a different schema from the Claude/Codex `{"type": "result", ...}`
    convention handled elsewhere in this module, and agy exits 0 even when the
    turn ended in a structured ERROR (e.g. an interrupted stream with an empty
    response and zero tokens), so process exit code alone cannot be trusted.

    Callers must guard this with `_is_antigravity_result_event` first; this
    function assumes `result` is already a dict with a `status` key.
    """
    result = payload.get("result")
    status = str(result.get("status") or "").strip().upper()
    if status not in {"ERROR", "FAILED"}:
        return None
    reason = str(result.get("error") or result.get("response") or "").strip()
    if not reason:
        reason = "Antigravity CLI stream ended with a structured ERROR result."
    # Agy omits "Error:" in its native quota error; response text is not
    # authoritative for this additional bare-error spelling.
    bare_quota_error = re.match(
        r"^Individual quota reached\b",
        str(result.get("error") or "").strip(),
        re.IGNORECASE,
    ) is not None
    authorized = (
        bare_quota_error
        or is_model_group_quota_error(str(result.get("error") or ""))
        or _is_result_level_provider_blocker(reason.lower())
        or _extract_failure_candidate(reason) is not None
    )
    return WorkerFailureSignal(reason, "antigravity_stream_result_error", authorized)


# `pi --mode json` event types (pi docs/json.md). Their string values carry the
# prompt, tool output and assistant text, so no pi event is a provider failure
# by content. Only the structured error fields read below are, and pi exits 0
# even when its run ended in one.
_PI_EVENT_TYPES = frozenset({
    "session", "agent_start", "agent_end", "agent_settled", "turn_start", "turn_end",
    "message_start", "message_update", "message_end",
    "tool_execution_start", "tool_execution_update", "tool_execution_end",
    "queue_update", "entry_appended", "session_info_changed", "thinking_level_changed",
    "compaction_start", "compaction_end", "auto_retry_start", "auto_retry_end",
    "summarization_retry_scheduled", "summarization_retry_attempt_start",
    "summarization_retry_finished", "extension_error",
})


def _is_pi_event(payload: dict[str, Any]) -> bool:
    return str(payload.get("type") or "") in _PI_EVENT_TYPES


def _pi_failure_signal(reason: str, source: str) -> WorkerFailureSignal:
    authorized = _is_result_level_provider_blocker(reason.lower()) or _extract_failure_candidate(reason) is not None
    return WorkerFailureSignal(reason, source, authorized)


def _detect_pi_event_signal(payload: dict[str, Any]) -> tuple[bool, WorkerFailureSignal | None]:
    """Read one pi event during a newest-first scan: (decides the scan, signal).

    The newest assistant `message_end` decides: a turn that ended normally is
    not overturned by an earlier failed attempt, and one that ended in "error"
    is the failure. `agent_end` with willRetry and `auto_retry_start` mean pi is
    still retrying, which must not stop a live worker; `auto_retry_end` with
    success false is the final failure after pi's retries ran out.
    """
    event_type = payload.get("type")
    if event_type == "auto_retry_start" or (event_type == "agent_end" and payload.get("willRetry")):
        return True, None
    if event_type == "auto_retry_end":
        if payload.get("success") is False:
            reason = str(payload.get("finalError") or "").strip() or "pi gave up after automatic retries."
            return True, _pi_failure_signal(reason, "pi_retry_exhausted")
        return False, None
    if event_type == "compaction_end":
        reason = str(payload.get("errorMessage") or "").strip()
        return False, (_pi_failure_signal(reason, "pi_compaction_error") if reason else None)
    if event_type != "message_end":
        return False, None
    message = payload.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return False, None
    stop_reason = str(message.get("stopReason") or "")
    if stop_reason == "error":
        reason = str(message.get("errorMessage") or "").strip() or "pi assistant turn ended with an error."
        return True, _pi_failure_signal(reason, "pi_assistant_error")
    if stop_reason == "aborted":
        reason = str(message.get("errorMessage") or "").strip() or "pi assistant turn was aborted."
        return True, WorkerFailureSignal(reason, "pi_assistant_aborted", False)
    return True, None


def _detect_json_worker_failure_signal(line: str) -> WorkerFailureSignal | None:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("ts"):
        return None
    if _is_antigravity_result_event(payload):
        return _detect_antigravity_result_signal(payload)
    if payload.get("event") == "step_update":
        step = payload.get("step_update")
        if isinstance(step, dict) and step.get("step_type") == "error_message":
            message = str(step.get("error_message") or "").strip()
            if is_model_group_quota_error(message):
                return WorkerFailureSignal(message, "antigravity_stream_error_message", True)
        if isinstance(step, dict) and step.get("step_type") in {
            "tool", "user_input", "agent_response",
        }:
            # Live scans must not attribute tool stdout, prompts, or quoted
            # failures to this provider. Native error_message steps and the
            # terminal result still pass through the failure detector.
            return None
    if payload.get("type") == "rate_limit_event":
        rate_info = payload.get("rate_limit_info") if isinstance(payload.get("rate_limit_info"), dict) else {}
        status = str(rate_info.get("status") or payload.get("status") or "").strip().lower()
        if status in {"allowed", "allowed_warning"}:
            return None
        detected = _extract_failure_candidate(line)
        return (
            WorkerFailureSignal(detected, "rate_limit_event", True)
            if detected
            else None
        )
    payload_type = str(payload.get("type") or "").strip().lower()
    if payload_type in {"assistant", "user"}:
        return None
    if payload_type in {"item.started", "item.updated", "item.completed"}:
        item = payload.get("item")
        # A worker inspecting another lane's limit must not pause itself.
        # Tool output and assistant reasoning are not provider failure events.
        if not isinstance(item, dict) or item.get("type") != "error":
            return None
    candidates = _iter_json_string_values(payload)
    candidates = [*candidates, line]
    for candidate in candidates:
        detected = _extract_failure_candidate(candidate.strip())
        if not detected:
            continue
        authorized = True
        source = "structured_json"
        if payload_type == "result":
            source = "json_result_error" if payload.get("is_error") else "json_result"
            authorized = bool(payload.get("is_error")) or _is_result_level_provider_blocker(detected)
        return WorkerFailureSignal(detected, source, authorized)
    return None


def detect_failure_signal_in_lines(lines: list[str]) -> WorkerFailureSignal | None:
    ignored_indexes = _captured_tool_log_line_indexes(lines)
    fallback: WorkerFailureSignal | None = None
    for index, line in reversed(list(enumerate(lines))):
        if index in ignored_indexes:
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("{"):
            try:
                payload = json.loads(stripped)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict) and _is_pi_event(payload):
                decides, detected = _detect_pi_event_signal(payload)
                if decides:
                    return detected
                fallback = fallback or detected
                continue
            if isinstance(payload, dict) and payload.get("type") == "result" and not payload.get("is_error"):
                detected = _detect_json_worker_failure_signal(stripped)
                if detected and _is_result_level_provider_blocker(detected.reason):
                    return detected
                return None
            if isinstance(payload, dict) and _is_antigravity_result_event(payload):
                # The terminal antigravity event is authoritative: a DONE/OK
                # status must not be overturned by an earlier noisy
                # step_update/error_message line, and an ERROR status must not
                # be masked by a later heuristic falling through past it. A
                # non-agy `event: result` shape (no dict `result.status`) is
                # not this schema and must fall through below instead.
                return _detect_antigravity_result_signal(payload)
            detected = _detect_json_worker_failure_signal(stripped)
            if detected:
                if "an unexpected critical error occurred" in detected.reason.lower():
                    fallback = fallback or detected
                    continue
                return detected
            if payload is not None:
                continue
        if '"ts":' in stripped and '"type":' in stripped:
            continue
        # Keep this out of the recursive JSON string scan (tool/response data).
        if is_model_group_quota_error(stripped):
            return WorkerFailureSignal(stripped, "raw_process_line", True)
        detected = _extract_failure_candidate(stripped)
        if detected:
            signal = WorkerFailureSignal(detected, "raw_process_line", True)
            if "an unexpected critical error occurred" in detected.lower():
                fallback = fallback or signal
                continue
            return signal
    return fallback


def detect_worker_failure_signal(worker: dict[str, Any]) -> WorkerFailureSignal | None:
    log_path_value = worker.get("log_path")
    if not log_path_value:
        return None
    log_path = Path(log_path_value)
    if not log_path.exists():
        return None
    try:
        lines = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    return detect_failure_signal_in_lines(lines)


def detect_worker_failure(worker: dict[str, Any]) -> str | None:
    signal = detect_worker_failure_signal(worker)
    return signal.reason if signal else None
