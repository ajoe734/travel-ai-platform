"""Offline JSON Schema validator for Voice Gateway neutral boundary contracts."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, FormatChecker, RefResolver

ROOT = Path(__file__).resolve().parents[2]
GATEWAY_SPEC_DIR = ROOT / "specs/full_v1/voice/gateway"
IDENTIFIERS_SCHEMA = ROOT / "specs/domain/common/identifiers.schema.json"

_BOUNDARY_SCHEMA = json.loads((GATEWAY_SPEC_DIR / "gateway-boundary.schema.json").read_text(encoding="utf-8"))
_MEDIA_SCHEMA = json.loads((GATEWAY_SPEC_DIR / "media-event.schema.json").read_text(encoding="utf-8"))
_IDENTIFIERS = json.loads(IDENTIFIERS_SCHEMA.read_text(encoding="utf-8"))

_STORE: dict[str, dict[str, Any]] = {
    _IDENTIFIERS["$id"]: _IDENTIFIERS,
    _BOUNDARY_SCHEMA["$id"]: _BOUNDARY_SCHEMA,
    _MEDIA_SCHEMA["$id"]: _MEDIA_SCHEMA,
}


def validate_boundary_payload(payload: dict[str, Any]) -> None:
    """Validate a single boundary contract object against gateway-boundary.schema.json."""
    resolver = RefResolver.from_schema(_BOUNDARY_SCHEMA, store=_STORE)
    Draft202012Validator(_BOUNDARY_SCHEMA, resolver=resolver, format_checker=FormatChecker()).validate(payload)


def validate_media_event(payload: dict[str, Any]) -> None:
    """Validate a single MediaEventEnvelope against media-event.schema.json."""
    resolver = RefResolver.from_schema(_MEDIA_SCHEMA, store=_STORE)
    Draft202012Validator(_MEDIA_SCHEMA, resolver=resolver, format_checker=FormatChecker()).validate(payload)


def load_upstream_gaps() -> dict[str, Any]:
    """Load the pinned DRTS 5dc60fef upstream gap and license audit JSON."""
    return json.loads((GATEWAY_SPEC_DIR / "upstream-gaps.json").read_text(encoding="utf-8"))
