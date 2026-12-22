#!/usr/bin/env python3
"""Offline validator for Google design delivery receipts (FV1-INTERACTION-DESIGN-DEV-3 / DEV-4).

Validates a delivery receipt JSON manifest against the canonical design baseline in
`docs/ux/google-design-specification.md` and `docs/ux/google-design-review.md`.

Uses Python standard library only and performs no network requests. Input JSON is
parsed strictly via `parse_receipt_json`, rejecting duplicate object keys at every
nesting level (including escaped aliases) and non-standard numeric constants
(`NaN`, `Infinity`, `-Infinity`). It verifies manifest completeness, provenance
consistency, viewport/reflow declarations, local export file presence, external link
registration rules, and per-requirement status integrity. It never proves external URL
reachability, real-device usability, real Google design review, or V1-AT-047 / V1-AT-060
acceptance.

Exit codes:
  0  VALID_COMPLETE  Complete synthetic or real receipt passed structural checks
  1  REJECTED        Validation errors, unreadable/invalid/duplicate-key JSON, or baseline drift
  2  PENDING         Honest pending receipt with no deliverables yet
  3  PARTIAL         Valid partial delivery receipt with explicit gaps
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import urlsplit


REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SPEC_PATH = REPO_ROOT / "docs/ux/google-design-specification.md"
DEFAULT_REVIEW_PATH = REPO_ROOT / "docs/ux/google-design-review.md"

VERSION_RE = re.compile(r"版本：(Design Specification [0-9.]+)｜(\d{4}-\d{2}-\d{2})")
SPEC_UI_RE = re.compile(r"^### (UI-\d{2})｜(.+)$", re.MULTILINE)
SPEC_JOURNEY_RE = re.compile(r"^### (J-\d{2})｜(.+)$", re.MULTILINE)
SPEC_JOURNEY_SPLIT_RE = re.compile(r"(?=^### J-\d{2}｜)", re.MULTILINE)
SPEC_MAPPED_UI_RE = re.compile(r"^\*\*對應畫面：\*\*(.+)$", re.MULTILINE)
REVIEW_UI_ROW_RE = re.compile(r"^\|\s*(UI-\d{2})\s*\|", re.MULTILINE)
REVIEW_JOURNEY_ROW_RE = re.compile(r"^\|\s*(J-\d{2})\s*\|[^|]*\|([^|]*)\|", re.MULTILINE)
UI_ID_RE = re.compile(r"UI-\d{2}")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

DELIVERY_STATES = frozenset({"complete", "partial", "pending"})
DELIVERABLE_KINDS = frozenset({"local_export", "external_link"})
REVIEW_STATUSES = frozenset({"pending", "partial", "reviewed"})
ITEM_STATUSES = frozenset({"covered", "partial", "gap", "pending"})
ITEM_REVIEW_STATUSES = frozenset({"reviewed", "pending", "not_applicable"})

PLACEHOLDER_VALUES_LOWER = frozenset(
    {
        "tbd",
        "todo",
        "n/a",
        "待填",
        "待提供",
        "待產出",
        "待實際產出後填寫",
        "尚未指定",
        "尚未指定或執行",
    }
)

EXIT_CODES = {
    "VALID_COMPLETE": 0,
    "REJECTED": 1,
    "PENDING": 2,
    "PARTIAL": 3,
}

ACCEPTANCE_BOUNDARIES = {
    "offline_receipt_check_only": True,
    "network_access_performed": False,
    "external_links_reachability_verified": False,
    "v1_at_047_credited": False,
    "v1_at_060_credited": False,
    "real_device_and_design_review_required": True,
}


REDACTED_KEY_PLACEHOLDER = "<redacted_key>"

_KNOWN_VIEWPORT_KEYS = frozenset({"width", "height"})
_KNOWN_CLAIM_ITEM_KEYS = frozenset({"status", "credited"})
_KNOWN_REQUIREMENT_ITEM_KEYS = frozenset(
    {
        "id",
        "source_commit",
        "spec_version",
        "sample_data_version",
        "status",
        "review_status",
        "deliverable_ids",
        "states_covered",
        "gap",
        "notes",
    }
)

KNOWN_CONTRACT_OBJECT_KEYS: dict[tuple[str, ...], frozenset[str]] = {
    (): frozenset(
        {
            "delivery_state",
            "synthetic",
            "source_commit",
            "spec_version",
            "tool",
            "produced_date",
            "sample_data_version",
            "viewports",
            "differences",
            "changes_this_round",
            "review",
            "deliverables",
            "requirements",
            "v1_at_047_credited",
            "v1_at_060_credited",
            "external_acceptance_claims",
        }
    ),
    ("tool",): frozenset({"name", "version", "version_available", "version_unavailable_reason"}),
    ("viewports",): frozenset({"desktop", "narrow", "reflow_rules", "mobile_scaled_desktop_only"}),
    ("viewports", "desktop"): _KNOWN_VIEWPORT_KEYS,
    ("viewports", "narrow"): _KNOWN_VIEWPORT_KEYS,
    ("differences", "*"): frozenset({"summary", "description"}),
    ("review",): frozenset({"status", "reviewer", "reviewed_date", "actual_scope", "conclusion"}),
    ("deliverables", "*"): frozenset(
        {
            "id",
            "title",
            "kind",
            "path",
            "url",
            "access_conditions",
            "reachability_verified",
            "claims_accessible_offline",
            "source_commit",
            "spec_version",
            "sample_data_version",
            "produced_date",
            "states",
            "requirements",
        }
    ),
    ("requirements",): frozenset({"ui", "journeys"}),
    ("requirements", "ui", "*"): _KNOWN_REQUIREMENT_ITEM_KEYS,
    ("requirements", "journeys", "*"): _KNOWN_REQUIREMENT_ITEM_KEYS,
    ("external_acceptance_claims",): frozenset({"V1-AT-047", "V1-AT-060"}),
    ("external_acceptance_claims", "V1-AT-047"): _KNOWN_CLAIM_ITEM_KEYS,
    ("external_acceptance_claims", "V1-AT-060"): _KNOWN_CLAIM_ITEM_KEYS,
}


class BaselineError(ValueError):
    """Raised when the specification and review baseline cannot be parsed or drift."""


class ReceiptJsonError(ValueError):
    """Raised when receipt JSON input fails strict parsing or contains duplicate keys."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        self.errors = errors
        summary = "; ".join(err["message"] for err in errors) if errors else "Invalid receipt JSON"
        super().__init__(summary)


class _NonStandardJsonConstantError(ValueError):
    """Internal signal for rejecting NaN / Infinity / -Infinity numeric constants."""

    def __init__(self, token: str) -> None:
        self.token = token
        super().__init__(f"Non-standard JSON constant: {token}")


class _RawJsonObject:
    """Preserves ordered raw key-value pairs from json.loads before uniqueness checks."""

    __slots__ = ("pairs",)

    def __init__(self, pairs: list[tuple[str, Any]]) -> None:
        self.pairs = pairs


@dataclass(frozen=True)
class SpecBaseline:
    spec_version: str
    spec_date: str
    ui_ids: tuple[str, ...]
    ui_titles: dict[str, str]
    journey_ids: tuple[str, ...]
    journey_titles: dict[str, str]
    journey_ui_map: dict[str, tuple[str, ...]]


def _is_non_bool_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_placeholder(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() in PLACEHOLDER_VALUES_LOWER


def _is_valid_iso_date(value: Any) -> bool:
    if not isinstance(value, str) or not ISO_DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_valid_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA_RE.fullmatch(value))


def _is_valid_text_or_list(value: Any) -> bool:
    if _is_non_empty_str(value):
        return not _is_placeholder(value)
    if isinstance(value, list) and value:
        return all(_is_non_empty_str(item) and not _is_placeholder(item) for item in value)
    return False


def _has_placeholder_in_text_or_list(value: Any) -> bool:
    if _is_placeholder(value):
        return True
    if isinstance(value, list):
        return any(_is_placeholder(item) for item in value)
    return False


def _has_forbidden_raw_text_char(value: str) -> bool:
    """True if value contains a raw C0 control, DEL, or lone UTF-16 surrogate code point.

    None of these are rejected by plain `isinstance(value, str)` / non-empty checks, so a
    NUL/ESC/DEL byte or a lone surrogate (e.g. from a JSON `\\ud800` escape with no matching
    low surrogate) can slip through field-presence checks as "valid" text (FV1-INTERACTION-
    DESIGN-DEV-12, FV1-INTERACTION-DESIGN-DEV-13). A lone surrogate cannot be UTF-8 encoded,
    which otherwise only surfaces later as a `UnicodeEncodeError` when the report is printed
    or serialised with `--json`. Used for any text field (URL, access_conditions, ...) that
    is echoed verbatim into the report.
    """
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F or 0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def _is_valid_external_url(value: Any) -> bool:
    if not _is_non_empty_str(value):
        return False
    if any(ch.isspace() for ch in value):
        return False
    if _has_forbidden_raw_text_char(value):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    try:
        hostname = parts.hostname
        parts.port
    except ValueError:
        return False
    return bool(hostname)


def _error(code: str, location: str, message: str, **details: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code, "location": location, "message": message}
    if details:
        entry["details"] = details
    return entry


_UNENCODABLE_TEXT_PLACEHOLDER = "<值含不可編碼之孤立代理碼，已略去>"


