"""Project a verified Voice Gateway operation receipt onto its original Thread.

The gateway is authoritative for an operation receipt, but not for our tenant
relations.  This module therefore always scopes the read to the server-held
session/grant and separately rechecks the immutable local Voice/Thread
binding before asking ``conversation_repository`` to append the event.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from json import dumps
from typing import Any, Protocol
from uuid import NAMESPACE_URL, uuid5

from db.repository import conversation_repository, execution_repository


class OperationReceiptReader(Protocol):
    def get_operation_receipt(self, *, tenant_id: str, catalog_id: str,
                              operation_ref: str, voice_session_id: str,
                              conversation_thread_id: str, case_id: str,
                              principal_grant_ref: str) -> Any: ...


@dataclass(frozen=True)
class TrustedGatewayReceiptBinding:
    """Server-resolved identities required to read and project one receipt.

    ``gateway_voice_session_id`` and ``principal_grant_ref`` are deliberately
    opaque gateway identifiers.  They are never supplied by a model and are
    passed back to the boundary unchanged, so its receipt authority checks
    remain in force.
    """

    tenant_id: str
    catalog_id: str
    thread_id: str
    conversation_id: str
    account_id: str
    case_id: str
    voice_session_id: str
    gateway_voice_session_id: str
    principal_grant_ref: str
    owner_epoch: int


def _nonblank(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be non-blank")
    return value


def _validate_binding(conn: Any, binding: TrustedGatewayReceiptBinding) -> None:
    for name, value in binding.__dict__.items():
        if name != "owner_epoch":
            _nonblank(value, name)
    if type(binding.owner_epoch) is not int or binding.owner_epoch < 1:
        raise ValueError("owner_epoch must be positive")
    tenant, _environment = conversation_repository.lock_thread(conn, binding.thread_id)
    if tenant != binding.tenant_id:
        raise PermissionError("gateway receipt tenant mismatch")
    session = conn.execute(
        """SELECT s.thread_id::text,s.conversation_id::text,s.account_id::text,s.case_id::text,
                  s.voice_id::text,s.channel
             FROM channel_session s WHERE s.tenant_id=%s AND s.id=%s""",
        (binding.tenant_id, binding.voice_session_id),
    ).fetchone()
    if session != (binding.thread_id, binding.conversation_id, binding.account_id,
                   binding.case_id, binding.voice_session_id, "VOICE"):
        raise ValueError("gateway receipt session binding")
    # An old receipt must not cross an ownership/epoch change.  A receipt is a
    # record of an already-created operation, never authority to run it again.
    lease = conn.execute(
        """SELECT owner_epoch,state,expires_at>clock_timestamp() FROM reply_lease
             WHERE tenant_id=%s AND thread_id=%s ORDER BY owner_epoch DESC LIMIT 1""",
        (binding.tenant_id, binding.thread_id),
    ).fetchone()
    if lease != (binding.owner_epoch, "AI_ACTIVE", True):
        raise PermissionError("gateway receipt owner epoch")


def _receipt_snapshot(receipt: Any) -> dict[str, Any]:
    to_dict = getattr(receipt, "to_dict", None)
    data = to_dict() if callable(to_dict) else receipt
    if not isinstance(data, dict):
        raise ValueError("gateway receipt shape")
    required = ("tool_name", "outcome", "correlation_ref", "operation_ref",
                "business_operation_key", "source_connection_generation")
    if any(key not in data for key in required):
        raise ValueError("gateway receipt shape")
    for key in ("tool_name", "outcome", "correlation_ref", "operation_ref",
                "business_operation_key"):
        _nonblank(data[key], f"gateway receipt {key}")
    if (type(data["source_connection_generation"]) is not int
            or data["source_connection_generation"] < 1):
        raise ValueError("gateway receipt source_connection_generation")
    return data


def _event_id(*, tenant_id: str, thread_id: str, task_id: str,
              operation_ref: str) -> str:
    """Stable identity of one externally-created operation receipt.

    A receipt payload may grow with later read-side evidence, and every
    projection gets a new local timestamp.  Neither may create another Thread
    event for the same original operation.
    """
    return str(uuid5(NAMESPACE_URL, "gateway-receipt:" + ":".join(
        (tenant_id, thread_id, task_id, operation_ref))))


def project_gateway_receipt(
    conn: Any, *, gateway: OperationReceiptReader, binding: TrustedGatewayReceiptBinding,
    operation_ref: str, task_id: str,
) -> dict[str, Any]:
    """Read (never dispatch) and append one verified receipt to the original Thread.

    Reconciliation calls this function again with the same operation reference;
    it only invokes ``get_operation_receipt`` and event deduplication preserves
    the existing event.  In particular it has no executor, retry or dispatch
    dependency, so ``UNKNOWN`` remains a reconciliation state.
    """
    _nonblank(operation_ref, "operation_ref")
    _nonblank(task_id, "task_id")
    with conn.transaction():
        _validate_binding(conn, binding)
        receipt = _receipt_snapshot(gateway.get_operation_receipt(
            tenant_id=binding.tenant_id, catalog_id=binding.catalog_id,
            operation_ref=operation_ref,
            voice_session_id=binding.gateway_voice_session_id,
            conversation_thread_id=binding.thread_id, case_id=binding.case_id,
            principal_grant_ref=binding.principal_grant_ref,
        ))
        task = execution_repository.get_execution_task(
            conn, tenant_id=binding.tenant_id, task_id=task_id,
        )
        if (not task or task["business_key"] != receipt["business_operation_key"]
                or task["operation"] != receipt["tool_name"]):
            raise ValueError("gateway receipt operation binding")
        work = conn.execute(
            "SELECT case_id::text FROM work WHERE tenant_id=%s AND id=%s",
            (binding.tenant_id, task["work_id"]),
        ).fetchone()
        if work != (binding.case_id,):
            raise ValueError("gateway receipt case binding")
        # Do not persist untrusted result payload.  The canonical, immutable
        # digest is enough to make a receipt auditable while preserving the
        # thread event contract's metadata-only retention mode.
        encoded = dumps(receipt, sort_keys=True, separators=(",", ":"), default=str)
        digest = sha256(encoded.encode()).hexdigest()
        # The boundary resolves aliases to the original operation receipt.  Its
        # canonical operation_ref (rather than the reconnect query alias or
        # mutable receipt body) is the one timeline identity.
        event_id = _event_id(
            tenant_id=binding.tenant_id, thread_id=binding.thread_id,
            task_id=task_id, operation_ref=receipt["operation_ref"],
        )
        existing = conn.execute(
            "SELECT 1 FROM conversation_event WHERE tenant_id=%s AND thread_id=%s AND id=%s",
            (binding.tenant_id, binding.thread_id, event_id),
        ).fetchone()
        if existing:
            return {"outcome": "DUPLICATE", "receipt_outcome": receipt["outcome"],
                    "event_id": event_id, "business_key": task["business_key"]}
        revision = conn.execute(
            "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (binding.tenant_id, binding.thread_id),
        ).fetchone()[0]
        channel_sequence = conn.execute(
            "SELECT COALESCE(max(channel_sequence),0)+1 FROM conversation_event "
            "WHERE tenant_id=%s AND session_id=%s",
            (binding.tenant_id, binding.voice_session_id),
        ).fetchone()[0]
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        event = dict(
            schema_version="1.1", tenant_id=binding.tenant_id, event_id=event_id,
            session=dict(tenant_id=binding.tenant_id, id=binding.voice_session_id),
            case=dict(tenant_id=binding.tenant_id, id=binding.case_id),
            sequence=revision + 1, aggregate_version=revision + 1,
            channel_sequence=channel_sequence, occurred_at=now, received_at=now,
            causation_id=None, correlation_id=str(uuid5(NAMESPACE_URL, receipt["correlation_ref"])),
            actor=dict(actor_kind="SYSTEM", actor_id="voice-gateway"), visibility="internal",
            event_type="TOOL_RECEIPT", content_hash=digest, content_ref=None,
            retention="METADATA_ONLY", work=dict(tenant_id=binding.tenant_id, id=task["work_id"]),
            task=dict(tenant_id=binding.tenant_id, id=task["id"]), operation=task["operation"],
            business_key=task["business_key"], request_hash=task["request_hash"],
            owner_revision=binding.owner_epoch, owner_epoch=binding.owner_epoch,
        )
        outcome = conversation_repository.append_event(
            conn, thread_id=binding.thread_id, account_id=binding.account_id,
            expected_revision=revision, event=event,
        )
        return {"outcome": outcome, "receipt_outcome": receipt["outcome"],
                "event_id": event_id, "business_key": task["business_key"]}
