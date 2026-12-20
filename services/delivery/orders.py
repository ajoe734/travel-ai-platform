"""正式訂單的通知計畫。僅供已驗證來源的內部服務在訂單異動交易呼叫。"""
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from connectors.idempotency import request_hash
from db.repository import execution_repository as tasks, full_v1, work_repository as works
from services.delivery.dispatch_policy import _history, _stream_id
from services.delivery.notification_events import append_notification_result
from services.delivery.notification_state import current_reminder, _text
from services.delivery.receipt_replay import _expected_source, SOURCE_FIELDS, NOTIFICATION_OPERATION
from services.delivery.reminder_events import append_reminder_event, STREAM

CONTRACT = "notification-v2"
REMINDERS = ("PRE_TRIP", "PICKUP", "FOLLOW_UP")


@dataclass(frozen=True)
class Notice:
    slot: str
    channel_id: str
    connector_account_id: str
    environment: str
    producer: str
    required: bool = False
    purpose: str = "SERVICE"
    voucher_ref: str | None = None
    due_at: datetime | None = None
    time_zone: str | None = None


def due_utc(instant, zone):
    """來源必須指定 UTC offset，並與訂單當地時區相符（含夏令時間重疊）。"""
    if not isinstance(instant, datetime) or instant.utcoffset() is None:
        raise ValueError("offset required")
    utc = instant.astimezone(timezone.utc)
    local = utc.astimezone(ZoneInfo(_text(zone)))
    if local.replace(tzinfo=None) != instant.replace(tzinfo=None) or local.utcoffset() != instant.utcoffset():
        raise ValueError("order timezone mismatch")
    return utc.isoformat()


def order_context(conn, tenant, work_id, order_id):
    row = conn.execute("""
        SELECT o.status, o.supplier_booking_status, o.supplier_booking_external_ref, o.revision,
               c.current_owner, c.owner_revision, t.environment
        FROM work w JOIN work_context x ON (x.tenant_id,x.work_id)=(w.tenant_id,w.id)
        JOIN order_record o ON (o.tenant_id,o.case_id,o.id)=(w.tenant_id,w.case_id,x.target_id)
        JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
        JOIN tenant t ON t.id=w.tenant_id AND t.organization_id IS NOT NULL
        WHERE w.tenant_id=%s AND w.id=%s AND x.ref_kind='ORDER' AND x.target_tenant_id=w.tenant_id
          AND o.id=%s FOR UPDATE OF w,o,c
    """, (tenant, work_id, order_id)).fetchone()
    if not row:
        raise ValueError("unbound delivery order")
    status, supplier, reference, revision, owner, epoch, env = row
    work = works.get_work(conn, tenant_id=tenant, work_id=work_id)
    return work, dict(status=status, supplier=supplier, reference=reference, revision=revision,
                      owner=owner, epoch=epoch, environment="MOCK" if env == "TEST" else env)


def eligible(order, slot):
    if slot == "CANCELLATION":
        return order["status"] == "CANCELLED"
    return (order["supplier"] == "CONFIRMED" and
            (order["status"] == "CONFIRMED" or
             (slot == "FOLLOW_UP" and order["status"] == "COMPLETED")))


