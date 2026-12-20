"""Canonical JSON encoding for DecisionRequest display payloads and ExecutionTask snapshots.

Delegates directly to services/authorization/canonical_json.py (SD §3.2
travel-approval-v1) so workbench DecisionRequest hashes, ApprovalRecord hashes,
and ExecutionTask/AuthorizationUse request_hashes share one canonical encoder.
"""
from __future__ import annotations

from services.authorization.canonical_json import (
    CANONICALIZATION_VERSION,
    encode_canonical,
    payload_hash,
)


def canonical_bytes(payload: dict) -> bytes:
    return encode_canonical(payload)


def decision_payload_hash(payload: dict) -> str:
    """SHA-256 hex digest using travel-approval-v1 canonical hashing."""
    return payload_hash(payload)


def sha256_hex(payload: dict) -> str:
    """SHA-256 hex digest using the shared travel-approval-v1 canonical encoder."""
    return payload_hash(payload)
