"""據點通知 worker。交易只保留責任與證據，渠道 I/O 由外層在提交後執行。"""
from datetime import datetime, timedelta
from uuid import uuid4

from connectors.idempotency import request_hash
from db.repository import approval_repository, execution_repository as tasks, work_repository as works
from db.repository.outbox_inbox_repository import record_inbound_event
from services.execution.engine import _default_capability_check
from services.fulfillment import booking_conditions_met, database_time, verified_supply_ids
from services.delivery.dispatch_policy import dispatch_denial, _stream_id
from services.delivery.notification_events import append_notification_dispatch, _stream
from services.delivery.orders import CONTRACT, eligible, order_context
from services.delivery.receipt_replay import (
    NOTIFICATION_OPERATION, RECEIPT_KINDS, RECEIPT_SCHEMA, _expected_source, replay_notification,
)
from services.delivery.result_snapshot import original_result, snapshot_from


def _current_task(conn, tenant, task):
    current = tasks.get_execution_task(conn, tenant_id=tenant, task_id=task["id"])
    if (current is None or current["tenant_id"] != tenant or current["work_id"] != task["work_id"]
            or current["business_key"] != task["business_key"]):
        raise ValueError("delivery task unavailable")
    return current


def _load(conn, tenant, work_id, note):
    key = f"{NOTIFICATION_OPERATION}:{note}"
    task = tasks.get_execution_task_by_business_key(
        conn, tenant_id=tenant, operation=NOTIFICATION_OPERATION, business_key=key)
    if not task or task["work_id"] != work_id or task["postcondition_version"] != CONTRACT:
        raise ValueError("unknown delivery task")
    snapshot = task["request_snapshot"]
    order_id = snapshot["transaction_id"]
    work, order = order_context(conn, tenant, work_id, order_id)
    events = _stream(conn, tenant, note)
    condition = conn.execute("""
        SELECT status, required_for_completion, channel, external_ref, evidence_id
        FROM notification_condition WHERE tenant_id=%s AND work_id=%s AND id=%s AND business_key=%s
        FOR UPDATE
    """, (tenant, work_id, note, key)).fetchone()
    task = _current_task(conn, tenant, task)
    route = snapshot["route"]
    if (not condition or condition[1:4] != (snapshot["required"], route["channel_id"], snapshot["voucher_ref"])
            or snapshot["notification_id"] != note or task["kind"] != "ACTION"
            or note != _stream_id(tenant, order_id, snapshot["slot"], str(snapshot["order_revision"]))
            or task["request_hash"] != request_hash(snapshot) or task["request_snapshot"] != snapshot
            or task["postcondition"] != {"delivery_requirement": "DELIVERED"}
            or snapshot_from(snapshot) != original_result(events)
            or any(event["task_id"] != task["id"] for event in events[1:])
            or snapshot["account_id"] != _expected_source(snapshot)[0]
            or snapshot["environment"] != order["environment"]
            or work["principal"] != {"actor_kind": "CUSTOMER", "actor_id": route["subject_id"]}):
        raise ValueError("delivery binding mismatch")
    return task, work, order, condition


def _action(conn, task, work, order, replay, now):
    state = replay.state
    snapshot = task["request_snapshot"]
    if state.status in ("DELIVERED", "UNKNOWN", "ACCEPTED"):
        return state.next_action
    if task["status"] == "CANCELLED":
        return "REVIEW_ALTERNATIVE" if state.required else "SUPERSEDED"
    if replay.unlinked or replay.quarantined:
        return "RECONCILE"
    if (not eligible(order, snapshot["slot"]) or snapshot["order_revision"] != order["revision"]
            or (snapshot["slot"] != "VOUCHER" and snapshot["voucher_ref"] != order["reference"])):
        return "REVIEW_ALTERNATIVE" if state.required else "SUPERSEDED"
    if (work["status"] not in ("VERIFYING", "COMPLETED", "RUNNING")
            or order["owner"].get("actor_kind") not in ("AI_AGENT", "SYSTEM")
            or task["owner_revision"] != order["epoch"]):
        return "REVIEW_ALTERNATIVE"
    if snapshot["due_at"] and datetime.fromisoformat(snapshot["due_at"]) > now:
        return "SCHEDULED"
    if not _default_capability_check(conn, tenant_id=state.tenant_id, work=work, task=task, as_of=now.isoformat()):
        return "REVIEW_ALTERNATIVE"
    if state.status == "FAILED":
        return replay.resend.action
    reason = dispatch_denial(conn, tenant=state.tenant_id, notification_id=state.notification_id,
        transaction_id=state.transaction_id, route=snapshot["route"], source=_expected_source(snapshot), evidence=[])
    return "REVIEW_ALTERNATIVE" if reason else "SEND"


