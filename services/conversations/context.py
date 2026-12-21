"""FV1-EXECUTION-TOOLS 的文字、語音共用讀取入口。只接受可信服務的當前投影。"""
from copy import deepcopy
from dataclasses import dataclass
from typing import Iterable

from specs.full_v1.shared.thread_scope import (
    _check_identity, _time, _validate, check_lease, check_proposal, check_tool_result,
)
from specs.full_v1.shared.validation import _check_scope


@dataclass(frozen=True)
class ScopedEvent:
    """服務端依當前 grant 篩選的 ConversationEvent。保留事件原本的渠道及 grant。"""

    read_binding: dict
    event: dict


@dataclass(frozen=True)
class ScopedReceipt:
    """依讀取權限取得的原始受理紀錄，執行時的 binding 可早於本次讀取。"""

    read_binding: dict
    result: dict
    accepted: dict
    operation: dict


def _is_message(event, binding):
    return (event["tenant_id"] == binding["tenant_id"] and event["case"] == binding["case"]
            and event.get("work", binding["work"]) == binding["work"]
            and event["visibility"] == "traveler_visible" and event["retention"] == "RETAINED"
            and event["event_type"] in ("INBOUND_MESSAGE", "TRANSCRIPT", "AI_RESPONSE", "HUMAN_RESPONSE")
            and event["sequence"] <= binding["thread_revision"]
            and "consent" not in event and "approval" not in event)


def _visible_events(rows, binding, now):
    visible, positions = {}, {}
    for row in rows:
        event = row.event
        if row.read_binding != binding or not _is_message(event, binding):
            continue
        _check_scope(event, binding["tenant_id"])
        if positions.setdefault(event["sequence"], event["event_id"]) != event["event_id"]:
            raise ValueError("conflicting thread sequence")
        if visible.setdefault(event["event_id"], event) != event:
            raise ValueError("conflicting event")
    evidence = {}
    ordered = sorted(visible.values(), key=lambda e: e["sequence"])
    for event in ordered:
        for link in event.get("evidence_links", ()):
            source = link["source"]
            if (link["visibility"] == "traveler_visible" and "evidence_ref" in link
                    and source["purpose"] == binding["purpose"]
                    and source["usage"] == "ACTIVE" and _time(source["observed_at"]) <= now):
                ref = link["evidence_ref"]
                evidence[ref["id"]] = ref
    return [e["event_id"] for e in ordered], list(evidence.values())


def _accepted_receipts(rows, binding):
    receipts, tasks, keys, consumed = {}, {}, {}, set()
    proposal_tasks = {}
    for row in rows:
        result = row.result
        if row.read_binding != binding or any(
                result["binding"][k] != binding[k] for k in (
                    "tenant_id", "environment", "thread", "subject", "case", "work", "resource", "purpose")):
            continue
        check_tool_result(result, accepted=row.accepted, operation=row.operation,
                          tenant_id=binding["tenant_id"], environment=binding["environment"])
        task, key = result["task"]["id"], result["business_key"]
        receipt = result["receipt"]
        version = (result["proposal"]["id"], result["proposal_revision"])
        if (tasks.setdefault(task, (key, result["request_hash"])) != (key, result["request_hash"])
                or keys.setdefault(key, task) != task
                or proposal_tasks.setdefault(version, task) != task
                or receipts.setdefault(receipt["id"], row) != row):
            raise ValueError("conflicting operation receipt")
        consumed.add(result["proposal"]["id"])
    return receipts, consumed


def build_agent_context(*, tenant_id: str, environment: str, binding: dict, lease: dict,
                        link: dict, now: str, events: Iterable[ScopedEvent] = (),
                        proposals: Iterable[dict] = (), receipts: Iterable[ScopedReceipt] = ()) -> dict:
    """以同一讀取快照重建 AgentContext 1.1，不重綁舊提案、不產生確認或執行交易。

    binding 由服務端解析當前會話與案件。events 來自已驗證主線的授權投影，
    proposals 僅收現行開放版本。模型輸出另走 check_agent_output。
    """
    _validate("Binding", binding, tenant_id)
    _validate("ChannelIdentityLink", link, tenant_id)
    check_lease(lease, tenant_id=tenant_id, now=now)
    if binding["environment"] != environment:
        raise ValueError("environment")
    if lease["state"] != "AI_ACTIVE" or any(
            lease[k] != binding[k] for k in ("thread", "owner", "owner_epoch")):
        raise ValueError("owner")
    instant = _time(now)
    _check_identity(link, binding, instant)
    latest, evidence = _visible_events(events, binding, instant)
    accepted, consumed = _accepted_receipts(receipts, binding)
    current = {}
    for proposal in proposals:
        if proposal["binding"] != binding or _time(proposal["expires_at"]) <= instant:
            continue
        pid = proposal["proposal"]["id"]
        if pid not in consumed and current.setdefault(pid, proposal) != proposal:
            raise ValueError("conflicting current proposal")
    context = dict(schema_version="1.1", tenant_id=tenant_id, binding=binding,
                   latest_events=latest, evidence_links=evidence,
                   receipts=[accepted[i].result["receipt"] for i in sorted(accepted)],
                   open_proposals=[current[i]["proposal"] for i in sorted(current)])
    _validate("AgentContext", context, tenant_id)
    for proposal in current.values():
        check_proposal(proposal, current=proposal, context=context, lease=lease, link=link,
                       tenant_id=tenant_id, environment=environment, now=now)
    return deepcopy(context)


