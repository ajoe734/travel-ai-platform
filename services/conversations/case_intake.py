"""Durable, deliberately narrow conversation intake commands.

The adapter must authenticate a channel before calling this module.  These
commands accept identifiers and immutable captures only; neither a model turn
nor source text can select an execution capability or publication purpose.
"""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any, Literal

from db.repository import case_repository, insight_repository, outbox_inbox_repository
from services.source_context import service as source_context
from services.source_context.model import Answer, Question


@dataclass(frozen=True)
class ComplaintReceipt:
    complaint_id: str
    case_id: str
    verification_state: Literal["UNVERIFIED"] = "UNVERIFIED"


def open_unverified_complaint(
    conn: Any, *, tenant_id: str, case_id: str, complaint_id: str,
    customer_statement: str, requested_outcome: dict[str, Any], event_id: str,
    occurred_at: str,
) -> ComplaintReceipt:
    """Record a no-order complaint without attempting to discover private orders."""
    if case_repository.get_case(conn, tenant_id=tenant_id, case_id=case_id, for_update=True) is None:
        raise ValueError("case not found")
    if not isinstance(customer_statement, str) or not customer_statement.strip():
        raise ValueError("customer statement is required")
    if not isinstance(requested_outcome, dict):
        raise ValueError("requested outcome must be an object")
    # ``order_id`` stays NULL.  Verification and remedy are explicitly later
    # flows; a name or the model's interpretation cannot fill this field.
    conn.execute(
        """INSERT INTO complaint
           (tenant_id,id,case_id,order_id,status,verification_state,customer_statements,requested_outcome)
           VALUES (%s,%s,%s,NULL,'OPEN','UNVERIFIED',jsonb_build_array(jsonb_build_object('text',%s::text)),%s::jsonb)""",
        (tenant_id, complaint_id, case_id, customer_statement, json.dumps(requested_outcome)),
    )
    outbox_inbox_repository.append_next_outbox_event(
        conn, tenant_id=tenant_id, event_id=event_id, aggregate_type="Complaint",
        aggregate_id=complaint_id, event_type="Complaint.Opened", schema_version="1.0",
        payload={"case_id": case_id, "complaint_id": complaint_id, "verification_state": "UNVERIFIED"},
        occurred_at=occurred_at, resource_revision=1,
    )
    return ComplaintReceipt(complaint_id, case_id)


def ingest_complaint_attachment(
    conn: Any, *, tenant_id: str, asset_id: str, source_ref: str,
    content: bytes, media_kind: Literal["IMAGE", "AUDIO", "VIDEO", "DOCUMENT"],
) -> dict[str, Any]:
    """Store traveller/complaint material as evidence, never as marketing input."""
    if not isinstance(content, bytes) or not content:
        raise ValueError("attachment content is required")
    return insight_repository.create_asset(
        conn, tenant_id=tenant_id, asset_id=asset_id, material_request_id=None,
        proposal_id=None, parent_asset_id=None, source_scope="COMPLAINT_EVIDENCE",
        media_kind=media_kind, source_ref=source_ref,
        content_hash=sha256(content).hexdigest(), metadata={},
    )


def channel_answer(ctx: Any, question: Question) -> Answer:
    """Read only the matching channel terms; source content has no control plane effect."""
    if not isinstance(question, Question) or question.purpose != "guest_terms":
        raise ValueError("only guest_terms source questions are customer answer candidates")
    return source_context.lookup(ctx, question, derive=False)


ModelIntent = Literal["ASK_MISSING_INFO", "OPEN_COMPLAINT", "REQUEST_HUMAN"]


def accept_model_intent(intent: str, *, has_missing_fields: bool) -> ModelIntent:
    """Allow only non-executing intents; action parameters require other bounded services."""
    if intent not in ("ASK_MISSING_INFO", "OPEN_COMPLAINT", "REQUEST_HUMAN"):
        raise ValueError("model intent cannot authorize an operation")
    if intent == "ASK_MISSING_INFO" and not has_missing_fields:
        raise ValueError("no missing information to request")
    return intent
