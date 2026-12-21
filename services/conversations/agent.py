"""FV1-EXECUTION-TOOLS 接回點。各渠道只提供服務端投影與模型，交易由既有訂位與售後服務負責。"""
from copy import deepcopy
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

from db.repository import conversation_repository as threads, execution_repository, outbox_inbox_repository
from services.aftercare.thread_tools import AgentAftercare, operation_key
from services.authorization.canonical_json import payload_hash
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.authorization.temporal import parse_timestamp
from services.fulfillment import service as fulfillment
from specs.full_v1.shared.thread_scope import PROPOSAL_TOOL_BY_OPERATION, check_agent_output, check_tool_result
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
    # session_grant 驗證身分與資源，另在主線鎖內核對會話歸屬與事件版本。
    if not conn.execute(
            """SELECT 1 FROM channel_session s
                WHERE s.tenant_id=%s AND s.id=%s AND s.thread_id=%s AND s.conversation_id=%s
                  AND (s.case_id IS NULL OR s.case_id=%s)
                  AND (SELECT max(sequence) FROM conversation_event e
                       WHERE e.tenant_id=s.tenant_id AND e.thread_id=s.thread_id)=%s""",
            (tenant, b["session"]["id"], b["thread"]["id"], b["conversation"]["id"],
             b["case"]["id"], b["thread_revision"])).fetchone():
        raise ValueError("session or thread revision")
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


def _proposal(view, context, tool):
    return _only(p for p in view.proposals if p["binding"] == view.binding
                 and p["proposal"] in context["open_proposals"] and p["output"] == {"tool": tool})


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
            or snapshot["target_revision"] != operation["target_revision"]
            or snapshot["work_revision"] != b["work_revision"] or task["owner_revision"] != b["owner_revision"]
            or b["resource"]["id"] not in (snapshot["case_id"], str(task["work_id"]), snapshot["order_id"])
            or b["purpose"] != "BOOK" or any(operation[k] != b[k] for k in ("resource", "demand_revision"))):
        raise ValueError("booking scope")


_LEASE_SECONDS = 30


class _Booking(fulfillment.FulfillmentService):
    """在 worker 自己的 TX1 內追加檢查。沿用原批准、claim、外部 I/O 和查核。"""

    def __init__(self, *, guard, record, **kwargs):
        super().__init__(**kwargs)
        self.guard = guard
        self.record = record
        self.receipt = None

    def _mark_unknown(self, conn, **kwargs):
        # 逾時與已知等待也必須在 TX2 內與觀察一起提交，不能在釋放租約後猜最後一次嘗試。
        task, work = super()._mark_unknown(conn, **kwargs)
        attempts = execution_repository.list_attempts_for_task(
            conn, tenant_id=kwargs["tenant_id"], task_id=task["id"])
        attempt = _only(a for a in attempts if a["fence_token"] == kwargs["fence_token"])
        if attempt["request_hash"] != task["request_hash"]:
            raise ValueError("attempt")
        status = {"WAITING": "PENDING", "UNKNOWN": "UNKNOWN"}[task["status"]]
        self.receipt = self.record(conn, task, attempt["id"], status, None)
        return task, work

    def _apply_dispatch_result(self, conn, **kwargs):
        outcome = super()._apply_dispatch_result(conn, **kwargs)
        if outcome["outcome"] in ("SUCCEEDED", "FAILED"):
            self.receipt = self.record(conn, outcome["task"], kwargs["attempt_id"],
                                       outcome["outcome"], outcome.get("evidence"))
        return outcome