def _follow_up(conn, task, action, now):
    scope = dict(tenant_id=task["tenant_id"], task_id=task["id"])
    if action in ("NONE", "SUPERSEDED"):
        opened = works.get_open_escalation_for_task(conn, **scope)
        if opened:
            works.resolve_escalation(conn, tenant_id=task["tenant_id"], escalation_id=opened["id"],
                                     resolution_ref=task["business_key"] + ":" + action)
    elif action in ("RECONCILE", "REVIEW_ALTERNATIVE", "RESEND_NOTIFICATION", "WAIT"):
        works.create_escalation_if_absent(conn, **scope, work_id=task["work_id"],
            escalation_id=str(uuid4()), reason=f"通知待接續 {action}",
            owner={"actor_kind": "SYSTEM", "actor_id": "00000000-0000-4000-8000-000000000099"},
            due_at=(now + timedelta(hours=1)).isoformat())


def _finish_booking(conn, work, now):
    scope = dict(tenant_id=work["tenant_id"], work_id=work["id"])
    if (work["work_type"] != "BOOKING" or work["status"] != "VERIFYING"
            or work["completion_contract_version"] != "booking-completion-v1"
            or any(works.list_outstanding_obligations(conn, **scope).values())):
        return
    conditions = work["completion_conditions"]
    if not booking_conditions_met(conditions, verified_supply_ids(works.list_completion_evidence(conn, **scope))):
        return
    ids = list(dict.fromkeys(c["evidence_ref"] for c in conditions))
    ids.extend(str(row[0]) for row in conn.execute("""
        SELECT evidence_id FROM notification_condition WHERE tenant_id=%s AND work_id=%s
          AND required_for_completion AND status='DELIVERED' ORDER BY id
    """, (work["tenant_id"], work["id"])).fetchall())
    works.update_work_status(conn, **scope, expected_revision=work["revision"], new_status="COMPLETED",
        completion_record=dict(evidence_refs=[dict(tenant_id=work["tenant_id"], id=i) for i in ids],
            verifier_version=CONTRACT, completed_at=now, completion_contract_version=work["completion_contract_version"]))
    works.append_work_event(conn, **scope, event_type="work.completed", schema_version="1.0",
                            payload={"evidence_ids": ids}, occurred_at=now)


def _sync(conn, task, work, condition, replay, now):
    state = replay.state
    tenant, note = state.tenant_id, state.notification_id
    status = "QUEUED" if state.status == "PENDING" else state.status
    if condition[0] == "DELIVERED" or condition[0] == status:
        return
    evidence_id = None
    if status == "DELIVERED":
        receipt = next(i for i, (_, kind) in state.receipts.items() if kind == "DELIVERED")
        source = conn.execute("""
            SELECT connector_account_id, environment, source_event_id, raw_hash, received_at
            FROM inbox_event WHERE tenant_id=%s AND id=%s AND processing_status IN ('RECEIVED','PROCESSED')
            FOR SHARE
        """, (tenant, receipt)).fetchone()
        if source is None:
            raise ValueError("delivery receipt unavailable")
        account, environment, revision, digest, observed = source
        evidence_id = str(uuid4())
        works.create_completion_evidence(conn, tenant_id=tenant, work_id=work["id"], task_id=task["id"],
            evidence_id=evidence_id, evidence_type="NOTIFICATION_DELIVERED", environment=environment,
            external_ref=state.voucher_ref, observed_at=observed, verified_at=now.isoformat(),
            source_account=str(account), source_revision=revision, payload_ref=receipt, payload_hash=digest,
            verifier_version=CONTRACT)
    conn.execute("""UPDATE notification_condition SET status=%s,evidence_id=%s
                    WHERE tenant_id=%s AND id=%s""", (status, evidence_id, tenant, note))
    target = {"ACCEPTED": "WAITING", "DELIVERED": "DONE", "FAILED": "FAILED", "UNKNOWN": "UNKNOWN"}[status]
    if task["status"] != target:
        tasks.update_task_status(conn, tenant_id=tenant, task_id=task["id"], expected_revision=task["revision"],
                                 new_status=target)
    if evidence_id and state.required:
        _finish_booking(conn, work, now.isoformat())


def review(conn, *, tenant_id, work_id, notification_id, dispatch=None, holder="notification-worker", read_only=False):
    """重播並接續責任。只有明確的 worker 派送命令可保留一次新的外部操作。"""
    if dispatch is not None:
        approval_repository.lock_authority(conn, tenant_id)
    task, work, order, condition = _load(conn, tenant_id, work_id, notification_id)
    scope = dict(tenant_id=tenant_id, notification_id=notification_id)
    replay = replay_notification(conn, **scope)
    now = database_time(conn)
    action = _action(conn, task, work, order, replay, now)
    if condition[0] == "DELIVERED" and replay.state.status != "DELIVERED":
        action = "RECONCILE"
    if not read_only:
        _sync(conn, task, work, condition, replay, now)
    if not read_only and dispatch is not None and action in ("SEND", "RESEND_NOTIFICATION"):
        task = _current_task(conn, tenant_id, task)
        if dispatch.authorize(conn, tenant_id=tenant_id, work=work, task=task, now=now) is not True:
            action = "REVIEW_ALTERNATIVE"
        else:
            return _reserve(conn, task, now, holder)
    if not read_only:
        _follow_up(conn, task, action, now)
    return dict(notification_id=notification_id, status=replay.state.status, next_action=action,
                read=replay.state.read, attempts=dict(replay.state.attempts), receipts=dict(replay.state.receipts),
                unlinked=replay.unlinked, quarantined=replay.quarantined, slot=task["request_snapshot"]["slot"],
                required=replay.state.required, due_at=task["request_snapshot"]["due_at"])