def _has_lone_surrogate(value: str) -> bool:
    """True if value contains a raw UTF-16 lone surrogate code point.

    Unlike C0 control/DEL characters, a lone surrogate cannot be UTF-8 encoded at
    all, which is what actually crashes `print()`/`json.dumps(...).encode()` on
    report output. Control/DEL characters (e.g. a trailing `\\n`) encode fine and
    may legitimately need to be echoed back verbatim in an error's raw-value detail
    (see `_has_forbidden_raw_text_char`, which also rejects those for field
    *validity*, a stricter and separate concern from mere encodability).
    """
    return any(0xD800 <= ord(ch) <= 0xDFFF for ch in value)


def _sanitize_unencodable_report_text(value: Any) -> Any:
    """Recursively replace any string containing a lone surrogate with a placeholder.

    Most known unsafe input fields (url, local_export path, access_conditions) are
    already rejected before they reach the report and are never echoed back. This is
    the last line of defence for every other text field (e.g. a deliverable id used
    verbatim in error `details`, or a mismatched `spec_version`/`source_commit` value)
    that is not individually validated for character class before being placed into
    the report: such a field must still not raise `UnicodeEncodeError` when the report
    is printed or serialised with `--json` (FV1-INTERACTION-DESIGN-DEV-13). Legitimate
    non-BMP characters (which are single, valid code points in a Python `str`, not raw
    surrogate halves) are unaffected.
    """
    if isinstance(value, str):
        if _has_lone_surrogate(value):
            return _UNENCODABLE_TEXT_PLACEHOLDER
        return value
    if isinstance(value, dict):
        return {key: _sanitize_unencodable_report_text(val) for key, val in value.items()}
    if isinstance(value, list):
        return [_sanitize_unencodable_report_text(val) for val in value]
    return value


def _check_offline_boolean_claim_flag(
    errors: list[dict[str, Any]],
    container: dict[str, Any],
    key: str,
    location: str,
    *,
    invalid_type_code: str,
    invalid_type_message: str,
    forbidden_code: str,
    forbidden_message: str,
    **extra_details: Any,
) -> None:
    """Reject a boolean-only external-acceptance/access claim flag with a consistent contract.

    Mirrors the viewports.mobile_scaled_desktop_only contract (FV1-INTERACTION-DESIGN-DEV-9):
    checks field *presence* (not `value is True` alone), so any explicitly present
    non-boolean value (string "true"/"false", 1, 0, explicit null, [], {}) is structurally
    rejected instead of silently passing through. An omitted key keeps the original
    optional-field contract (no error).
    """
    if key not in container:
        return
    value = container[key]
    if not isinstance(value, bool):
        errors.append(
            _error(invalid_type_code, location, invalid_type_message, value=value, **extra_details)
        )
        return
    if value is True:
        errors.append(_error(forbidden_code, location, forbidden_message, **extra_details))


def _child_path_and_schema(
    parent: str,
    schema_path: tuple[str, ...] | None,
    key: str,
) -> tuple[str, tuple[str, ...] | None, bool]:
    """Return display path, nested schema path, and whether key is a known contract field."""
    is_known = schema_path is not None and key in KNOWN_CONTRACT_OBJECT_KEYS.get(schema_path, frozenset())
    if is_known:
        child_display = f"{parent}.{key}" if parent else key
        return child_display, schema_path + (key,), True
    child_display = (
        f"{parent}[{REDACTED_KEY_PLACEHOLDER}]" if parent else f"$[{REDACTED_KEY_PLACEHOLDER}]"
    )
    return child_display, None, False


def _index_path_and_schema(
    parent: str,
    schema_path: tuple[str, ...] | None,
    idx: int,
) -> tuple[str, tuple[str, ...] | None]:
    """Return display path and nested schema path for a JSON array element."""
    child_display = f"{parent}[{idx}]" if parent else f"$[{idx}]"
    child_schema = (schema_path + ("*",)) if schema_path is not None else None
    return child_display, child_schema


def _reject_nonstandard_json_constant(token: str) -> Any:
    raise _NonStandardJsonConstantError(token)


def _materialize_strict_json(root: Any) -> tuple[Any, list[dict[str, Any]]]:
    """Iteratively convert parsed JSON while rejecting duplicate keys at every object level."""
    errors: list[dict[str, Any]] = []
    result_slot: list[Any] = [None]
    # Stack items: (raw_value, display_path, schema_path, target_container, target_key_or_index)
    stack: list[
        tuple[Any, str, tuple[str, ...] | None, dict[str, Any] | list[Any], str | int]
    ] = [(root, "", (), result_slot, 0)]

    while stack:
        value, path, schema_path, container, slot_key = stack.pop()
        if isinstance(value, _RawJsonObject):
            out_dict: dict[str, Any] = {}
            container[slot_key] = out_dict

            counts: dict[str, int] = {}
            dup_order: list[str] = []
            seen: set[str] = set()
            child_entries: list[
                tuple[Any, str, tuple[str, ...] | None, dict[str, Any] | list[Any], str | int]
            ] = []

            for k, v in value.pairs:
                counts[k] = counts.get(k, 0) + 1
                if counts[k] == 2:
                    dup_order.append(k)
                child_loc, child_schema, _ = _child_path_and_schema(path, schema_path, k)
                if k not in seen:
                    seen.add(k)
                    out_dict[k] = None
                    child_entries.append((v, child_loc, child_schema, out_dict, k))
                else:
                    # Still inspect shadowed values so nested duplicate keys are reported too.
                    scratch: list[Any] = [None]
                    child_entries.append((v, child_loc, child_schema, scratch, 0))

            for dup_key in dup_order:
                dup_loc, _, is_known = _child_path_and_schema(path, schema_path, dup_key)
                if is_known:
                    errors.append(
                        _error(
                            "DUPLICATE_JSON_KEY",
                            dup_loc,
                            f"JSON 物件包含重複欄位 {dup_key!r}（出現 {counts[dup_key]} 次）；禁止以重複鍵覆蓋前值",
                            key=dup_key,
                            occurrences=counts[dup_key],
                        )
                    )
                else:
                    errors.append(
                        _error(
                            "DUPLICATE_JSON_KEY",
                            dup_loc,
                            f"JSON 物件包含重複的未知欄位（已遮蔽，出現 {counts[dup_key]} 次）；禁止以重複鍵覆蓋前值",
                            key=REDACTED_KEY_PLACEHOLDER,
                            key_redacted=True,
                            occurrences=counts[dup_key],
                        )
                    )

            for entry in reversed(child_entries):
                stack.append(entry)
        elif isinstance(value, list):
            out_list: list[Any] = [None] * len(value)
            container[slot_key] = out_list
            for idx in range(len(value) - 1, -1, -1):
                child_loc, child_schema = _index_path_and_schema(path, schema_path, idx)
                stack.append((value[idx], child_loc, child_schema, out_list, idx))
        else:
            container[slot_key] = value

    return result_slot[0], errors


def parse_receipt_json(raw_text: str, *, source_label: str = "$") -> Any:
    """Single strict JSON parsing entry point for design delivery receipts.

    Rejects syntax errors, non-standard numeric constants (NaN/Infinity/-Infinity),
    decode limits (such as Python's integer string digit limit without loosening it),
    excessive nesting, and duplicate object keys at any level (including Unicode-escaped
    aliases that decode to the same key name). Error messages never echo raw input or
    field values, and unknown duplicate keys (plus keys under unknown ancestors) are
    redacted in diagnostics.
    """
    if not isinstance(raw_text, str):
        raise ReceiptJsonError(
            [_error("INVALID_RECEIPT_INPUT", source_label, "清單原始內容必須為文字字串")]
        )
    try:
        parsed = json.loads(
            raw_text,
            object_pairs_hook=_RawJsonObject,
            parse_constant=_reject_nonstandard_json_constant,
        )
    except _NonStandardJsonConstantError as exc:
        raise ReceiptJsonError(
            [
                _error(
                    "INVALID_RECEIPT_INPUT",
                    source_label,
                    f"清單 JSON 不可包含非標準數值常數：{exc.token}",
                    constant=exc.token,
                )
            ]
        ) from None
    except json.JSONDecodeError as exc:
        raise ReceiptJsonError(
            [
                _error(
                    "INVALID_RECEIPT_INPUT",
                    source_label,
                    f"清單 JSON 語法錯誤（第 {exc.lineno} 行第 {exc.colno} 欄）：{exc.msg}",
                    line=exc.lineno,
                    column=exc.colno,
                )
            ]
        ) from None
    except ValueError:
        raise ReceiptJsonError(
            [
                _error(
                    "INVALID_RECEIPT_INPUT",
                    source_label,
                    "清單 JSON 數值超過安全解碼限制",
                )
            ]
        ) from None
    except RecursionError:
        raise ReceiptJsonError(
            [_error("INVALID_RECEIPT_INPUT", source_label, "清單 JSON 巢狀層數超過安全上限")]
        ) from None

    materialized, dup_errors = _materialize_strict_json(parsed)
    if dup_errors:
        raise ReceiptJsonError(dup_errors)
    return materialized