def _authorize_read(conn, binding):
    from db.repository import conversation_repository as threads, execution_repository
    from services.conversations import ownership
    from services.authorization.identity_link_reader import PostgresIdentityLinkReader
    from services.conversations.identity_link import authorize_current_link

    tenant, environment = threads.scope(conn)
    _validate("Binding", binding, tenant)
    if binding["environment"] != environment:
        raise PermissionError("environment")
    lease = ownership.locked_lease(conn, binding["thread"]["id"])
    execution_repository.assert_agent_revisions(conn, binding)
    authorize_current_link(binding, tenant_id=tenant, read_current=PostgresIdentityLinkReader(conn, binding))
    ownership.check_ai_reply(lease, tenant_id=tenant, now=ownership.database_now(conn),
                             thread=binding["thread"], owner=binding["owner"],
                             expected_epoch=binding["owner_epoch"])
    return tenant


def read_agent_events(conn, binding):
    """在 store_transaction 內交集目前可回放的來源與原事件，保留跨渠道來源身分。"""
    from db.repository import conversation_repository as threads, execution_repository

    tenant = _authorize_read(conn, binding)
    thread = binding["thread"]["id"]
    execution_repository.assert_thread_revision(
        conn, tenant_id=tenant, thread_id=thread, revision=binding["thread_revision"])
    rows = threads.replay(conn, thread_id=thread, case_id=binding["case"]["id"],
                          session_id=binding["session"]["id"], subject_id=binding["subject"]["id"],
                          channel_identity_id=binding["channel_identity"]["id"],
                          resource_id=binding["resource"]["id"], purpose=binding["purpose"])
    ids = {row["event_id"] for row in rows if row["sequence"] <= binding["thread_revision"]}
    if not ids:
        return []
    events = execution_repository.agent_event_envelopes(
        conn, tenant_id=tenant, thread_id=thread, case_id=binding["case"]["id"], event_ids=ids)
    return [ScopedEvent(deepcopy(binding), event) for event in events
            if event["event_id"] in ids and _is_message(event, binding)]


def read_booking_receipts(conn, binding):
    """供 Agent View 在 store_transaction 內重建。只取各任務最新觀察，不重送或取得執行權。"""
    if binding["purpose"] != "BOOK":
        raise PermissionError("booking receipt scope")
    return read_tool_receipts(conn, binding)


def read_tool_receipts(conn, binding):
    from db.repository import execution_repository

    tenant = _authorize_read(conn, binding)
    operation = {"BOOK": "booking.create", "CANCEL": "aftercare.cancel",
                 "RESCHEDULE": "aftercare.reschedule", "REFUND": "aftercare.refund"}.get(binding["purpose"])
    if not operation:
        raise PermissionError("receipt scope")
    history = execution_repository.tool_receipt_history(
        conn, operation=operation, tenant_id=tenant, thread_id=binding["thread"]["id"], case_id=binding["case"]["id"],
        work_id=binding["work"]["id"], revision=binding["thread_revision"])
    return _latest_booking_receipts(binding, history)


def _latest_booking_receipts(binding, history):
    from services.authorization.canonical_json import payload_hash

    rows = []
    previous = 0
    for event, payload in history:
        if (not payload or not previous < event["sequence"] <= binding["thread_revision"]
                or event["retention"] != "RETAINED"):
            raise ValueError("missing or ambiguous receipt history")
        previous = event["sequence"]
        row = ScopedReceipt(binding, **payload)
        result = row.result
        original = result["binding"]
        expected = "booking.create" if result["operation"] == "book" else result["operation"]
        if (event["operation"] != expected or event["content_hash"] != payload_hash(result) or event["event_id"] != result["receipt"]["id"]
                or event["content_ref"] != result["receipt"] or event["correlation_id"] != result["task"]["id"]
                or original["thread_revision"] >= previous
                or any(event[k] != result[k] for k in ("task", "business_key", "request_hash",
                                                       "proposal", "proposal_revision"))
                or any(event[k] != original[k] for k in ("tenant_id", "case", "work", "session",
                                                         "identity_grant", "owner_epoch", "owner_revision"))
                or original["thread"] != binding["thread"]):
            raise ValueError("receipt event mismatch")
        rows.append(row)
    # 先核對所有可讀收據的提案與原鍵，避免最新版遮蔽衝突。序號取自主線，不依 UUID 排序。
    visible, _ = _accepted_receipts(rows, binding)
    latest = {}
    for row in visible.values():
        task = row.result["task"]["id"]
        prior = latest.get(task)
        # 補查沿用原受理快照。終態後不能再依新觀察把原筆送回查核流程。
        if prior and (prior.accepted != row.accepted or prior.operation != row.operation
                      or prior.result["status"] in ("SUCCEEDED", "FAILED")):
            raise ValueError("conflicting booking history")
        latest[task] = row
    return deepcopy(list(latest.values()))
