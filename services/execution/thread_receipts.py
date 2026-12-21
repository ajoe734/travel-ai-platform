"""同一交易內寫入主線事件與完整受理快照，供渠道與背景查核共用。"""
from uuid import uuid4

from db.repository import conversation_repository as threads, execution_repository, outbox_inbox_repository
from services.authorization.canonical_json import payload_hash
from services.conversations import ownership
from services.conversations.context import ScopedReceipt
from specs.full_v1.shared.thread_scope import check_tool_result


def _append_receipt(conn, row):
    result = row.result
    b = result["binding"]
    thread, tenant = b["thread"]["id"], b["tenant_id"]
    if threads.lock_thread(conn, thread) != (tenant, b["environment"]):
        raise ValueError("thread scope")
    history = threads._history(conn, tenant, b["environment"], thread)
    digest = payload_hash(result)
    for event in history["events"]:
        if event["event_id"] == result["receipt"]["id"]:
            if event["event_type"] != "TOOL_RECEIPT" or event["content_hash"] != digest:
                raise ValueError("receipt conflict")
            return
    account, = (r["account"] for r in history["conversations"] if r["conversation"] == b["conversation"])
    position = max((e["channel_sequence"] for e in history["events"] if e["session"] == b["session"]), default=0)
    now = ownership.database_now(conn)
    sequence = history["revision"] + 1
    event = dict(schema_version="1.1", tenant_id=tenant, event_id=result["receipt"]["id"],
                 event_type="TOOL_RECEIPT", visibility="internal", retention="RETAINED",
                 content_ref=result["receipt"], content_hash=digest, sequence=sequence,
                 aggregate_version=sequence, channel_sequence=position + 1, occurred_at=now, received_at=now,
                 actor=dict(actor_kind="AI_AGENT", actor_id=b["owner"]["id"]), causation_id=None,
                 correlation_id=result["task"]["id"], operation="booking.create" if result["operation"] == "book" else result["operation"],
                 **{k: b[k] for k in ("session", "case", "work", "identity_grant", "owner_epoch", "owner_revision")},
                 **{k: result[k] for k in ("task", "business_key", "request_hash", "proposal", "proposal_revision")})
    if threads.append_event(conn, thread_id=thread, account_id=account["id"],
                            expected_revision=sequence - 1, event=event) != "CREATED":
        raise ValueError("receipt append")
    outbox_inbox_repository.append_next_outbox_event(
        conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="Thread", aggregate_id=thread,
        event_type="Thread.ToolResult", schema_version="1.1", occurred_at=now, causation_id=event["event_id"],
        correlation_id=event["correlation_id"], payload=dict(result=result, accepted=row.accepted, operation=row.operation))


def record_result(conn, proposal, operation, attempt_id, status, evidence=None):
    b = proposal["binding"]
    scope = dict(tenant_id=b["tenant_id"], environment=b["environment"])
    ref = dict(tenant_id=b["tenant_id"], id=str(attempt_id))
    result = dict(schema_version="1.1", tenant_id=b["tenant_id"], status=status, receipt=ref,
                  evidence_ref=dict(ref, id=str(evidence["id"])) if evidence else ref,
                  **{k: proposal[k] for k in ("binding", "proposal", "proposal_revision", "request_hash")},
                  **{k: operation[k] for k in ("task", "operation", "business_key")})
    check_tool_result(result, accepted=proposal, operation=operation, **scope)
    _append_receipt(conn, ScopedReceipt(b, result, proposal, operation))
    return result


def project_remedy(conn, command, observation_id, status):
    """非 Agent 發起的背景查核或人工確認，只有原受理來自主線才需追加收據。"""
    tenant, action = command["plan"]["order"]["tenant_id"], command["id"]
    return _project(conn, tenant, action, "aftercare." + command["operation"].lower(),
                    command["key"], command["hash"], observation_id, status)


def project_booking(conn, task, attempt_id, status, evidence=None):
    return _project(conn, str(task["tenant_id"]), str(task["id"]), "book", task["business_key"],
                    task["request_hash"], attempt_id, status, evidence)


def _project(conn, tenant, action, name, key, request_hash, observation_id, status, evidence=None):
    row = execution_repository.accepted_thread_operation(conn, tenant_id=tenant, task_id=action)
    if row is None:
        return
    digest, payload = row
    result, proposal, operation = payload["result"], payload["accepted"], payload["operation"]
    if (digest != payload_hash(result) or result["status"] != "ACCEPTED"
            or result["receipt"]["id"] != action or result["task"]["id"] != action
            or result["operation"] != name
            or result["business_key"] != key or result["request_hash"] != request_hash):
        raise ValueError("accepted receipt mismatch")
    check_tool_result(result, accepted=proposal, operation=operation, tenant_id=tenant,
                      environment=threads.scope(conn)[1])
    return record_result(conn, proposal, operation, observation_id, status, evidence)