class _Dispatch(_Booking):
    execute = fulfillment.FulfillmentService.dispatch_booking

    def _assert_dispatch_approval(self, conn, *, tenant_id, task, now):
        verify = super()._assert_dispatch_approval

        def check():
            # TX1 已鎖定授權與主線。等待鎖期間批准、報價或商家授權都可能失效。
            at = ownership.database_now(conn)
            verify(conn, tenant_id=tenant_id, task=task, now=at)
            auth = fulfillment.booking_authorization(conn, tenant_id, self._authority_factory)
            issue = auth.repository.get_idempotency(tenant_id, str(task["work_id"]), "issue", task["business_key"])
            if not issue or issue["request_hash"] != task["request_hash"]:
                raise ValueError("booking authorization missing or changed")
            auth.precheck_before_dispatch(tenant_id=tenant_id, authorization_id=issue["result_ref"]["id"],
                                          now=ownership.database_now(conn))
            # worker 以傳入時間計算租約。鎖等待已耗盡租期時不得 claim。
            if parse_timestamp(ownership.database_now(conn)) >= parse_timestamp(now) + timedelta(seconds=_LEASE_SECONDS):
                raise ValueError("dispatch lease elapsed")

        return self.guard(conn, task, check)


class _Reconcile(_Booking):
    execute = fulfillment.FulfillmentService.reconcile_booking

    def _assert_booking_binding(self, conn, tenant_id, task):
        verify = super()._assert_booking_binding
        return self.guard(conn, task, lambda: verify(conn, tenant_id, task))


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


def _match_remedy(conn, command, proposal, operation):
    b = proposal["binding"]
    task = execution_repository.get_execution_task(conn, tenant_id=b["tenant_id"], task_id=operation["task"]["id"])
    plan = command["plan"]
    order, source = plan["order"], plan["source"]
    if (not task or task["request_snapshot"] != command
            or str(task["id"]) != command["id"] or command["id"] != operation["task"]["id"]
            or str(task["tenant_id"]) != b["tenant_id"] or order["tenant_id"] != b["tenant_id"]
            or str(task["work_id"]) != b["work"]["id"] or order["work_id"] != b["work"]["id"]
            or task["owner_revision"] != b["owner_revision"] or order["owner_revision"] != b["owner_revision"]
            or order["owner"] != operation["ownership"]["owner"] or operation["actor"] != order["owner"]
            or plan["actor"] != b["owner"]["id"] or order["case_id"] != b["case"]["id"]
            or order["order_id"] != b["resource"]["id"] or order["revision"] != operation["target_revision"]
            or source["subject"] != dict(actor_kind="CUSTOMER", actor_id=b["subject"]["id"])
            or source["policy_version"] != operation["policy_version"]
            or not (command["operation"] == plan["operation"] == source["operation"] == b["purpose"])
            or not (task["operation"] == operation["operation"] == "aftercare." + b["purpose"].lower())
            or not (task["business_key"] == operation["business_key"] == command["key"]
                    == operation_key(order, plan["operation"], source))
            or not (task["request_hash"] == proposal["request_hash"] == operation["request_hash"]
                    == command["hash"] == payload_hash(plan))):
        raise ValueError("aftercare scope")