def load_baseline(
    spec_path: Path = DEFAULT_SPEC_PATH,
    review_path: Path = DEFAULT_REVIEW_PATH,
) -> SpecBaseline:
    """Load and cross-check UI-01..23 and J-01..16 baseline from spec and review docs."""
    try:
        spec_text = spec_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BaselineError(f"Cannot read specification file {spec_path}: {exc}") from exc
    try:
        review_text = review_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BaselineError(f"Cannot read review file {review_path}: {exc}") from exc

    spec_ver_match = VERSION_RE.search(spec_text)
    if not spec_ver_match:
        raise BaselineError(f"Missing version header in {spec_path}")
    review_ver_match = VERSION_RE.search(review_text)
    if not review_ver_match:
        raise BaselineError(f"Missing version header in {review_path}")

    spec_version, spec_date = spec_ver_match.groups()
    review_version, review_date = review_ver_match.groups()
    if spec_version != review_version:
        raise BaselineError(
            f"Version mismatch between spec ({spec_version}) and review ({review_version})"
        )
    if spec_date != review_date:
        raise BaselineError(
            f"Version date mismatch between spec ({spec_date}) and review ({review_date})"
        )

    spec_ui_matches = SPEC_UI_RE.findall(spec_text)
    if not spec_ui_matches:
        raise BaselineError(f"No UI headings found in {spec_path}")
    spec_ui_ids = tuple(ui_id for ui_id, _ in spec_ui_matches)
    if len(spec_ui_ids) != len(set(spec_ui_ids)):
        raise BaselineError(f"Duplicate UI headings found in {spec_path}: {spec_ui_ids}")
    ui_titles = {ui_id: title.strip() for ui_id, title in spec_ui_matches}

    review_ui_ids = tuple(REVIEW_UI_ROW_RE.findall(review_text))
    if review_ui_ids != spec_ui_ids:
        missing = sorted(set(spec_ui_ids) - set(review_ui_ids))
        extra = sorted(set(review_ui_ids) - set(spec_ui_ids))
        raise BaselineError(
            "UI baseline mismatch between spec and review "
            f"(spec={len(spec_ui_ids)}, review={len(review_ui_ids)}, "
            f"missing_in_review={missing}, extra_in_review={extra})"
        )

    spec_j_matches = SPEC_JOURNEY_RE.findall(spec_text)
    if not spec_j_matches:
        raise BaselineError(f"No journey headings found in {spec_path}")
    spec_j_ids = tuple(j_id for j_id, _ in spec_j_matches)
    if len(spec_j_ids) != len(set(spec_j_ids)):
        raise BaselineError(f"Duplicate journey headings found in {spec_path}: {spec_j_ids}")
    journey_titles = {j_id: title.strip() for j_id, title in spec_j_matches}

    journey_ui_map: dict[str, tuple[str, ...]] = {}
    for block in SPEC_JOURNEY_SPLIT_RE.split(spec_text)[1:]:
        head = SPEC_JOURNEY_RE.match(block)
        if not head:
            continue
        j_id = head.group(1)
        mapped_match = SPEC_MAPPED_UI_RE.search(block)
        if not mapped_match:
            raise BaselineError(f"Missing '**對應畫面：**' line for {j_id} in {spec_path}")
        mapped_uis = tuple(dict.fromkeys(UI_ID_RE.findall(mapped_match.group(1))))
        unknown_mapped = sorted(set(mapped_uis) - set(spec_ui_ids))
        if not mapped_uis or unknown_mapped:
            raise BaselineError(
                f"Invalid mapped UIs for {j_id} in {spec_path}: {mapped_uis} (unknown={unknown_mapped})"
            )
        journey_ui_map[j_id] = mapped_uis

    review_j_matches = REVIEW_JOURNEY_ROW_RE.findall(review_text)
    review_j_ids = tuple(j_id for j_id, _ in review_j_matches)
    if review_j_ids != spec_j_ids:
        missing = sorted(set(spec_j_ids) - set(review_j_ids))
        extra = sorted(set(review_j_ids) - set(spec_j_ids))
        raise BaselineError(
            "Journey baseline mismatch between spec and review "
            f"(spec={len(spec_j_ids)}, review={len(review_j_ids)}, "
            f"missing_in_review={missing}, extra_in_review={extra})"
        )

    for j_id, mapped_col in review_j_matches:
        review_mapped_set = set(UI_ID_RE.findall(mapped_col))
        spec_mapped_set = set(journey_ui_map[j_id])
        if review_mapped_set != spec_mapped_set:
            raise BaselineError(
                f"Journey {j_id} UI mapping mismatch: "
                f"spec={sorted(spec_mapped_set)}, review={sorted(review_mapped_set)}"
            )

    return SpecBaseline(
        spec_version=spec_version,
        spec_date=spec_date,
        ui_ids=spec_ui_ids,
        ui_titles=ui_titles,
        journey_ids=spec_j_ids,
        journey_titles=journey_titles,
        journey_ui_map=journey_ui_map,
    )


def _check_required_text(
    errors: list[dict[str, Any]],
    value: Any,
    location: str,
    missing_code: str,
    label: str,
) -> bool:
    if _is_placeholder(value):
        errors.append(
            _error("PLACEHOLDER_VALUE", location, f"{label} 不可使用佔位字樣：{value!r}")
        )
        return False
    if not _is_non_empty_str(value):
        errors.append(_error(missing_code, location, f"缺少有效的{label}"))
        return False
    return True


def _check_text_or_list(
    errors: list[dict[str, Any]],
    value: Any,
    location: str,
    missing_code: str,
    label: str,
) -> bool:
    if _has_placeholder_in_text_or_list(value):
        errors.append(
            _error("PLACEHOLDER_VALUE", location, f"{label} 不可包含佔位字樣")
        )
        return False
    if not _is_valid_text_or_list(value):
        errors.append(_error(missing_code, location, f"缺少有效的{label}"))
        return False
    return True


def _check_local_export_path(
    errors: list[dict[str, Any]],
    rel_path_str: str,
    location: str,
    repo_root_resolved: Path,
) -> None:
    """Single validation entry point for a local_export deliverable path.

    Replaces unguarded `Path.resolve()` / `is_relative_to()` / `is_file()` / `stat()`
    calls: any invalid path (e.g. an embedded NUL byte) or filesystem-level failure
    (resolution loop, permission error, name-too-long, etc.) is rejected with a
    stable error code instead of letting the underlying exception escape. The
    offending field's raw value is never echoed in the message or details: it may
    contain unencodable code points (e.g. a lone surrogate) that would crash report
    serialisation downstream, or content that must not be reflected back verbatim.
    `location` already identifies which deliverable and field failed.
    """
    try:
        rel_path = Path(rel_path_str)
    except ValueError:
        errors.append(
            _error(
                "INVALID_LOCAL_DELIVERABLE_PATH",
                location,
                "本機匯出檔案路徑格式無效",
            )
        )
        return

    if rel_path.is_absolute():
        errors.append(
            _error(
                "DELIVERABLE_PATH_ESCAPES_ROOT",
                location,
                "本機匯出路徑必須為相對路徑",
            )
        )
        return

    try:
        resolved = (repo_root_resolved / rel_path).resolve()
        is_within_root = resolved.is_relative_to(repo_root_resolved)
    except (ValueError, OSError, RuntimeError):
        errors.append(
            _error(
                "INVALID_LOCAL_DELIVERABLE_PATH",
                location,
                "本機匯出檔案路徑無法解析",
            )
        )
        return

    if not is_within_root:
        errors.append(
            _error(
                "DELIVERABLE_PATH_ESCAPES_ROOT",
                location,
                "本機匯出路徑超出 repo root",
            )
        )
        return

    try:
        is_file = resolved.is_file()
    except (ValueError, OSError):
        errors.append(
            _error(
                "INVALID_LOCAL_DELIVERABLE_PATH",
                location,
                "本機匯出檔案無法查核（檔案系統錯誤）",
            )
        )
        return

    if not is_file:
        errors.append(
            _error(
                "MISSING_LOCAL_DELIVERABLE_FILE",
                location,
                "本機匯出檔案不存在",
            )
        )
        return

    try:
        size = resolved.stat().st_size
    except (ValueError, OSError):
        errors.append(
            _error(
                "INVALID_LOCAL_DELIVERABLE_PATH",
                location,
                "本機匯出檔案無法查核（檔案系統錯誤）",
            )
        )
        return

    if size == 0:
        errors.append(
            _error(
                "EMPTY_LOCAL_DELIVERABLE_FILE",
                location,
                "本機匯出檔案為空檔（0 bytes）",
            )
        )


def _validate_viewport(
    errors: list[dict[str, Any]],
    viewport: Any,
    location: str,
    missing_code: str,
    label: str,
    *,
    min_width: int | None = None,
    max_width: int | None = None,
) -> tuple[int, int] | None:
    if viewport is None:
        errors.append(_error(missing_code, location, f"缺少{label}尺寸"))
        return None
    if not isinstance(viewport, dict):
        errors.append(_error("INVALID_VIEWPORT", location, f"{label}尺寸必須為物件"))
        return None
    width = viewport.get("width")
    height = viewport.get("height")
    if not _is_non_bool_int(width) or not _is_non_bool_int(height):
        errors.append(
            _error(
                "INVALID_VIEWPORT",
                location,
                f"{label}的 width 與 height 必須為整數（不可為布林值）",
                width=width,
                height=height,
            )
        )
        return None
    if width <= 0 or height <= 0:
        errors.append(
            _error(
                "INVALID_VIEWPORT",
                location,
                f"{label}尺寸必須大於 0",
                width=width,
                height=height,
            )
        )
        return None
    if min_width is not None and width < min_width:
        errors.append(
            _error(
                "INVALID_VIEWPORT",
                location,
                f"{label}寬度至少需為 {min_width}px，目前為 {width}px",
                width=width,
                min_width=min_width,
            )
        )
        return None
    if max_width is not None and width > max_width:
        errors.append(
            _error(
                "INVALID_VIEWPORT",
                location,
                f"{label}寬度不得超過 {max_width}px，目前為 {width}px",
                width=width,
                max_width=max_width,
            )
        )
        return None
    return (width, height)


