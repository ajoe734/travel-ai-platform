"""FV1-EXECUTION-TOOLS 接回點。各渠道只提供服務端投影與模型，交易由既有訂位 worker 負責。"""
from copy import deepcopy
from dataclasses import dataclass
from uuid import uuid4

from db.repository import conversation_repository as threads, execution_repository, outbox_inbox_repository
from services.authorization.canonical_json import payload_hash
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.fulfillment.service import FulfillmentService
from specs.full_v1.shared.thread_scope import check_agent_output, check_tool_result
from specs.full_v1.shared.validation import check_operation_snapshot
from . import ownership
from .context import ScopedEvent, ScopedReceipt, build_agent_context
from .identity_link import authorize_current_link


@dataclass(frozen=True)
class View:
    """read(conn) 每次重建當前授權投影。operation 僅限已批准的原任務，收據取各任務最新版。"""
    binding: dict
    events: list[ScopedEvent]
    proposals: list[dict]
    receipts: list[ScopedReceipt]
    operation: dict | None = None


def _snapshot(conn, read):
    tenant, env = threads.scope(conn)
    view = deepcopy(read(conn))
    b = view.binding
    lease = ownership.locked_lease(conn, b["thread"]["id"])
    identity = authorize_current_link(b, tenant_id=tenant, read_current=PostgresIdentityLinkReader(conn, b))
    context = build_agent_context(tenant_id=tenant, environment=env, binding=b, lease=lease,
                                  link=identity.link, now=identity.now, events=view.events,
                                  proposals=view.proposals, receipts=view.receipts)
    return view, context, identity


def _only(items):
    values = list(items)
    if len(values) != 1:
        raise ValueError("missing or ambiguous server selection")
    return values[0]


def _proposal(view, context):
    return _only(p for p in view.proposals if p["binding"] == view.binding
                 and p["proposal"] in context["open_proposals"] and p["output"] == {"tool": "booking.propose"})


def _receipt(view, context):
    return _only(r for r in view.receipts if r.read_binding == view.binding
                 and r.result["receipt"] in context["receipts"]
                 and all(r.result["binding"][k] == view.binding[k] for k in
                         ("tenant_id", "environment", "subject", "thread", "case", "work", "resource", "purpose")))


def _match(task, proposal, operation):
    b, snapshot = proposal["binding"], task["request_snapshot"]
    if (operation["operation"] != "book" or task["operation"] != "booking.create"
            or str(task["id"]) != operation["task"]["id"] or task["business_key"] != operation["business_key"]
            or task["request_hash"] != operation["request_hash"] or task["request_hash"] != proposal["request_hash"]
            or str(task["tenant_id"]) != b["tenant_id"] or str(task["work_id"]) != b["work"]["id"]
            or snapshot["case_id"] != b["case"]["id"] or snapshot["subject"]["actor_id"] != b["subject"]["id"]
            or snapshot["work_revision"] != b["work_revision"] or task["owner_revision"] != b["owner_revision"]
            or b["resource"]["id"] not in (snapshot["case_id"], str(task["work_id"]), snapshot["order_id"])
            or b["purpose"] != "BOOK" or any(operation[k] != b[k] for k in ("resource", "demand_revision"))):
        raise ValueError("booking scope")


class _Booking(FulfillmentService):
    """在 worker 自己的 TX1 內追加檢查。沿用原批准、claim、外部 I/O 和查核。"""

    def __init__(self, *, guard, **kwargs):
        super().__init__(**kwargs)
        self.guard = guard

    def _assert_booking_binding(self, conn, tenant_id, task):
        self.guard(conn, task)
        return super()._assert_booking_binding(conn, tenant_id, task)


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
    account = _only(r["account"] for r in history["conversations"] if r["conversation"] == b["conversation"])
    position = max((e["channel_sequence"] for e in history["events"] if e["session"] == b["session"]), default=0)
    now = ownership.database_now(conn)
    sequence = history["revision"] + 1
    event = dict(schema_version="1.1", tenant_id=tenant, event_id=result["receipt"]["id"],
                 event_type="TOOL_RECEIPT", visibility="internal", retention="RETAINED",
                 content_ref=result["receipt"], content_hash=digest, sequence=sequence,
                 aggregate_version=sequence, channel_sequence=position + 1, occurred_at=now, received_at=now,
                 actor=dict(actor_kind="AI_AGENT", actor_id=b["owner"]["id"]), causation_id=None,
                 correlation_id=result["task"]["id"], operation="booking.create",
                 **{k: b[k] for k in ("session", "case", "work", "identity_grant", "owner_epoch", "owner_revision")},
                 **{k: result[k] for k in ("task", "business_key", "request_hash", "proposal", "proposal_revision")})
    if threads.append_event(conn, thread_id=thread, account_id=account["id"],
                            expected_revision=sequence - 1, event=event) != "CREATED":
        raise ValueError("receipt append")
    outbox_inbox_repository.append_next_outbox_event(
        conn, tenant_id=tenant, event_id=str(uuid4()), aggregate_type="Thread", aggregate_id=thread,
        event_type="Thread.ToolResult", schema_version="1.1", occurred_at=now, causation_id=event["event_id"],
        correlation_id=event["correlation_id"], payload=dict(result=result, accepted=row.accepted, operation=row.operation))