def plan_order(conn, *, tenant_id, work_id, order_id, notices):
    """notices 是本版完整排程。未保留的舊提醒寫入撤銷事件。"""
    order_id = str(UUID(str(order_id)))
    work_id = str(UUID(str(work_id)))
    work, order = order_context(conn, tenant_id, work_id, order_id)
    revision = order["revision"]
    subject = work["principal"]
    if subject.get("actor_kind") != "CUSTOMER":
        raise ValueError("missing customer binding")
    notices = tuple(notices)
    scheduled = {}
    for item in notices:
        slot = item.slot
        if slot in scheduled or slot not in (*REMINDERS, "CONFIRMATION", "VOUCHER", "CHANGE", "CANCELLATION"):
            raise ValueError("invalid or duplicate delivery slot")
        if not eligible(order, slot) or item.environment != order["environment"]:
            raise ValueError("order not eligible")
        if item.purpose != "SERVICE" and (slot != "FOLLOW_UP" or item.required):
            raise ValueError("invalid marketing scope")
        if slot in REMINDERS and item.required:
            raise ValueError("replaceable reminder cannot gate booking")
        if slot == "VOUCHER":
            reference = _text(item.voucher_ref)
        else:
            reference = _text(order["reference"])
        route = dict(subject_id=_text(subject["actor_id"]), channel_id=item.channel_id,
                     purpose=item.purpose, kind="NOTICE")
        due = None
        if slot in REMINDERS:
            route.update(kind="REMINDER", slot=slot, revision=revision)
            due = due_utc(item.due_at, item.time_zone)
        elif item.due_at is not None or item.time_zone is not None:
            raise ValueError("unexpected schedule")
        note = _stream_id(tenant_id, order_id, slot, str(revision))
        key = f"{NOTIFICATION_OPERATION}:{note}"
        result = dict(transaction_id=order_id, voucher_ref=reference, required=item.required, route=route)
        source = dict(zip(SOURCE_FIELDS, _expected_source(vars(item))))
        snapshot = dict(result, **source, notification_id=note, slot=slot, order_revision=revision,
                        due_at=due, time_zone=item.time_zone, account_id=source["connector_account_id"])
        append_notification_result(conn, tenant_id=tenant_id, notification_id=note, **result)
        existing = tasks.get_execution_task_by_business_key(
            conn, tenant_id=tenant_id, operation=NOTIFICATION_OPERATION, business_key=key)
        if existing is None:
            full_v1.queue_notification(conn, tenant_id=tenant_id, notification_id=note, work_id=work_id,
                contract_version=work["completion_contract_version"], condition_id=note,
                required=item.required, business_key=key, channel=item.channel_id, external_ref=reference)
        task = tasks.create_execution_task(conn, tenant_id=tenant_id, task_id=str(uuid4()), work_id=work_id,
            kind="ACTION", operation=NOTIFICATION_OPERATION, business_key=key,
            request_hash=request_hash(snapshot), request_snapshot=snapshot, owner_revision=order["epoch"],
            postcondition_version=CONTRACT, postcondition={"delivery_requirement": "DELIVERED"},
            next_run_at=due)
        if task["work_id"] != work_id or task["request_snapshot"] != snapshot:
            raise ValueError("notification task mismatch")
        scheduled[slot] = note
    for slot in REMINDERS:
        scope = dict(transaction_id=order_id, purpose=slot)
        events = _history(conn, tenant_id, STREAM, scope, [])
        old = current_reminder(events, tenant_id=tenant_id, **scope)
        if old and old.revision < revision:
            previous = tasks.get_execution_task_by_business_key(
                conn, tenant_id=tenant_id, operation=NOTIFICATION_OPERATION,
                business_key=f"{NOTIFICATION_OPERATION}:{old.notification_id}")
            if previous and previous["work_id"] == work_id and previous["postcondition_version"] == CONTRACT:
                tasks.cancel_unsent_task(conn, tenant_id=tenant_id, task_id=previous["id"])
        if slot in scheduled:
            kind = next((e["event_type"] for e in events if e["resource_revision"] == revision),
                        "RESCHEDULED" if events else "SCHEDULED")
            item = next(n for n in notices if n.slot == slot)
            append_reminder_event(conn, tenant_id=tenant_id, **scope, resource_revision=revision,
                event_type=kind, notification_id=scheduled[slot], due_at=due_utc(item.due_at, item.time_zone))
        elif old:
            append_reminder_event(conn, tenant_id=tenant_id, **scope, resource_revision=revision,
                event_type="CANCELLED", notification_id=old.notification_id)
    return scheduled