def _check_external_acceptance_claims(
    receipt: dict[str, Any], errors: list[dict[str, Any]]
) -> None:
    for key in ("v1_at_047_credited", "v1_at_060_credited"):
        _check_offline_boolean_claim_flag(
            errors,
            receipt,
            key,
            key,
            invalid_type_code="INVALID_EXTERNAL_ACCEPTANCE_CLAIM_FLAG",
            invalid_type_message=f"{key} 如提供必須為布林值，不可為字串、數字或其他型別",
            forbidden_code="FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM",
            forbidden_message=f"離線設計清單不可將 {key} 設為 true",
        )
    claims = receipt.get("external_acceptance_claims")
    if claims is None:
        return
    if not isinstance(claims, dict):
        errors.append(
            _error(
                "INVALID_EXTERNAL_ACCEPTANCE_CLAIMS",
                "external_acceptance_claims",
                "external_acceptance_claims 必須為物件",
            )
        )
        return
    for target in ("V1-AT-047", "V1-AT-060"):
        val = claims.get(target)
        if val is None:
            continue
        if isinstance(val, bool):
            if val is True:
                errors.append(
                    _error(
                        "FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM",
                        f"external_acceptance_claims.{target}",
                        f"離線清單檢查不可認列 {target}",
                    )
                )
        elif isinstance(val, str):
            norm = val.strip().lower()
            if norm in {"passed", "pass", "verified", "credited", "accepted", "done", "已驗", "通過", "已認列"}:
                errors.append(
                    _error(
                        "FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM",
                        f"external_acceptance_claims.{target}",
                        f"離線清單檢查不可將 {target} 標記為 {val!r}",
                    )
                )
        elif isinstance(val, dict):
            status = str(val.get("status", "")).strip().lower()
            if status in {"passed", "pass", "verified", "credited", "accepted", "done", "已驗", "通過", "已認列"}:
                errors.append(
                    _error(
                        "FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM",
                        f"external_acceptance_claims.{target}",
                        f"離線清單檢查不可認列 {target}",
                    )
                )
            _check_offline_boolean_claim_flag(
                errors,
                val,
                "credited",
                f"external_acceptance_claims.{target}.credited",
                invalid_type_code="INVALID_EXTERNAL_ACCEPTANCE_CLAIM_FLAG",
                invalid_type_message=(
                    f"external_acceptance_claims.{target}.credited 如提供必須為布林值，"
                    "不可為字串、數字或其他型別"
                ),
                forbidden_code="FORBIDDEN_EXTERNAL_ACCEPTANCE_CLAIM",
                forbidden_message=f"離線清單檢查不可認列 {target}",
            )
        else:
            errors.append(
                _error(
                    "INVALID_EXTERNAL_ACCEPTANCE_CLAIM_FLAG",
                    f"external_acceptance_claims.{target}",
                    f"external_acceptance_claims.{target} 如提供必須為布林值、文字狀態或物件",
                    value=val,
                )
            )


def _base_report(baseline: SpecBaseline, synthetic: bool = False) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "status": "REJECTED",
        "exit_code": EXIT_CODES["REJECTED"],
        "delivery_state": None,
        "synthetic": synthetic,
        "baseline": {
            "spec_version": baseline.spec_version,
            "spec_date": baseline.spec_date,
            "ui_count": len(baseline.ui_ids),
            "journey_count": len(baseline.journey_ids),
        },
        "provenance": {
            "source_commit": None,
            "distinct_source_commits": [],
            "spec_version": None,
            "sample_data_version": None,
            "tool": None,
            "produced_date": None,
        },
        "coverage": {
            "ui": {
                "expected": len(baseline.ui_ids),
                "unique_seen": 0,
                "covered": 0,
                "partial": 0,
                "gap": 0,
                "pending": 0,
                "missing_ids": [],
                "duplicate_ids": [],
                "unknown_ids": [],
            },
            "journeys": {
                "expected": len(baseline.journey_ids),
                "unique_seen": 0,
                "covered": 0,
                "partial": 0,
                "gap": 0,
                "pending": 0,
                "missing_ids": [],
                "duplicate_ids": [],
                "unknown_ids": [],
            },
        },
        "deliverables_summary": {
            "count": 0,
            "local_export_count": 0,
            "external_link_count": 0,
        },
        "external_links": [],
        "gaps": [],
        "errors": [],
        "warnings": [],
        "acceptance_boundaries": dict(ACCEPTANCE_BOUNDARIES),
    }