def _reserve(conn, task, now, holder):
    snapshot = task["request_snapshot"]
    scope = dict(tenant_id=task["tenant_id"], task_id=task["id"])
    lease = tasks.acquire_lease(conn, **scope, holder=holder, now=now.isoformat(),
        lease_until=(now + timedelta(seconds=30)).isoformat(), allowed_statuses=("NEW", "FAILED"))
    if not lease:
        raise ValueError("notification unavailable")
    fence = lease["lease_fence_token"]
    attempt = str(uuid4())
    tasks.record_attempt(conn, **scope, attempt_id=attempt, attempt_no=tasks.next_attempt_no(conn, **scope),
        attempt_kind="DISPATCH", fence_token=fence, request_hash=task["request_hash"], started_at=now.isoformat())
    append_notification_dispatch(conn, **scope, notification_id=snapshot["notification_id"], attempt_id=attempt)
    tasks.update_task_status(conn, **scope, expected_revision=task["revision"], new_status="UNKNOWN", fence_token=fence)
    tasks.release_lease(conn, **scope, fence_token=fence)
    conn.execute("UPDATE notification_condition SET status='UNKNOWN' WHERE tenant_id=%s AND id=%s",
                 (task["tenant_id"], snapshot["notification_id"]))
    _follow_up(conn, task, "RECONCILE", now)
    return dict(attempt_id=attempt, business_key=task["business_key"], snapshot=snapshot)


def receive(conn, *, tenant_id, work_id, notification_id, attempt_id, source_event_id, kind, source):
    """限已驗簽的渠道適配器。來源取自驗簽上下文，與預期來源交由重播器比對。"""
    if kind not in RECEIPT_KINDS or not isinstance(source_event_id, str) or not source_event_id.strip():
        raise ValueError("invalid receipt")
    _load(conn, tenant_id, work_id, notification_id)
    account, environment, producer = _expected_source(source)
    payload = dict(schema=RECEIPT_SCHEMA, notification_id=notification_id, attempt_id=attempt_id, receipt_kind=kind)
    inbox = record_inbound_event(conn, tenant_id=tenant_id, event_id=str(uuid4()), connector_account_id=account,
        environment=environment, producer=producer, source_event_id=source_event_id,
        raw_hash=request_hash(payload), raw_payload=payload)
    row = inbox.require_row()
    result = review(conn, tenant_id=tenant_id, work_id=work_id, notification_id=notification_id)
    receipt = row["id"]
    if inbox.outcome == inbox.CREATED and receipt in result["receipts"]:
        attempt, event = result["receipts"][receipt]
        observations = tasks.list_observations_for_attempt(conn, tenant_id=tenant_id, attempt_id=attempt)
        tasks.append_observation(conn, tenant_id=tenant_id, attempt_id=attempt, sequence=len(observations) + 1,
            observed_at=row["received_at"], transport_result="RESPONSE_RECEIVED",
            outcome={"ACCEPTED": "PENDING", "DELIVERED": "SUCCEEDED"}.get(event, event),
            external_ref=source_event_id, evidence_ref=receipt)
    return result


def notification_center(conn, *, tenant_id, work_id):
    """依既有工作權限取得通知與跟催狀態，不建立派送。"""
    rows = conn.execute("""
        SELECT n.id FROM notification_condition n JOIN execution_task t
        ON (t.tenant_id,t.work_id,t.business_key)=(n.tenant_id,n.work_id,n.business_key)
        WHERE n.tenant_id=%s AND n.work_id=%s AND t.operation=%s AND t.postcondition_version=%s
        ORDER BY t.created_at,n.id
    """, (tenant_id, work_id, NOTIFICATION_OPERATION, CONTRACT)).fetchall()
    return [review(conn, tenant_id=tenant_id, work_id=work_id, notification_id=str(row[0]), read_only=True) for row in rows]


def due_notifications(conn, *, tenant_id):
    """排程器只選未送且已到期項目。失敗須另經補送命令，未知只查核。"""
    rows = conn.execute("""
        SELECT n.work_id, n.id FROM notification_condition n JOIN execution_task t
        ON (t.tenant_id,t.work_id,t.business_key)=(n.tenant_id,n.work_id,n.business_key)
        WHERE n.tenant_id=%s AND t.operation=%s AND t.postcondition_version=%s
          AND n.status='QUEUED' AND t.status='NEW'
          AND (t.next_run_at IS NULL OR t.next_run_at<=clock_timestamp())
        ORDER BY t.next_run_at NULLS FIRST,t.id
    """, (tenant_id, NOTIFICATION_OPERATION, CONTRACT)).fetchall()
    return [dict(tenant_id=tenant_id, work_id=str(work), notification_id=str(note)) for work, note in rows]