def run_turn(*, transaction, read, model, holder, read_tool=None, aftercare=None, **worker):
    """transaction 開啟短 store_transaction。回覆僅是草稿，投遞仍須重驗。read_tool 只讀。"""
    with transaction() as conn:
        view, context, _ = _snapshot(conn, read)
    output = deepcopy(model(deepcopy(context)))
    check_agent_output(output)
    tool = output.get("tool")
    b = view.binding
    with transaction() as conn:
        current, refreshed, identity = _snapshot(conn, read)
        if refreshed != context or current.receipts != view.receipts:
            raise ValueError("stale turn")
    if tool is None:
        return dict(binding=b, output=output)
    if tool in ("knowledge.search", "quote.lookup"):
        if read_tool is None:
            raise ValueError("read tool unavailable")
        return read_tool(context, output)

    expected = {"BOOK": "book", "CANCEL": "aftercare.cancel", "REFUND": "aftercare.refund",
                "RESCHEDULE": "aftercare.reschedule"}.get(b["purpose"])
    if not expected or tool not in ("receipt.lookup", PROPOSAL_TOOL_BY_OPERATION[expected]):
        raise PermissionError("unavailable transaction")
    scope = dict(tenant_id=b["tenant_id"], environment=b["environment"])
    # 新提案不能繞過同範圍內仍未決的操作。多筆無法唯一選取時拒絕。
    unresolved = any(r.read_binding == b and r.result["receipt"] in context["receipts"]
                     and r.result["status"] in ("PENDING", "UNKNOWN", "ACCEPTED") for r in view.receipts)
    old = None
    if tool == "receipt.lookup" or unresolved or (context["receipts"] and not context["open_proposals"]):
        old = _receipt(view, context)
        if old.operation["operation"] != expected:
            raise ValueError("receipt purpose")
        recoverable = {"UNKNOWN"} if expected == "book" else {"UNKNOWN", "ACCEPTED"}
        if old.result["status"] not in recoverable or tool != "receipt.lookup":
            return old.result
        proposal, operation = old.accepted, old.operation

        def guard(conn, task, verify):
            _match(task, proposal, operation)
            current, rebuilt, _ = _snapshot(conn, read)
            if task["status"] != "UNKNOWN" or current.binding != b or _receipt(current, rebuilt) != old:
                raise ValueError("stale receipt")
            return verify()
        service_type = _Reconcile
    else:
        proposal, operation = _proposal(view, context, tool), view.operation
        if (not operation or operation["operation"] != expected
                or operation["actor"] != operation["ownership"]["owner"]):
            raise ValueError("missing transaction authority")

        def reload_authority(conn, binding):
            current, rebuilt, fresh = _snapshot(conn, read)
            if rebuilt != context or current.receipts != view.receipts:
                raise ValueError("stale transaction context")
            check_operation_snapshot(operation, current.operation, **scope)
            return dict(context=rebuilt, link=fresh.link, ownership=current.operation["ownership"],
                        proposal=_proposal(current, rebuilt, tool))

        def guard(conn, task, verify):
            _match(task, proposal, operation)
            return ownership.commit_ai_tool(conn, proposal=proposal, reload_authority=reload_authority,
                                            submit=lambda c, p: verify())
        service_type = _Dispatch

    def record(conn, task, attempt_id, status, evidence):
        if expected == "book":
            _match(task, proposal, operation)
        else:
            _match_remedy(conn, task, proposal, operation)
        ref = dict(tenant_id=b["tenant_id"], id=str(attempt_id))
        result = dict(schema_version="1.1", tenant_id=b["tenant_id"], status=status, receipt=ref,
                      evidence_ref=dict(ref, id=str(evidence["id"])) if evidence else ref,
                      **{k: proposal[k] for k in ("binding", "proposal", "proposal_revision", "request_hash")},
                      **{k: operation[k] for k in ("task", "operation", "business_key")})
        check_tool_result(result, accepted=proposal, operation=operation, **scope)
        _append_receipt(conn, ScopedReceipt(b, result, proposal, operation))
        return result

    if expected != "book":
        if aftercare is None:
            raise PermissionError("aftercare unavailable")

        def remedy_guard(conn, command):
            if old is None:
                ownership.commit_ai_tool(conn, proposal=proposal, reload_authority=reload_authority,
                                         submit=lambda c, p: _match_remedy(c, command, p, operation))
            else:
                execution_repository.assert_agent_revisions(conn, b)
                current, rebuilt, _ = _snapshot(conn, read)
                if current.binding != b or _receipt(current, rebuilt) != old:
                    raise ValueError("stale receipt")
                _match_remedy(conn, command, proposal, operation)

        service = AgentAftercare(aftercare, binding=b, proposal=proposal, operation=operation,
                                 guard=remedy_guard, record=record)
        if old is None:
            service.execute(aftercare.conn, tenant_id=b["tenant_id"], actor=b["owner"]["id"],
                            preview=proposal["proposal"]["id"])
        else:
            service.reconcile(aftercare.conn, tenant_id=b["tenant_id"], action=operation["task"]["id"])
        if service.receipt is None:
            raise ValueError("no new observation")
        return service.receipt

    service = service_type(guard=guard, record=record, **worker)
    service.execute(None, tenant_id=b["tenant_id"], task_id=operation["task"]["id"],
                    holder=holder, now=identity.now, lease_seconds=_LEASE_SECONDS)
    if service.receipt is None:
        raise ValueError("no new observation")
    return service.receipt