def validate_receipt(
    receipt: Any,
    baseline: SpecBaseline,
    repo_root: Path = REPO_ROOT,
) -> dict[str, Any]:
    """Validate a parsed receipt JSON object against the canonical spec/review baseline."""
    synthetic = receipt.get("synthetic") if isinstance(receipt, dict) and isinstance(receipt.get("synthetic"), bool) else False
    report = _base_report(baseline, synthetic=synthetic)
    errors: list[dict[str, Any]] = report["errors"]
    warnings: list[str] = report["warnings"]
    repo_root_resolved = repo_root.resolve()

    if not isinstance(receipt, dict):
        errors.append(_error("INVALID_RECEIPT_TYPE", "$", "交付清單根層必須為 JSON 物件"))
        return report

    if "synthetic" in receipt and not isinstance(receipt["synthetic"], bool):
        errors.append(_error("INVALID_SYNTHETIC_FLAG", "synthetic", "synthetic 必須為布林值"))

    delivery_state = receipt.get("delivery_state")
    if not isinstance(delivery_state, str) or delivery_state not in DELIVERY_STATES:
        errors.append(
            _error(
                "INVALID_DELIVERY_STATE",
                "delivery_state",
                f"delivery_state 必須為 {sorted(DELIVERY_STATES)} 之一",
            )
        )
        return report

    is_pending = delivery_state == "pending"
    report["delivery_state"] = delivery_state

    # Guard against claiming V1-AT-047 / V1-AT-060 in an offline receipt.
    _check_external_acceptance_claims(receipt, errors)

    # 1. Source commit & version metadata.
    distinct_shas: set[str] = set()
    root_sha = receipt.get("source_commit")
    if is_pending and root_sha is None:
        pass
    elif not _is_valid_sha(root_sha):
        errors.append(
            _error(
                "INVALID_SOURCE_COMMIT",
                "source_commit",
                "source_commit 必須為 40 字元小寫十六進位 commit SHA",
                value=root_sha,
            )
        )
    else:
        distinct_shas.add(root_sha)
    report["provenance"]["source_commit"] = root_sha

    root_spec_version = receipt.get("spec_version")
    if is_pending and root_spec_version is None:
        pass
    elif _is_placeholder(root_spec_version):
        errors.append(
            _error("PLACEHOLDER_VALUE", "spec_version", f"spec_version 不可使用佔位字樣：{root_spec_version!r}")
        )
    elif root_spec_version != baseline.spec_version:
        errors.append(
            _error(
                "SPEC_VERSION_MISMATCH",
                "spec_version",
                f"spec_version 須為 {baseline.spec_version!r}，目前為 {root_spec_version!r}",
                expected=baseline.spec_version,
                actual=root_spec_version,
            )
        )
    report["provenance"]["spec_version"] = root_spec_version

    # Tool metadata.
    tool = receipt.get("tool")
    if is_pending and tool is None:
        pass
    elif not isinstance(tool, dict):
        errors.append(_error("MISSING_TOOL_METADATA", "tool", "缺少 tool 物件（名稱與可取得版本資訊）"))
    else:
        tool_name_ok = _check_required_text(errors, tool.get("name"), "tool.name", "MISSING_TOOL_NAME", "工具名稱")
        version_available = tool.get("version_available", True)
        if not isinstance(version_available, bool):
            errors.append(
                _error("INVALID_TOOL_METADATA", "tool.version_available", "tool.version_available 必須為布林值")
            )
        else:
            tool_version = tool.get("version")
            if version_available:
                _check_required_text(
                    errors, tool_version, "tool.version", "MISSING_TOOL_VERSION", "工具版本"
                )
            else:
                reason = tool.get("version_unavailable_reason")
                _check_required_text(
                    errors,
                    reason,
                    "tool.version_unavailable_reason",
                    "MISSING_VERSION_UNAVAILABLE_REASON",
                    "無法取得工具版本的原因",
                )
        if tool_name_ok:
            report["provenance"]["tool"] = {
                "name": tool["name"].strip(),
                "version": tool.get("version"),
                "version_available": version_available,
            }

    # Produced date.
    produced_date = receipt.get("produced_date")
    if is_pending and produced_date is None:
        pass
    elif not _is_valid_iso_date(produced_date):
        errors.append(
            _error(
                "INVALID_PRODUCED_DATE",
                "produced_date",
                "produced_date 必須為有效的 YYYY-MM-DD 日期",
                value=produced_date,
            )
        )
    report["provenance"]["produced_date"] = produced_date

    # Sample data version.
    sample_data_version = receipt.get("sample_data_version")
    if is_pending and sample_data_version is None:
        pass
    else:
        _check_required_text(
            errors,
            sample_data_version,
            "sample_data_version",
            "MISSING_SAMPLE_DATA_VERSION",
            "樣本資料版本",
        )
    report["provenance"]["sample_data_version"] = sample_data_version

    # 2. Viewports & reflow rules (spec §10.2 L937).
    viewports = receipt.get("viewports")
    if not is_pending:
        if not isinstance(viewports, dict):
            errors.append(
                _error(
                    "MISSING_VIEWPORTS",
                    "viewports",
                    "缺少 viewports（桌面尺寸、窄螢幕尺寸與重排規則）",
                )
            )
        else:
            desktop = _validate_viewport(
                errors,
                viewports.get("desktop"),
                "viewports.desktop",
                "MISSING_DESKTOP_VIEWPORT",
                "桌面",
                min_width=1024,
            )
            narrow = _validate_viewport(
                errors,
                viewports.get("narrow"),
                "viewports.narrow",
                "MISSING_NARROW_VIEWPORT",
                "窄螢幕／手機",
                max_width=768,
            )
            if desktop and narrow and narrow[0] >= desktop[0]:
                errors.append(
                    _error(
                        "INVALID_VIEWPORT",
                        "viewports.narrow",
                        f"窄螢幕寬度 ({narrow[0]}px) 必須小於桌面寬度 ({desktop[0]}px)",
                        desktop_width=desktop[0],
                        narrow_width=narrow[0],
                    )
                )
            _check_text_or_list(
                errors,
                viewports.get("reflow_rules"),
                "viewports.reflow_rules",
                "MISSING_REFLOW_RULES",
                "重排規則（reflow_rules）",
            )
            if "mobile_scaled_desktop_only" in viewports:
                mobile_scaled_desktop_only = viewports["mobile_scaled_desktop_only"]
                if not isinstance(mobile_scaled_desktop_only, bool):
                    errors.append(
                        _error(
                            "INVALID_MOBILE_SCALED_DESKTOP_ONLY_FLAG",
                            "viewports.mobile_scaled_desktop_only",
                            "viewports.mobile_scaled_desktop_only 如提供必須為布林值，不可為字串、數字或其他型別",
                            value=mobile_scaled_desktop_only,
                        )
                    )
                elif mobile_scaled_desktop_only is True:
                    errors.append(
                        _error(
                            "MOBILE_SCALED_DESKTOP_ONLY",
                            "viewports.mobile_scaled_desktop_only",
                            "依規格 §10.2，手機不可只是縮小桌面截圖",
                        )
                    )

    # 3. Differences & round changes.
    if not is_pending:
        differences = receipt.get("differences")
        if not isinstance(differences, list):
            errors.append(_error("MISSING_DIFFERENCES", "differences", "缺少 differences 陣列（無差異請填 []）"))
        else:
            for idx, item in enumerate(differences):
                loc = f"differences[{idx}]"
                if isinstance(item, str):
                    if _is_placeholder(item):
                        errors.append(_error("PLACEHOLDER_VALUE", loc, f"差異說明不可使用佔位字樣：{item!r}"))
                    elif not item.strip():
                        errors.append(_error("INVALID_DIFFERENCE_ITEM", loc, "差異說明不可為空白字串"))
                elif isinstance(item, dict):
                    text = item.get("summary") if "summary" in item else item.get("description")
                    _check_required_text(errors, text, loc, "INVALID_DIFFERENCE_ITEM", "差異 summary/description")
                else:
                    errors.append(_error("INVALID_DIFFERENCE_ITEM", loc, "differences 項目必須為字串或含 summary/description 之物件"))

        _check_text_or_list(
            errors,
            receipt.get("changes_this_round"),
            "changes_this_round",
            "MISSING_CHANGES_THIS_ROUND",
            "本輪變更說明（changes_this_round）",
        )

    # 4. Review metadata.
    review = receipt.get("review")
    review_status: str | None = None
    if not isinstance(review, dict):
        errors.append(_error("MISSING_REVIEW", "review", "缺少 review 物件"))
    else:
        review_status = review.get("status")
        if not isinstance(review_status, str) or review_status not in REVIEW_STATUSES:
            errors.append(
                _error(
                    "INVALID_REVIEW_STATUS",
                    "review.status",
                    f"review.status 必須為 {sorted(REVIEW_STATUSES)} 之一",
                )
            )
            review_status = None
        elif review_status in {"partial", "reviewed"}:
            _check_required_text(errors, review.get("reviewer"), "review.reviewer", "MISSING_REVIEWER", "審查者")
            if not _is_valid_iso_date(review.get("reviewed_date")):
                errors.append(
                    _error(
                        "INVALID_REVIEW_DATE",
                        "review.reviewed_date",
                        "review.reviewed_date 必須為有效的 YYYY-MM-DD 日期",
                        value=review.get("reviewed_date"),
                    )
                )
            _check_text_or_list(
                errors,
                review.get("actual_scope"),
                "review.actual_scope",
                "MISSING_REVIEW_SCOPE",
                "實際審查範圍（actual_scope）",
            )
            _check_required_text(
                errors, review.get("conclusion"), "review.conclusion", "MISSING_REVIEW_CONCLUSION", "審查結論"
            )

    if is_pending and review_status in {"partial", "reviewed"}:
        errors.append(
            _error(
                "CANNOT_MARK_VERIFIED_WITH_GAPS",
                "review.status",
                "尚無設計交付時（delivery_state=pending），review.status 必須為 'pending'",
            )
        )

    # 5. Deliverables.
    deliverables = receipt.get("deliverables")
    deliverable_by_id: dict[str, dict[str, Any]] = {}
    deliverable_declared_reqs: dict[str, set[str]] = {}
    all_baseline_ids = set(baseline.ui_ids) | set(baseline.journey_ids)
    local_export_count = 0
    external_link_count = 0

    if not isinstance(deliverables, list):
        errors.append(_error("INVALID_DELIVERABLES", "deliverables", "deliverables 必須為陣列"))
        deliverables = []
    elif is_pending and deliverables:
        errors.append(
            _error(
                "PENDING_WITH_DELIVERABLES",
                "deliverables",
                "delivery_state='pending' 時不可包含成果；若已有部分成果請改用 'partial'",
            )
        )
    elif not is_pending and not deliverables:
        errors.append(
            _error(
                "EMPTY_DELIVERABLES_FOR_NON_PENDING",
                "deliverables",
                f"delivery_state={delivery_state!r} 時 deliverables 不可為空；若尚無真實成果請標為 'pending'",
            )
        )

    for idx, item in enumerate(deliverables):
        loc = f"deliverables[{idx}]"
        if not isinstance(item, dict):
            errors.append(_error("INVALID_DELIVERABLE", loc, "deliverable 項目必須為物件"))
            continue

        d_id = item.get("id")
        if not _check_required_text(errors, d_id, f"{loc}.id", "MISSING_DELIVERABLE_ID", "成果編號 id"):
            continue
        d_id = d_id.strip()
        if d_id in deliverable_by_id:
            errors.append(
                _error(
                    "DUPLICATE_DELIVERABLE_ID",
                    f"{loc}.id",
                    f"重複的成果編號：{d_id}",
                    deliverable_id=d_id,
                )
            )
            continue
        deliverable_by_id[d_id] = item

        _check_required_text(errors, item.get("title"), f"{loc}.title", "MISSING_DELIVERABLE_TITLE", "成果標題")

        kind = item.get("kind")
        if not isinstance(kind, str) or kind not in DELIVERABLE_KINDS:
            errors.append(
                _error(
                    "INVALID_DELIVERABLE_KIND",
                    f"{loc}.kind",
                    f"kind 必須為 {sorted(DELIVERABLE_KINDS)} 之一",
                )
            )
        elif kind == "local_export":
            local_export_count += 1
            rel_path_str = item.get("path")
            if _check_required_text(
                errors, rel_path_str, f"{loc}.path", "MISSING_LOCAL_DELIVERABLE_PATH", "本機匯出檔案路徑"
            ):
                _check_local_export_path(errors, rel_path_str, f"{loc}.path", repo_root_resolved)
        elif kind == "external_link":
            external_link_count += 1
            url = item.get("url")
            url_is_valid = _is_valid_external_url(url)
            if not url_is_valid:
                # Never echo the raw url: it may carry raw control bytes or a lone
                # surrogate that would crash --json report serialisation downstream
                # (FV1-INTERACTION-DESIGN-DEV-12). The location already pinpoints
                # which deliverable's url field failed.
                errors.append(
                    _error(
                        "INVALID_EXTERNAL_URL",
                        f"{loc}.url",
                        "外部設計連結必須為合法 http/https URL",
                        deliverable_id=d_id,
                    )
                )
            access_conditions_value = item.get("access_conditions")
            access_ok = _check_required_text(
                errors,
                access_conditions_value,
                f"{loc}.access_conditions",
                "MISSING_EXTERNAL_ACCESS_CONDITIONS",
                "外部連結存取條件（access_conditions）",
            )
            if access_ok and isinstance(access_conditions_value, str) and _has_forbidden_raw_text_char(
                access_conditions_value
            ):
                # Never echo the raw access_conditions back: like the url field
                # above, it may carry a raw control byte or a lone surrogate that
                # would crash report serialisation downstream (FV1-INTERACTION-
                # DESIGN-DEV-13). The location already pinpoints the failing field.
                access_ok = False
                errors.append(
                    _error(
                        "INVALID_EXTERNAL_ACCESS_CONDITIONS",
                        f"{loc}.access_conditions",
                        "外部連結存取條件（access_conditions）含不可編碼或控制字元",
                        deliverable_id=d_id,
                    )
                )
            for flag_key in ("reachability_verified", "claims_accessible_offline"):
                _check_offline_boolean_claim_flag(
                    errors,
                    item,
                    flag_key,
                    f"{loc}.{flag_key}",
                    invalid_type_code="INVALID_EXTERNAL_ACCESS_FLAG",
                    invalid_type_message=(
                        f"{loc}.{flag_key} 如提供必須為布林值，不可為字串、數字或其他型別"
                    ),
                    forbidden_code="FORBIDDEN_EXTERNAL_ACCESS_ASSUMPTION",
                    forbidden_message="離線檢查禁止宣稱外部連結可達性已驗證",
                    deliverable_id=d_id,
                )
            report["external_links"].append(
                {
                    "deliverable_id": d_id,
                    "url": url if url_is_valid else None,
                    "access_conditions": access_conditions_value if access_ok else None,
                    "reachability_verified": False,
                    "note": (
                        "僅離線核對連結格式與存取條件登錄；未連線，不代表可存取或已認列 V1-AT-047／V1-AT-060"
                        if url_is_valid
                        else "外部連結格式無效，未登錄原始值"
                    ),
                }
            )

        # Deliverable provenance checks.
        d_sha = item.get("source_commit")
        if not _is_valid_sha(d_sha):
            errors.append(
                _error(
                    "INVALID_SOURCE_COMMIT",
                    f"{loc}.source_commit",
                    "成果 source_commit 必須為 40 字元小寫十六進位 commit SHA",
                    deliverable_id=d_id,
                    value=d_sha,
                )
            )
        else:
            distinct_shas.add(d_sha)
            if _is_valid_sha(root_sha) and d_sha != root_sha:
                errors.append(
                    _error(
                        "MIXED_SOURCE_COMMIT",
                        f"{loc}.source_commit",
                        f"成果 {d_id} 的 source_commit ({d_sha}) 與清單根層 ({root_sha}) 不一致（跨 SHA 拼接）",
                        deliverable_id=d_id,
                        expected_source_commit=root_sha,
                        actual_source_commit=d_sha,
                    )
                )

        d_spec = item.get("spec_version")
        if d_spec != baseline.spec_version or (
            isinstance(root_spec_version, str) and d_spec != root_spec_version
        ):
            errors.append(
                _error(
                    "MIXED_SPEC_VERSION",
                    f"{loc}.spec_version",
                    f"成果 {d_id} 的 spec_version ({d_spec!r}) 與基準／清單根層不一致",
                    deliverable_id=d_id,
                    expected_spec_version=baseline.spec_version,
                    actual_spec_version=d_spec,
                )
            )

        if "sample_data_version" in item and item["sample_data_version"] is not None:
            d_sample = item["sample_data_version"]
            if _is_non_empty_str(sample_data_version) and d_sample != sample_data_version:
                errors.append(
                    _error(
                        "MIXED_SAMPLE_DATA_VERSION",
                        f"{loc}.sample_data_version",
                        f"成果 {d_id} 的 sample_data_version ({d_sample!r}) 與清單根層 ({sample_data_version!r}) 不一致",
                        deliverable_id=d_id,
                        expected_sample_data_version=sample_data_version,
                        actual_sample_data_version=d_sample,
                    )
                )
            elif not _is_non_empty_str(d_sample) or _is_placeholder(d_sample):
                errors.append(
                    _error(
                        "MISSING_SAMPLE_DATA_VERSION",
                        f"{loc}.sample_data_version",
                        f"成果 {d_id} 的 sample_data_version 無效",
                    )
                )

        if "produced_date" in item and item["produced_date"] is not None:
            if not _is_valid_iso_date(item["produced_date"]):
                errors.append(
                    _error(
                        "INVALID_PRODUCED_DATE",
                        f"{loc}.produced_date",
                        f"成果 {d_id} 的 produced_date 必須為有效的 YYYY-MM-DD 日期",
                        value=item["produced_date"],
                    )
                )

        states = item.get("states")
        if not isinstance(states, list) or not states or not all(
            _is_non_empty_str(s) and not _is_placeholder(s) for s in states
        ):
            errors.append(
                _error(
                    "MISSING_DELIVERABLE_STATES",
                    f"{loc}.states",
                    f"成果 {d_id} 必須列出至少一項有效呈現狀態（states）",
                )
            )

        declared_reqs = item.get("requirements")
        if declared_reqs is not None:
            if not isinstance(declared_reqs, list) or not all(_is_non_empty_str(r) for r in declared_reqs):
                errors.append(
                    _error(
                        "INVALID_DELIVERABLE_REQUIREMENTS",
                        f"{loc}.requirements",
                        f"成果 {d_id} 的 requirements 必須為非空字串陣列",
                    )
                )
            else:
                req_set: set[str] = set()
                for req_id in declared_reqs:
                    req_id_clean = req_id.strip()
                    if req_id_clean not in all_baseline_ids:
                        errors.append(
                            _error(
                                "UNKNOWN_REQUIREMENT_ID",
                                f"{loc}.requirements",
                                f"成果 {d_id} 宣告未知需求編號：{req_id_clean}",
                                deliverable_id=d_id,
                                requirement_id=req_id_clean,
                            )
                        )
                    else:
                        req_set.add(req_id_clean)
                deliverable_declared_reqs[d_id] = req_set

    report["deliverables_summary"] = {
        "count": len(deliverable_by_id),
        "local_export_count": local_export_count,
        "external_link_count": external_link_count,
    }

    # 6. Requirements (UI-01..23 & J-01..16).
    requirements = receipt.get("requirements")
    if not isinstance(requirements, dict):
        errors.append(_error("INVALID_REQUIREMENTS", "requirements", "requirements 必須為含 ui 與 journeys 的物件"))
        ui_items: list[Any] = []
        journey_items: list[Any] = []
    else:
        raw_ui = requirements.get("ui")
        raw_j = requirements.get("journeys")
        if not isinstance(raw_ui, list):
            errors.append(_error("INVALID_REQUIREMENTS", "requirements.ui", "requirements.ui 必須為陣列"))
            ui_items = []
        else:
            ui_items = raw_ui
        if not isinstance(raw_j, list):
            errors.append(_error("INVALID_REQUIREMENTS", "requirements.journeys", "requirements.journeys 必須為陣列"))
            journey_items = []
        else:
            journey_items = raw_j

    minimal_empty_pending = (
        is_pending
        and not deliverables
        and isinstance(requirements, dict)
        and isinstance(requirements.get("ui"), list)
        and isinstance(requirements.get("journeys"), list)
        and not ui_items
        and not journey_items
    )

    referenced_reqs_by_deliverable: dict[str, set[str]] = {d_id: set() for d_id in deliverable_by_id}

    def _validate_req_section(
        section_name: str,
        items: list[Any],
        expected_ids: tuple[str, ...],
    ) -> dict[str, dict[str, Any]]:
        expected_set = set(expected_ids)
        seen_indices: dict[str, list[int]] = {}
        records_by_id: dict[str, dict[str, Any]] = {}
        unknown_ids: list[str] = []
        duplicate_ids: list[str] = []
        counts = {"covered": 0, "partial": 0, "gap": 0, "pending": 0}

        for idx, item in enumerate(items):
            loc = f"requirements.{section_name}[{idx}]"
            if not isinstance(item, dict):
                errors.append(_error("INVALID_REQUIREMENT_ITEM", loc, "需求項目必須為物件"))
                continue

            req_id = item.get("id")
            if not _is_non_empty_str(req_id):
                errors.append(_error("MISSING_REQUIREMENT_ID", f"{loc}.id", "需求項目缺少 id"))
                continue
            req_id = req_id.strip()

            if req_id not in expected_set:
                unknown_ids.append(req_id)
                errors.append(
                    _error(
                        "UNKNOWN_REQUIREMENT_ID",
                        f"{loc}.id",
                        f"未知的 {section_name} 需求編號：{req_id}",
                        requirement_id=req_id,
                    )
                )
                continue

            seen_indices.setdefault(req_id, []).append(idx)
            if len(seen_indices[req_id]) > 1:
                if req_id not in duplicate_ids:
                    duplicate_ids.append(req_id)
                errors.append(
                    _error(
                        "DUPLICATE_REQUIREMENT_ID",
                        f"{loc}.id",
                        f"重複的需求編號 {req_id}（出現位置索引：{seen_indices[req_id]}）；不重複計分",
                        requirement_id=req_id,
                        indices=list(seen_indices[req_id]),
                    )
                )
                # Keep the first occurrence only so coverage never double-counts.
                continue

            # Optional item-level provenance cross-checks.
            if "source_commit" in item and item["source_commit"] is not None:
                i_sha = item["source_commit"]
                if not _is_valid_sha(i_sha):
                    errors.append(
                        _error(
                            "INVALID_SOURCE_COMMIT",
                            f"{loc}.source_commit",
                            f"{req_id} 的 source_commit 必須為 40 字元小寫十六進位 commit SHA",
                            requirement_id=req_id,
                            value=i_sha,
                        )
                    )
                else:
                    distinct_shas.add(i_sha)
                    if _is_valid_sha(root_sha) and i_sha != root_sha:
                        errors.append(
                            _error(
                                "MIXED_SOURCE_COMMIT",
                                f"{loc}.source_commit",
                                f"{req_id} 的 source_commit ({i_sha}) 與清單根層 ({root_sha}) 不一致",
                                requirement_id=req_id,
                                expected_source_commit=root_sha,
                                actual_source_commit=i_sha,
                            )
                        )

            if "spec_version" in item and item["spec_version"] is not None:
                if item["spec_version"] != baseline.spec_version or (
                    isinstance(root_spec_version, str) and item["spec_version"] != root_spec_version
                ):
                    errors.append(
                        _error(
                            "MIXED_SPEC_VERSION",
                            f"{loc}.spec_version",
                            f"{req_id} 的 spec_version ({item['spec_version']!r}) 與基準／清單根層不一致",
                            requirement_id=req_id,
                            expected_spec_version=baseline.spec_version,
                            actual_spec_version=item["spec_version"],
                        )
                    )

            if "sample_data_version" in item and item["sample_data_version"] is not None:
                if _is_non_empty_str(sample_data_version) and item["sample_data_version"] != sample_data_version:
                    errors.append(
                        _error(
                            "MIXED_SAMPLE_DATA_VERSION",
                            f"{loc}.sample_data_version",
                            f"{req_id} 的 sample_data_version ({item['sample_data_version']!r}) 與清單根層不一致",
                            requirement_id=req_id,
                            expected_sample_data_version=sample_data_version,
                            actual_sample_data_version=item["sample_data_version"],
                        )
                    )

            status = item.get("status")
            if not isinstance(status, str) or status not in ITEM_STATUSES:
                errors.append(
                    _error(
                        "INVALID_REQUIREMENT_STATUS",
                        f"{loc}.status",
                        f"{req_id} 的 status 必須為 {sorted(ITEM_STATUSES)} 之一",
                        requirement_id=req_id,
                    )
                )
                continue

            if "review_status" not in item or item["review_status"] is None:
                if is_pending:
                    item_review_status = "pending"
                else:
                    errors.append(
                        _error(
                            "MISSING_ITEM_REVIEW_STATUS",
                            f"{loc}.review_status",
                            f"{req_id} 缺少 review_status",
                            requirement_id=req_id,
                        )
                    )
                    item_review_status = None
            else:
                item_review_status = item["review_status"]
                if not isinstance(item_review_status, str) or item_review_status not in ITEM_REVIEW_STATUSES:
                    errors.append(
                        _error(
                            "INVALID_ITEM_REVIEW_STATUS",
                            f"{loc}.review_status",
                            f"{req_id} 的 review_status 必須為 {sorted(ITEM_REVIEW_STATUSES)} 之一",
                            requirement_id=req_id,
                        )
                    )
                    item_review_status = None

            raw_refs = item.get("deliverable_ids", [])
            valid_refs: list[str] = []
            if not isinstance(raw_refs, list):
                errors.append(
                    _error(
                        "INVALID_DELIVERABLE_REF",
                        f"{loc}.deliverable_ids",
                        f"{req_id} 的 deliverable_ids 必須為陣列",
                        requirement_id=req_id,
                    )
                )
            else:
                seen_refs: set[str] = set()
                for ref in raw_refs:
                    if not _is_non_empty_str(ref):
                        errors.append(
                            _error(
                                "INVALID_DELIVERABLE_REF",
                                f"{loc}.deliverable_ids",
                                f"{req_id} 含無效成果參照：{ref!r}",
                                requirement_id=req_id,
                            )
                        )
                        continue
                    ref_clean = ref.strip()
                    if ref_clean in seen_refs:
                        errors.append(
                            _error(
                                "DUPLICATE_DELIVERABLE_REF",
                                f"{loc}.deliverable_ids",
                                f"{req_id} 重複參照成果：{ref_clean}",
                                requirement_id=req_id,
                                deliverable_id=ref_clean,
                            )
                        )
                        continue
                    seen_refs.add(ref_clean)
                    if ref_clean not in deliverable_by_id:
                        errors.append(
                            _error(
                                "UNKNOWN_DELIVERABLE_REF",
                                f"{loc}.deliverable_ids",
                                f"{req_id} 參照不存在的成果：{ref_clean}",
                                requirement_id=req_id,
                                deliverable_id=ref_clean,
                            )
                        )
                    else:
                        valid_refs.append(ref_clean)
                        referenced_reqs_by_deliverable[ref_clean].add(req_id)

            states_covered = item.get("states_covered", [])
            states_ok = isinstance(states_covered, list) and bool(states_covered) and all(
                _is_non_empty_str(s) and not _is_placeholder(s) for s in states_covered
            )
            gap_text = item.get("gap")
            gap_present = _is_non_empty_str(gap_text)
            notes_text = item.get("notes")
            notes_present = _is_non_empty_str(notes_text)

            # Status invariants.
            if is_pending and status in {"covered", "partial"}:
                errors.append(
                    _error(
                        "CANNOT_MARK_VERIFIED_WITH_GAPS",
                        f"{loc}.status",
                        f"delivery_state='pending' 時 {req_id} 不可標為 {status!r}",
                        requirement_id=req_id,
                    )
                )

            if is_pending and item_review_status == "reviewed":
                errors.append(
                    _error(
                        "CANNOT_MARK_VERIFIED_WITH_GAPS",
                        f"{loc}.review_status",
                        f"delivery_state='pending' 時 {req_id} 不可標為 reviewed",
                        requirement_id=req_id,
                    )
                )

            if status == "covered":
                if not valid_refs:
                    errors.append(
                        _error(
                            "COVERED_ITEM_MISSING_DELIVERABLE",
                            f"{loc}.deliverable_ids",
                            f"{req_id} 標為 covered 但未連結任何有效成果",
                            requirement_id=req_id,
                        )
                    )
                if not states_ok:
                    errors.append(
                        _error(
                            "MISSING_COVERED_STATES",
                            f"{loc}.states_covered",
                            f"{req_id} 標為 covered 但缺少有效的 states_covered",
                            requirement_id=req_id,
                        )
                    )
                if gap_present:
                    errors.append(
                        _error(
                            "COVERED_ITEM_HAS_GAP",
                            f"{loc}.gap",
                            f"{req_id} 標為 covered 但仍填有缺口：{gap_text!r}",
                            requirement_id=req_id,
                        )
                    )
            elif status == "partial":
                if not valid_refs:
                    errors.append(
                        _error(
                            "COVERED_ITEM_MISSING_DELIVERABLE",
                            f"{loc}.deliverable_ids",
                            f"{req_id} 標為 partial 但未連結任何有效成果",
                            requirement_id=req_id,
                        )
                    )
                if not states_ok:
                    errors.append(
                        _error(
                            "MISSING_COVERED_STATES",
                            f"{loc}.states_covered",
                            f"{req_id} 標為 partial 但缺少有效的 states_covered",
                            requirement_id=req_id,
                        )
                    )
                if not gap_present or _is_placeholder(gap_text):
                    errors.append(
                        _error(
                            "GAP_REASON_REQUIRED",
                            f"{loc}.gap",
                            f"{req_id} 標為 partial 時必須明列具體缺口 gap",
                            requirement_id=req_id,
                        )
                    )
                if item_review_status == "reviewed":
                    errors.append(
                        _error(
                            "CANNOT_MARK_VERIFIED_WITH_GAPS",
                            f"{loc}.review_status",
                            f"{req_id} 尚為 partial（仍有缺口），不可標為 reviewed",
                            requirement_id=req_id,
                        )
                    )
            elif status in {"gap", "pending"}:
                if raw_refs:
                    errors.append(
                        _error(
                            "GAP_ITEM_HAS_DELIVERABLES",
                            f"{loc}.deliverable_ids",
                            f"{req_id} 標為 {status!r} 時不應掛載成果（若已部分覆蓋請改標 'partial'）",
                            requirement_id=req_id,
                        )
                    )
                if status == "gap" and (not gap_present or _is_placeholder(gap_text)):
                    errors.append(
                        _error(
                            "GAP_REASON_REQUIRED",
                            f"{loc}.gap",
                            f"{req_id} 標為 gap 時必須說明缺口原因",
                            requirement_id=req_id,
                        )
                    )
                if status == "pending" and not (
                    (gap_present and not _is_placeholder(gap_text))
                    or (notes_present and not _is_placeholder(notes_text))
                ):
                    errors.append(
                        _error(
                            "GAP_REASON_REQUIRED",
                            loc,
                            f"{req_id} 標為 pending 時必須在 gap 或 notes 說明待產出／待驗原因",
                            requirement_id=req_id,
                        )
                    )
                if item_review_status == "reviewed":
                    errors.append(
                        _error(
                            "CANNOT_MARK_VERIFIED_WITH_GAPS",
                            f"{loc}.review_status",
                            f"{req_id} 尚為 {status!r}，不可標為 reviewed",
                            requirement_id=req_id,
                        )
                    )

            counts[status] += 1
            records_by_id[req_id] = {
                "id": req_id,
                "status": status,
                "review_status": item_review_status,
                "deliverable_ids": valid_refs,
                "gap": gap_text if gap_present else None,
                "notes": notes_text if notes_present else None,
            }
            if status in {"partial", "gap", "pending"}:
                report["gaps"].append(
                    {
                        "id": req_id,
                        "section": section_name,
                        "status": status,
                        "reason": gap_text if gap_present else (notes_text if notes_present else None),
                    }
                )

        missing_ids = [req_id for req_id in expected_ids if req_id not in records_by_id]
        if minimal_empty_pending:
            for req_id in missing_ids:
                counts["pending"] += 1
                report["gaps"].append(
                    {
                        "id": req_id,
                        "section": section_name,
                        "status": "pending",
                        "reason": "尚無 Google 設計交付成果（待產出／待設計審查）",
                    }
                )
        else:
            for req_id in missing_ids:
                errors.append(
                    _error(
                        "MISSING_REQUIREMENT_ID",
                        f"requirements.{section_name}",
                        f"遺漏必要的 {section_name} 需求編號：{req_id}",
                        requirement_id=req_id,
                    )
                )

        report["coverage"][section_name] = {
            "expected": len(expected_ids),
            "unique_seen": len(records_by_id),
            "covered": counts["covered"],
            "partial": counts["partial"],
            "gap": counts["gap"],
            "pending": counts["pending"],
            "missing_ids": missing_ids,
            "duplicate_ids": duplicate_ids,
            "unknown_ids": unknown_ids,
        }
        return records_by_id

    ui_records = _validate_req_section("ui", ui_items, baseline.ui_ids)
    journey_records = _validate_req_section("journeys", journey_items, baseline.journey_ids)

    # Record distinct source commits observed across root, deliverables, and items.
    report["provenance"]["distinct_source_commits"] = sorted(distinct_shas)

    # Reverse-check deliverables.requirements declarations against requirement items.
    for d_id, declared_set in deliverable_declared_reqs.items():
        actual_set = referenced_reqs_by_deliverable.get(d_id, set())
        only_in_deliverable = sorted(declared_set - actual_set)
        only_in_requirements = sorted(actual_set - declared_set)
        if only_in_deliverable or only_in_requirements:
            errors.append(
                _error(
                    "DELIVERABLE_REQUIREMENT_MISMATCH",
                    "deliverables",
                    f"成果 {d_id} 的需求對應不一致，僅成果宣告：{only_in_deliverable}，"
                    f"僅需求參照：{only_in_requirements}",
                    deliverable_id=d_id,
                    unreferenced_requirements=only_in_deliverable,
                    undeclared_requirements=only_in_requirements,
                )
            )

    # Journey <-> UI baseline consistency.
    for j_id in baseline.journey_ids:
        j_rec = journey_records.get(j_id)
        if not j_rec or j_rec["status"] != "covered":
            continue
        missing_or_gap_uis = [
            ui_id
            for ui_id in baseline.journey_ui_map[j_id]
            if ui_id not in ui_records or ui_records[ui_id]["status"] in {"gap", "pending"}
        ]
        if missing_or_gap_uis:
            errors.append(
                _error(
                    "JOURNEY_REQUIRED_UI_MISSING",
                    "requirements.journeys",
                    f"旅程 {j_id} 標為 covered，但對應必要畫面尚未覆蓋：{missing_or_gap_uis}",
                    journey_id=j_id,
                    missing_or_uncovered_uis=missing_or_gap_uis,
                )
            )

    # 7. Cross-field delivery_state & review consistency.
    all_records = list(ui_records.values()) + list(journey_records.values())
    non_covered_ids = [r["id"] for r in all_records if r["status"] != "covered"]
    non_reviewed_ids = [r["id"] for r in all_records if r["review_status"] != "reviewed"]
    covered_or_partial_count = sum(1 for r in all_records if r["status"] in {"covered", "partial"})

    if delivery_state == "complete":
        if non_covered_ids:
            errors.append(
                _error(
                    "GAPS_PRESENT_IN_COMPLETE_DELIVERY",
                    "delivery_state",
                    f"delivery_state='complete' 但仍有未完全覆蓋的需求：{non_covered_ids}",
                    uncovered_ids=non_covered_ids,
                )
            )
    elif delivery_state == "partial":
        if review_status == "reviewed":
            errors.append(
                _error(
                    "CANNOT_MARK_VERIFIED_WITH_GAPS",
                    "review.status",
                    "delivery_state='partial' 時不可將 review.status 標為 'reviewed'",
                )
            )
        if covered_or_partial_count == 0:
            errors.append(
                _error(
                    "PARTIAL_WITHOUT_COVERED_ITEMS",
                    "delivery_state",
                    "delivery_state='partial' 但沒有任何 covered 或 partial 需求；若尚無成果請改用 'pending'",
                )
            )
        if not report["gaps"] and not errors:
            warnings.append("部分交付清單未列出任何缺口；若已完成全部 UI-01～23 與 J-01～16，請改用 delivery_state='complete'")

    if review_status == "reviewed":
        if delivery_state != "complete" or non_covered_ids or non_reviewed_ids:
            errors.append(
                _error(
                    "CANNOT_MARK_VERIFIED_WITH_GAPS",
                    "review.status",
                    "僅當 delivery_state='complete' 且所有 UI/J 皆為 covered 並 reviewed 時，才可將 review.status 標為 'reviewed'",
                    delivery_state=delivery_state,
                    non_covered_ids=non_covered_ids,
                    non_reviewed_ids=non_reviewed_ids,
                )
            )
        elif errors:
            errors.append(
                _error(
                    "CANNOT_MARK_VERIFIED_WITH_GAPS",
                    "review.status",
                    "清單存在驗證錯誤，不可將 review.status 標為 'reviewed'",
                )
            )

    if synthetic:
        warnings.append("此清單標記為 synthetic（離線合成資料），不可作為真實 Google 設計交付或外部驗收證據。")
    if external_link_count:
        warnings.append(
            f"清單含 {external_link_count} 筆外部連結，離線檢查未連線驗證可存取性，亦不認列 V1-AT-047／V1-AT-060。"
        )

    # Final status & exit code.
    if errors:
        status = "REJECTED"
    elif delivery_state == "pending":
        status = "PENDING"
    elif delivery_state == "partial":
        status = "PARTIAL"
    else:
        status = "VALID_COMPLETE"

    report["status"] = status
    report["exit_code"] = EXIT_CODES[status]
    return _sanitize_unencodable_report_text(report)