def run_turn(*, transaction, read, model, holder, read_tool=None, **worker):
    """transaction 開啟短 store_transaction。回覆僅是草稿，投遞仍須重驗。read_tool 只讀。"""
    with transaction() as conn:
        view, context, identity = _snapshot(conn, read)
    output = deepcopy(model(deepcopy(context)))
    check_agent_output(output)
    tool = output.get("tool")
    b = view.binding
    if tool is None:
        return dict(binding=b, output=output)
    if tool in ("knowledge.search", "quote.lookup"):
        if read_tool is None:
            raise ValueError("read tool unavailable")
        return read_tool(context, output)

    scope = dict(tenant_id=b["tenant_id"], environment=b["environment"])
    if tool == "receipt.lookup" or context["receipts"] and not context["open_proposals"]:
        old = _receipt(view, context)
        if old.result["status"] != "UNKNOWN" or tool != "receipt.lookup":
            return old.result
        proposal, operation = old.accepted, old.operation

        def guard(conn, task):
            _match(task, proposal, operation)
            current, rebuilt, _ = _snapshot(conn, read)
            if task["status"] != "UNKNOWN" or current.binding != b or _receipt(current, rebuilt) != old:
                raise ValueError("stale receipt")
        action = "reconcile_booking"
    else:
        proposal, operation = _proposal(view, context), view.operation
        if not operation or operation["actor"] != operation["ownership"]["owner"]:
            raise ValueError("missing booking authority")

        def reload_authority(conn, binding):
            current, rebuilt, fresh = _snapshot(conn, read)
            check_operation_snapshot(operation, current.operation, **scope)
            return dict(context=rebuilt, link=fresh.link, ownership=current.operation["ownership"],
                        proposal=_proposal(current, rebuilt))

        def guard(conn, task):
            _match(task, proposal, operation)
            ownership.commit_ai_tool(conn, proposal=proposal, reload_authority=reload_authority,
                                     submit=lambda c, p: None)
        action = "dispatch_booking"

    service = _Booking(guard=guard, **worker)
    args = dict(tenant_id=b["tenant_id"], task_id=operation["task"]["id"])
    observed = getattr(service, action)(None, **args, holder=holder, now=identity.now)
    status = observed["outcome"]
    if status == "STILL_UNKNOWN":
        status = "UNKNOWN"
    if status not in ("SUCCEEDED", "FAILED", "UNKNOWN", "PENDING"):
        raise ValueError("no new observation")
    _match(observed["task"], proposal, operation)
    with transaction() as conn:
        attempts = execution_repository.list_attempts_for_task(conn, **args)
        attempt = attempts[-1]
        if attempt["request_hash"] != proposal["request_hash"]:
            raise ValueError("attempt")
        ref = dict(tenant_id=b["tenant_id"], id=str(attempt["id"]))
        result = dict(schema_version="1.1", tenant_id=b["tenant_id"], status=status, receipt=ref,
                      evidence_ref=dict(ref, id=str(observed.get("evidence", ref)["id"])),
                      **{k: proposal[k] for k in ("binding", "proposal", "proposal_revision", "request_hash")},
                      **{k: operation[k] for k in ("task", "operation", "business_key")})
        check_tool_result(result, accepted=proposal, operation=operation, **scope)
        _append_receipt(conn, ScopedReceipt(b, result, proposal, operation))
    return result