def format_report_text(report: dict[str, Any]) -> str:
    """Format a concise Traditional Chinese human-readable validation report."""
    lines = [
        f"設計交付清單檢查結果：{report['status']}（exit={report['exit_code']}）",
        f"交付狀態：{report.get('delivery_state')}｜合成資料：{report.get('synthetic')}",
        (
            f"規格基準：{report['baseline']['spec_version']}（{report['baseline']['spec_date']}）"
            f"｜預期 UI={report['baseline']['ui_count']}、旅程={report['baseline']['journey_count']}"
        ),
    ]
    prov = report["provenance"]
    lines.append(
        f"來源 SHA：{prov.get('source_commit')}｜相異 SHA 數：{len(prov.get('distinct_source_commits', []))}"
        f"｜樣本版本：{prov.get('sample_data_version')}"
    )
    ui_cov = report["coverage"]["ui"]
    j_cov = report["coverage"]["journeys"]
    lines.append(
        f"UI 覆蓋：covered={ui_cov['covered']} partial={ui_cov['partial']} "
        f"gap={ui_cov['gap']} pending={ui_cov['pending']}（unique={ui_cov['unique_seen']}/{ui_cov['expected']}）"
    )
    lines.append(
        f"旅程覆蓋：covered={j_cov['covered']} partial={j_cov['partial']} "
        f"gap={j_cov['gap']} pending={j_cov['pending']}（unique={j_cov['unique_seen']}/{j_cov['expected']}）"
    )
    deliv = report["deliverables_summary"]
    lines.append(
        f"成果數：{deliv['count']}（local_export={deliv['local_export_count']}, external_link={deliv['external_link_count']}）"
    )
    if report["external_links"]:
        lines.append("外部連結（僅離線登錄，未連線查核可存取性）：")
        for link in report["external_links"]:
            lines.append(
                f"  - {link['deliverable_id']}: {link['url']}｜存取條件：{link['access_conditions']}"
            )
    if report["gaps"]:
        lines.append(f"未完缺口／待驗項（{len(report['gaps'])} 項）：")
        for gap in report["gaps"][:10]:
            lines.append(f"  - {gap['id']} [{gap['status']}]：{gap['reason']}")
        if len(report["gaps"]) > 10:
            lines.append(f"  ... 其餘 {len(report['gaps']) - 10} 項請使用 --json 檢視")
    if report["errors"]:
        lines.append(f"錯誤（{len(report['errors'])} 項）：")
        for err in report["errors"]:
            lines.append(f"  - [{err['code']}] {err['location']}: {err['message']}")
    if report["warnings"]:
        for warn in report["warnings"]:
            lines.append(f"注意：{warn}")
    lines.append(
        "驗收邊界：僅做離線清單核對（未連線、未驗證外部連結可達性），"
        "不認列 V1-AT-047／V1-AT-060，仍須保留實機與真實 Google 設計審查。"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline validator for Google design delivery receipts (stdlib only)."
    )
    parser.add_argument("receipt", help="Path to receipt JSON file, or '-' to read from stdin")
    parser.add_argument("--json", action="store_true", help="Print JSON report")
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT, help="Root directory for local_export resolution")
    parser.add_argument("--spec", type=Path, default=DEFAULT_SPEC_PATH, help="Path to google-design-specification.md")
    parser.add_argument("--review", type=Path, default=DEFAULT_REVIEW_PATH, help="Path to google-design-review.md")
    args = parser.parse_args(argv)

    try:
        baseline = load_baseline(args.spec, args.review)
    except BaselineError as exc:
        report = {
            "schema_version": 1,
            "status": "REJECTED",
            "exit_code": EXIT_CODES["REJECTED"],
            "errors": [_error("BASELINE_ERROR", str(args.spec), str(exc))],
            "warnings": [],
            "acceptance_boundaries": dict(ACCEPTANCE_BOUNDARIES),
        }
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"設計交付清單檢查結果：REJECTED（exit=1）\n錯誤：[BASELINE_ERROR] {exc}", file=sys.stderr)
        return EXIT_CODES["REJECTED"]

    source_label = "<stdin>" if args.receipt == "-" else str(args.receipt)
    try:
        if args.receipt == "-":
            raw_text = (
                sys.stdin.buffer.read().decode("utf-8")
                if hasattr(sys.stdin, "buffer")
                else sys.stdin.read()
            )
        else:
            raw_text = Path(args.receipt).read_text(encoding="utf-8")
        receipt = parse_receipt_json(raw_text, source_label=source_label)
    except ReceiptJsonError as exc:
        report = _base_report(baseline)
        report["errors"].extend(exc.errors)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_report_text(report))
        return EXIT_CODES["REJECTED"]
    except UnicodeDecodeError as exc:
        report = _base_report(baseline)
        report["errors"].append(
            _error(
                "INVALID_RECEIPT_INPUT",
                source_label,
                f"清單不是有效的 UTF-8 編碼（位元組位置 {exc.start}）：{exc.reason}",
                offset=exc.start,
            )
        )
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_report_text(report))
        return EXIT_CODES["REJECTED"]
    except OSError as exc:
        report = _base_report(baseline)
        report["errors"].append(
            _error(
                "INVALID_RECEIPT_INPUT",
                source_label,
                f"無法讀取清單輸入：{exc.strerror or type(exc).__name__}",
            )
        )
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(format_report_text(report))
        return EXIT_CODES["REJECTED"]

    report = validate_receipt(receipt, baseline, repo_root=args.repo_root)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report_text(report))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
