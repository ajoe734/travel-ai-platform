"""由內部事件消費者在 tenant_transaction 中呼叫。通知與工作均按結果識別計次。"""
from collections.abc import Mapping
import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from db.repository import billing_repository as repo
from db.repository.errors import RepositoryError
from services.delivery.receipt_replay import (
    NOTIFICATION_OPERATION,
    OUTBOX_AGGREGATE,
    OUTBOX_SCHEMA,
    SOURCE_FIELDS,
    _expected_source,
    _uuid,
    replay_notification,
)

_COST_KINDS = frozenset({"VOICE", "MODEL", "MESSAGE", "QUERY", "HUMAN"})
_THREAD_USAGE_SOURCES = frozenset({
    "CONVERSATION_EVENT",
    "REPLY_DELIVERY",
    "VOICE_MEDIA",
    "ASYNC_MEDIA",
    "KNOWLEDGE_RETRIEVAL",
    "HUMAN_HANDOFF",
})
_THREAD_OUTCOMES = frozenset({"SUCCEEDED", "UNCONVERTED", "FAILED", "CANCELLED"})
_HUMAN_LEASE_STATES = ("HUMAN_REQUESTED", "HUMAN_QUEUED", "HUMAN_ACTIVE", "AI_RESUME_PENDING")


def _require_uuid(value: object, name: str) -> str:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, str):
        try:
            return str(UUID(value))
        except ValueError:
            pass
    raise ValueError(f"{name} 必須是有效 UUID")


def _parse_timestamp(value: object, name: str) -> datetime:
    if isinstance(value, datetime) and value.utcoffset() is not None:
        return value
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{name} 必須包含時區") from exc
        if parsed.utcoffset() is not None:
            return parsed
    raise ValueError(f"{name} 必須包含時區")


def _usage_source(store: str, source: object) -> tuple[str, str, str]:
    if not isinstance(source, Mapping):
        raise ValueError("缺少可信耗用來源")
    if not set(source) <= {*SOURCE_FIELDS, "tenant_id"}:
        raise ValueError("耗用來源包含不支援欄位")
    if "tenant_id" in source and _uuid(source["tenant_id"]) != store:
        raise RepositoryError("耗用來源租戶不符")
    return _expected_source(dict(source))


def _verify_notification_dispatch(
    conn,
    store: str,
    *,
    notification_id: object,
    attempt_id: object,
    usage_source: object,
    work_id: object,
    observed_at: datetime,
) -> tuple[str, str, str, str, tuple[str, str, str]]:
    notification = _require_uuid(notification_id, "notification_id")
    attempt = _require_uuid(attempt_id, "attempt_id")
    claimed_work = None if work_id is None else _require_uuid(work_id, "work_id")
    claimed_source = _usage_source(store, usage_source)

    replay = replay_notification(conn, tenant_id=store, notification_id=notification)
    if attempt not in replay.state.attempts:
        raise RepositoryError("派送嘗試不屬於此通知或尚未完成正式派送")

    rows = conn.execute(
        """SELECT payload FROM outbox_event
           WHERE tenant_id=%s AND aggregate_type=%s AND aggregate_id=%s
             AND event_type='DISPATCH' AND schema_version=%s
           ORDER BY sequence""",
        (store, OUTBOX_AGGREGATE, notification, OUTBOX_SCHEMA),
    ).fetchall()
    matched = [
        payload
        for (payload,) in rows
        if isinstance(payload, dict) and _uuid(payload.get("attempt_id")) == attempt
    ]
    if len(matched) != 1:
        raise RepositoryError("無法核對唯一的通知派送事件")

    dispatch_payload = matched[0]
    task_id = _require_uuid(dispatch_payload.get("task_id"), "task_id")
    expected_source = _expected_source(dispatch_payload)
    if claimed_source != expected_source:
        raise RepositoryError("耗用來源與通知派送來源不符")

    found = conn.execute(
        """SELECT t.work_id::text, a.started_at,
                  t.request_snapshot->'notification_id',
                  t.request_snapshot - 'notification_id'
           FROM execution_attempt a
           JOIN execution_task t ON t.tenant_id=a.tenant_id AND t.id=a.task_id
           WHERE a.tenant_id=%s AND a.id=%s AND a.task_id=%s
             AND a.attempt_kind='DISPATCH' AND t.operation=%s
             AND t.kind='ACTION' AND a.request_hash=t.request_hash
             AND jsonb_typeof(t.request_snapshot)='object'""",
        (store, attempt, task_id, NOTIFICATION_OPERATION),
    ).fetchone()
    if found is None or _uuid(found[2]) != notification:
        raise RepositoryError("無法核對持久化通知派送嘗試與工作")
    if isinstance(found[3], dict) and found[3]:
        if _expected_source(found[3]) != expected_source:
            raise RepositoryError("通知任務快照來源與派送事件不符")

    verified_work = _require_uuid(found[0], "work_id")
    if claimed_work is not None and claimed_work != verified_work:
        raise RepositoryError("通知派送所屬工作不符")

    started_at = _parse_timestamp(found[1], "started_at")
    if observed_at.astimezone(timezone.utc) < started_at.astimezone(timezone.utc):
        raise RepositoryError("耗用觀測時間早於通知派送開始時間")

    return verified_work, notification, attempt, task_id, expected_source


def digest(value):
    body = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(body.encode()).hexdigest()


def tenant(conn):
    value, isolation = conn.execute(
        "SELECT current_setting('app.tenant_id', true), current_setting('transaction_isolation')"
    ).fetchone()
    if not value or isolation != "read committed":
        raise RepositoryError("需要已指定租戶的 READ COMMITTED 交易")
    return str(UUID(value))


def contract_at(conn, store, contract_id, at):
    row = conn.execute(
        """SELECT id::text, terms, terms_hash, currency, currency_scale_ref
           FROM billing_contract_version
           WHERE tenant_id=%s AND contract_id=%s AND effective_at <= %s
           ORDER BY effective_at DESC, version DESC LIMIT 1""", (store, contract_id, at)
    ).fetchone()
    if not row or not isinstance(row[1], dict) or digest(row[1]) != row[2]:
        raise RepositoryError("缺少有效契約或條款雜湊不符")
    version, terms, fingerprint, currency, scale = row
    if terms.get("expires_at") is not None:
        end = datetime.fromisoformat(terms["expires_at"])
        if end.utcoffset() is None or at >= end:
            raise RepositoryError("契約已到期")
    return version, terms, fingerprint, currency, scale


def rate_for(terms, kind):
    rates = terms.get("rates")
    rule = rates.get(kind) if isinstance(rates, dict) else None
    unit = {"WORK_COMPLETED": "work", "NOTIFICATION_DELIVERED": "notification"}.get(kind)
    if not unit or not isinstance(rule, dict) or rule.get("unit") != unit:
        raise ValueError("缺少對應計價單位")
    rate = rule.get("minor_units")
    if type(rate) is not int or not 0 <= rate < 2**63:
        raise ValueError("費率必須是非負最小單位整數")
    included = rule.get("included", 0)
    if type(included) is not int or included < 0:
        raise ValueError("契約包含量無效")
    return unit, rate, included


def _work(conn, store, identity):
    # 同時支援 fulfillment 的單筆 evidence_id 與 execution 的 completion_record。
    row = conn.execute(
        """SELECT e.sequence, e.occurred_at, e.payload, w.completion_record
           FROM work_event e JOIN work w ON w.tenant_id=e.tenant_id AND w.id=e.work_id
           WHERE e.tenant_id=%s AND e.work_id=%s AND e.event_type='work.completed'
             AND e.schema_version='1.0' AND w.status='COMPLETED'
           ORDER BY e.sequence LIMIT 1""", (store, identity)
    ).fetchone()
    if not row or not isinstance(row[3], dict):
        raise RepositoryError("尚無已完成工作")
    sequence, at, payload, record = row
    refs = record.get("evidence_refs")
    if not isinstance(refs, list) or not refs:
        raise RepositoryError("缺少完成證據")
    if "completion_record" in payload:
        if payload["completion_record"] != record:
            raise RepositoryError("完成紀錄不一致")
    elif refs != [{"tenant_id": store, "id": payload.get("evidence_id")}]:
        raise RepositoryError("事件與完成證據不一致")
    for ref in refs:
        if ref.get("tenant_id") != store or not conn.execute(
            """SELECT 1 FROM completion_evidence WHERE tenant_id=%s AND work_id=%s
               AND id=%s AND verified_at <= %s""", (store, identity, ref.get("id"), at)
        ).fetchone():
            raise RepositoryError("無法核對工作證據")
    return at, {"sequence": sequence, "evidence_refs": refs}


def _delivery(conn, store, identity):
    replay = replay_notification(conn, tenant_id=store, notification_id=identity)
    if replay.state.status != "DELIVERED" or replay.quarantined or replay.unlinked:
        raise RepositoryError("通知尚未確認送達或回執待查核")
    ids = [key for key, (_, kind) in replay.state.receipts.items() if kind == "DELIVERED"]
    if not ids:
        raise RepositoryError("缺少送達回執")
    rows = conn.execute(
        """SELECT received_at, id::text FROM inbox_event
           WHERE tenant_id=%s AND id=ANY(%s::uuid[]) ORDER BY received_at,id""",
        (store, ids),
    ).fetchall()
    if not rows:
        raise RepositoryError("缺少送達回執")
    if len(rows) > 1:
        recorded = conn.execute(
            """SELECT evidence->>'receipt_id' FROM business_fee_charge
               WHERE tenant_id=%s AND operation='ENTERPRISE_USAGE_FEE' AND business_key=%s""",
            (store, f"result:NOTIFICATION_DELIVERED:{identity}"),
        ).fetchone()
        prior_receipt = _uuid(recorded[0]) if recorded and recorded[0] is not None else None
        if prior_receipt is not None:
            for received_at, receipt_id in rows:
                if _uuid(receipt_id) == prior_receipt:
                    return received_at, {"receipt_id": receipt_id}
    return rows[0][0], {"receipt_id": rows[0][1]}


def charge_result(conn, *, contract_id: str, kind: str, source_id: str):
    """事件只作喚醒。重讀同租戶結果，重送、不同 attempt 或契約切換不另開業務鍵。"""
    store = tenant(conn)
    identity = str(UUID(source_id))
    reader = {"WORK_COMPLETED": _work, "NOTIFICATION_DELIVERED": _delivery}.get(kind)
    if reader is None:
        raise ValueError("不支援的計費事件")
    at, proof = reader(conn, store, identity)
    version, terms, fingerprint, currency, scale = contract_at(conn, store, contract_id, at)
    unit, rate, included = rate_for(terms, kind)
    key = f"result:{kind}:{identity}"
    position = repo.usage_position(conn, tenant_id=store, version_id=version, kind=kind, key=key)
    evidence = dict(proof, source_id=identity, terms_hash=fingerprint, rate_minor_units=rate,
                    position=position, included=included)
    return repo.record_business_fee(
        conn, tenant_id=store, fee_id=str(uuid4()), contract_version_id=version, business_key=key,
        request_hash=digest([key, version, at.astimezone(timezone.utc).isoformat(), evidence]),
        usage_kind=kind, usage_quantity=1, unit=unit, amount_minor_units=rate if position > included else 0,
        currency=currency, currency_scale_ref=scale, occurred_at=at.isoformat(), evidence=evidence,
    )


def record_usage_cost(
    conn,
    *,
    work_id: str | None = None,
    usage_id: str,
    cost_kind: str,
    quantity: int,
    unit: str,
    observed_at: datetime,
    manual_remediation: bool,
    amount_minor_units=None,
    currency=None,
    currency_scale_ref=None,
    provider_usage_ref=None,
    notification_id: str | None = None,
    attempt_id: str | None = None,
    usage_source: Mapping[str, Any] | None = None,
):
    """可信成本收集器提供用量事件與供應商最終金額，案件及接手紀錄取自工作。"""
    store = tenant(conn)
    usage = _require_uuid(usage_id, "usage_id")
    if cost_kind not in _COST_KINDS:
        raise ValueError("不支援的成本類別")
    if (type(quantity) is not int or quantity < 0 or type(manual_remediation) is not bool
            or not isinstance(unit, str) or not unit.strip()
            or not isinstance(observed_at, datetime) or observed_at.utcoffset() is None):
        raise ValueError("用量或時間無效")
    if provider_usage_ref is not None and (
        not isinstance(provider_usage_ref, str) or not provider_usage_ref.strip()
    ):
        raise ValueError("供應商耗用來源無效")
    if amount_minor_units is None:
        if currency is not None or currency_scale_ref is not None:
            raise ValueError("未到成本不得帶幣別")
        status = "INCOMPLETE"
    else:
        if (type(amount_minor_units) is not int or amount_minor_units < 0
                or not isinstance(currency, str) or not currency.strip()
                or not isinstance(currency_scale_ref, str) or not currency_scale_ref.strip()
                or not isinstance(provider_usage_ref, str) or not provider_usage_ref.strip()):
            raise ValueError("缺少正式成本來源或金額")
        status = "ACTUAL"
    has_notification_context = any(v is not None for v in (notification_id, attempt_id, usage_source))
    if cost_kind == "MESSAGE" or has_notification_context:
        if cost_kind != "MESSAGE":
            raise ValueError("通知派送耗用僅支援 MESSAGE 成本類別")
        if notification_id is None or attempt_id is None or usage_source is None:
            raise ValueError("通知派送耗用必須提供 notification_id、attempt_id 與 usage_source")
        work, notification, attempt, task_id, verified_source = _verify_notification_dispatch(
            conn,
            store,
            notification_id=notification_id,
            attempt_id=attempt_id,
            usage_source=usage_source,
            work_id=work_id,
            observed_at=observed_at,
        )
        request_hash = digest([work, usage, cost_kind, unit, quantity, notification, attempt, task_id, *verified_source])
        evidence = {
            "work_id": work,
            "usage_id": usage,
            "notification_id": notification,
            "attempt_id": attempt,
            "task_id": task_id,
            "source": {
                "connector_account_id": verified_source[0],
                "environment": verified_source[1],
                "producer": verified_source[2],
            },
        }
    else:
        if work_id is None:
            raise ValueError("非通知耗用必須提供 work_id")
        work = _require_uuid(work_id, "work_id")
        request_hash = digest([work, usage, cost_kind, unit, quantity])
        evidence = {"work_id": work, "usage_id": usage}
    row = conn.execute(
        """SELECT w.case_id::text,w.status,EXISTS (
               SELECT 1 FROM work_event e WHERE e.tenant_id=w.tenant_id AND e.work_id=w.id
                 AND e.event_type='work.taken_over')
           FROM work w WHERE w.tenant_id=%s AND w.id=%s""", (store, work)
    ).fetchone()
    outcomes = {"COMPLETED": "SUCCEEDED", "FAILED": "FAILED", "CANCELLED": "CANCELLED"}
    if not row or row[1] not in outcomes:
        raise RepositoryError("尚無工作終態")
    return repo.record_operational_cost(
        conn, tenant_id=store, cost_id=str(uuid4()), case_id=row[0], order_id=None,
        business_key=f"usage:{usage}", request_hash=request_hash,
        cost_kind=cost_kind, outcome=outcomes[row[1]], cost_status=status,
        manual_remediation=manual_remediation or row[2] or cost_kind == "HUMAN",
        quantity=str(quantity), unit=unit, amount_minor_units=amount_minor_units,
        currency=currency, currency_scale_ref=currency_scale_ref, provider_usage_ref=provider_usage_ref,
        occurred_at=observed_at.isoformat(), evidence=evidence,
    )


def record_notification_usage_cost(
    conn,
    *,
    notification_id: str,
    attempt_id: str,
    usage_id: str,
    source: Mapping[str, Any],
    quantity: int,
    unit: str,
    observed_at: datetime,
    manual_remediation: bool,
    work_id: str | None = None,
    amount_minor_units=None,
    currency=None,
    currency_scale_ref=None,
    provider_usage_ref=None,
):
    """經正式通知重播核實歸屬後，沿用 record_usage_cost 寫入單一帳本。"""
    return record_usage_cost(
        conn,
        work_id=work_id,
        usage_id=usage_id,
        cost_kind="MESSAGE",
        quantity=quantity,
        unit=unit,
        observed_at=observed_at,
        manual_remediation=manual_remediation,
        amount_minor_units=amount_minor_units,
        currency=currency,
        currency_scale_ref=currency_scale_ref,
        provider_usage_ref=provider_usage_ref,
        notification_id=notification_id,
        attempt_id=attempt_id,
        usage_source=source,
    )


def _optional_uuid(value: object, name: str) -> str | None:
    return None if value is None else _require_uuid(value, name)


def _check_not_before(observed_at: datetime, started_at: object, label: str) -> None:
    start = _parse_timestamp(started_at, label)
    if observed_at.astimezone(timezone.utc) < start.astimezone(timezone.utc):
        raise RepositoryError(f"耗用觀測時間早於{label}")


def _verify_session_for_case(
    conn,
    store: str,
    *,
    thread: str,
    session_id: str,
    case_id: str,
    error_message: str,
) -> str:
    row = conn.execute(
        """SELECT cs.channel
           FROM channel_session cs
           JOIN case_conversation cc
             ON (cc.tenant_id, cc.case_id, cc.conversation_id)
              = (cs.tenant_id, %s, cs.conversation_id)
           WHERE cs.tenant_id=%s AND cs.thread_id=%s AND cs.id=%s
             AND (cs.case_id IS NULL OR cs.case_id=%s)""",
        (case_id, store, thread, session_id, case_id),
    ).fetchone()
    if row is None:
        raise RepositoryError(error_message)
    return row[0]


def _verify_conversation_event_usage(
    conn,
    store: str,
    *,
    thread: str,
    source_ref: str | None,
    cost_kind: str,
    claimed_session: str | None,
    claimed_case: str | None,
    claimed_work: str | None,
    observed_at: datetime,
) -> tuple[str, str | None, str | None, str | None, str, str, bool, dict[str, Any]]:
    if source_ref is None:
        raise ValueError("CONVERSATION_EVENT 耗用必須提供 source_ref_id")
    row = conn.execute(
        """SELECT e.id::text, e.session_id::text, e.conversation_id::text, e.case_id::text,
                  e.work_id::text, e.task_id::text, e.event_type, s.channel,
                  e.envelope->>'occurred_at',
                  CASE WHEN jsonb_typeof(e.envelope->'evidence_links')='array'
                       THEN jsonb_array_length(e.envelope->'evidence_links') ELSE 0 END
           FROM conversation_event e
           JOIN channel_session s
             ON (s.tenant_id, s.id, s.thread_id, s.conversation_id)
              = (e.tenant_id, e.session_id, e.thread_id, e.conversation_id)
           WHERE e.tenant_id=%s AND e.thread_id=%s AND e.id=%s""",
        (store, thread, source_ref),
    ).fetchone()
    if row is None:
        raise RepositoryError("無法核對所屬主線的對話事件")
    ev_id, ev_session, ev_conv, ev_case, ev_work, ev_task, ev_type, channel, occurred_raw, link_count = row
    compatible = {
        "MODEL": ev_type in ("AI_RESPONSE", "TOOL_RECEIPT", "TRANSCRIPT"),
        "MESSAGE": ev_type in ("INBOUND_MESSAGE", "AI_RESPONSE", "HUMAN_RESPONSE", "DELIVERY"),
        "QUERY": link_count > 0 or ev_type == "TOOL_RECEIPT",
        "VOICE": channel == "VOICE" and ev_type in ("TRANSCRIPT", "AI_RESPONSE", "HUMAN_RESPONSE", "DELIVERY", "TOOL_RECEIPT"),
        "HUMAN": ev_type == "HUMAN_RESPONSE",
    }
    if not compatible.get(cost_kind, False):
        raise ValueError("成本類別與對話事件或渠道不相容")
    if claimed_session is not None and claimed_session != ev_session:
        raise RepositoryError("對話事件所屬 session 不符")
    if ev_case is not None and claimed_case is not None and claimed_case != ev_case:
        raise RepositoryError("對話事件所屬案件不符")
    if ev_work is not None and claimed_work is not None and claimed_work != ev_work:
        raise RepositoryError("對話事件所屬工作不符")
    _check_not_before(observed_at, occurred_raw, "對話事件發生時間")
    extra: dict[str, Any] = {
        "conversation_event_id": ev_id,
        "conversation_id": ev_conv,
        "event_type": ev_type,
        "evidence_links_count": link_count,
    }
    if ev_task is not None:
        extra["task_id"] = ev_task
    return (
        ev_id,
        ev_case or claimed_case,
        ev_work or claimed_work,
        ev_session,
        channel,
        ev_id,
        ev_type == "HUMAN_RESPONSE" or cost_kind == "HUMAN",
        extra,
    )


def _verify_reply_delivery_usage(
    conn,
    store: str,
    *,
    thread: str,
    source_ref: str | None,
    reply_event_id: str | None,
    cost_kind: str,
    claimed_session: str | None,
    claimed_case: str | None,
    claimed_work: str | None,
    observed_at: datetime,
) -> tuple[str, str | None, str | None, str | None, str, str, bool, dict[str, Any]]:
    if cost_kind != "MESSAGE":
        raise ValueError("REPLY_DELIVERY 耗用僅支援 MESSAGE 成本類別")
    if source_ref is None or reply_event_id is None:
        raise ValueError("REPLY_DELIVERY 耗用必須提供 source_ref_id 與 reply_event_id")
    reply = conn.execute(
        """SELECT e.session_id::text, e.conversation_id::text, e.case_id::text,
                  e.work_id::text, e.event_type, s.channel
           FROM conversation_event e
           JOIN channel_session s
             ON (s.tenant_id, s.id, s.thread_id, s.conversation_id)
              = (e.tenant_id, e.session_id, e.thread_id, e.conversation_id)
           WHERE e.tenant_id=%s AND e.thread_id=%s AND e.id=%s
             AND e.event_type IN ('AI_RESPONSE', 'HUMAN_RESPONSE')""",
        (store, thread, reply_event_id),
    ).fetchone()
    if reply is None:
        raise RepositoryError("無法核對所屬主線的回覆事件")
    ev_session, ev_conv, ev_case, ev_work, ev_type, channel = reply
    if claimed_session is not None and claimed_session != ev_session:
        raise RepositoryError("回覆投遞所屬 session 不符")
    if ev_case is not None and claimed_case is not None and claimed_case != ev_case:
        raise RepositoryError("回覆投遞所屬案件不符")
    if ev_work is not None and claimed_work is not None and claimed_work != ev_work:
        raise RepositoryError("回覆投遞所屬工作不符")

    started = conn.execute(
        """SELECT occurred_at
           FROM outbox_event
           WHERE tenant_id=%s AND aggregate_type='CustomerReplyDispatch'
             AND aggregate_id=%s AND event_type='Conversation.DeliveryAttemptStarted'
             AND causation_id=%s
           ORDER BY occurred_at ASC, id ASC LIMIT 1""",
        (store, source_ref, reply_event_id),
    ).fetchone()
    recorded = conn.execute(
        """SELECT occurred_at, payload
           FROM outbox_event
           WHERE tenant_id=%s AND aggregate_type='CustomerReplyDelivery'
             AND aggregate_id=%s AND id=%s
             AND event_type='Conversation.DeliveryAttemptRecorded'""",
        (store, reply_event_id, source_ref),
    ).fetchone()
    if started is None and recorded is None:
        raise RepositoryError("無法核對回覆投遞嘗試紀錄")
    delivery_status = None
    if recorded is not None and isinstance(recorded[1], dict):
        delivery_status = recorded[1].get("status")
    attempt_occurred_at = started[0] if started is not None else recorded[0]
    _check_not_before(observed_at, attempt_occurred_at, "回覆投遞嘗試時間")
    extra: dict[str, Any] = {
        "reply_event_id": reply_event_id,
        "attempt_id": source_ref,
        "conversation_id": ev_conv,
    }
    if delivery_status is not None:
        extra["delivery_status"] = delivery_status
    return (
        source_ref,
        ev_case or claimed_case,
        ev_work or claimed_work,
        ev_session,
        channel,
        source_ref,
        ev_type == "HUMAN_RESPONSE",
        extra,
    )


def _verify_voice_media_usage(
    conn,
    store: str,
    *,
    thread: str,
    source_ref: str | None,
    cost_kind: str,
    claimed_session: str | None,
    claimed_case: str | None,
    claimed_work: str | None,
    observed_at: datetime,
) -> tuple[str, str | None, str | None, str | None, str, str, bool, dict[str, Any]]:
    if cost_kind not in ("VOICE", "MODEL"):
        raise ValueError("VOICE_MEDIA 耗用僅支援 VOICE 或 MODEL 成本類別")
    if claimed_session is None:
        raise ValueError("VOICE_MEDIA 耗用必須提供 session_id")
    session = conn.execute(
        """SELECT s.id::text, s.conversation_id::text, v.case_id::text, v.created_at
           FROM channel_session s
           JOIN voice_session v ON (v.tenant_id, v.id) = (s.tenant_id, s.voice_id)
           WHERE s.tenant_id=%s AND s.thread_id=%s AND s.id=%s AND s.channel='VOICE'""",
        (store, thread, claimed_session),
    ).fetchone()
    if session is None:
        raise RepositoryError("無法核對所屬主線的語音會話")
    sid, conv_id, voice_case, voice_created_at = session
    if claimed_case is not None and claimed_case != voice_case:
        raise RepositoryError("語音會話所屬案件不符")
    extra: dict[str, Any] = {"conversation_id": conv_id}
    if source_ref is not None:
        media = conn.execute(
            """SELECT occurred_at, payload
               FROM outbox_event
               WHERE tenant_id=%s AND id=%s AND aggregate_type='VoiceGateway'
                 AND aggregate_id=%s AND event_type='VoiceGateway.Media'""",
            (store, source_ref, sid),
        ).fetchone()
        if media is None:
            raise RepositoryError("無法核對所屬語音會話的媒體事件")
        _check_not_before(observed_at, media[0], "語音媒體事件時間")
        payload = media[1] if isinstance(media[1], dict) else {}
        extra["media_event_id"] = source_ref
        for key in ("kind", "generation", "response_id", "call_id"):
            if key in payload and payload[key] is not None:
                extra["media_kind" if key == "kind" else key] = payload[key]
        source_identity = source_ref
    else:
        _check_not_before(observed_at, voice_created_at, "語音會話建立時間")
        source_identity = sid
    return (source_identity, voice_case, claimed_work, sid, "VOICE", source_identity, False, extra)


def _verify_async_media_usage(
    conn,
    store: str,
    *,
    thread: str,
    source_ref: str | None,
    cost_kind: str,
    claimed_session: str | None,
    claimed_case: str | None,
    claimed_work: str | None,
    observed_at: datetime,
) -> tuple[str, str | None, str | None, str | None, str, str, bool, dict[str, Any]]:
    if cost_kind not in ("VOICE", "MODEL", "MESSAGE"):
        raise ValueError("ASYNC_MEDIA 耗用僅支援 VOICE、MODEL 或 MESSAGE 成本類別")
    if source_ref is None:
        raise ValueError("ASYNC_MEDIA 耗用必須提供 source_ref_id")
    media = conn.execute(
        """SELECT m.id::text, m.case_id::text, m.media_kind, m.status, m.created_at
           FROM asynchronous_media_intake m
           JOIN thread_case tc ON (tc.tenant_id, tc.case_id) = (m.tenant_id, m.case_id)
           WHERE m.tenant_id=%s AND tc.thread_id=%s AND m.id=%s""",
        (store, thread, source_ref),
    ).fetchone()
    if media is None:
        raise RepositoryError("無法核對所屬主線的非同步媒體紀錄")
    media_id, media_case, media_kind, media_status, created_at = media
    if claimed_case is not None and claimed_case != media_case:
        raise RepositoryError("非同步媒體所屬案件不符")
    _check_not_before(observed_at, created_at, "非同步媒體接收時間")
    channel = "ASYNC_MEDIA"
    if claimed_session is not None:
        channel = _verify_session_for_case(
            conn, store, thread=thread, session_id=claimed_session,
            case_id=media_case, error_message="非同步媒體所屬 session 與案件不符",
        )
    return (
        media_id,
        media_case,
        claimed_work,
        claimed_session,
        channel,
        media_id,
        False,
        {"media_intake_id": media_id, "media_kind": media_kind, "media_status": media_status},
    )


def _verify_knowledge_retrieval_usage(
    conn,
    store: str,
    *,
    thread: str,
    source_ref: str | None,
    cost_kind: str,
    claimed_session: str | None,
    claimed_case: str | None,
    claimed_work: str | None,
    observed_at: datetime,
) -> tuple[str, str | None, str | None, str | None, str, str, bool, dict[str, Any]]:
    if cost_kind != "QUERY":
        raise ValueError("KNOWLEDGE_RETRIEVAL 耗用僅支援 QUERY 成本類別")
    if source_ref is None:
        raise ValueError("KNOWLEDGE_RETRIEVAL 耗用必須提供 source_ref_id")
    ev = conn.execute(
        """SELECT e.id::text, e.session_id::text, e.conversation_id::text, e.case_id::text,
                  e.work_id::text, s.channel, e.envelope->>'occurred_at',
                  jsonb_array_length(e.envelope->'evidence_links')
           FROM conversation_event e
           JOIN channel_session s
             ON (s.tenant_id, s.id, s.thread_id, s.conversation_id)
              = (e.tenant_id, e.session_id, e.thread_id, e.conversation_id)
           WHERE e.tenant_id=%s AND e.thread_id=%s AND e.id=%s
             AND jsonb_typeof(e.envelope->'evidence_links')='array'
             AND jsonb_array_length(e.envelope->'evidence_links') > 0""",
        (store, thread, source_ref),
    ).fetchone()
    if ev is not None:
        ev_id, ev_session, ev_conv, ev_case, ev_work, channel, occurred_raw, link_count = ev
        if claimed_session is not None and claimed_session != ev_session:
            raise RepositoryError("檢索引用事件所屬 session 不符")
        if ev_case is not None and claimed_case is not None and claimed_case != ev_case:
            raise RepositoryError("檢索引用事件所屬案件不符")
        if ev_work is not None and claimed_work is not None and claimed_work != ev_work:
            raise RepositoryError("檢索引用事件所屬工作不符")
        _check_not_before(observed_at, occurred_raw, "檢索引用事件時間")
        return (
            ev_id,
            ev_case or claimed_case,
            ev_work or claimed_work,
            ev_session,
            channel,
            ev_id,
            False,
            {"conversation_event_id": ev_id, "conversation_id": ev_conv, "evidence_links_count": link_count},
        )
    voice_query = conn.execute(
        """SELECT o.id::text, s.id::text, s.conversation_id::text, v.case_id::text,
                  o.event_type, o.occurred_at
           FROM outbox_event o
           JOIN voice_session v ON (v.tenant_id, v.id) = (o.tenant_id, o.correlation_id)
           JOIN channel_session s ON (s.tenant_id, s.voice_id) = (v.tenant_id, v.id)
           WHERE o.tenant_id=%s AND o.id=%s AND s.thread_id=%s
             AND o.aggregate_type='VoiceQuery'
             AND o.event_type LIKE 'VoiceQuery%%'""",
        (store, source_ref, thread),
    ).fetchone()
    if voice_query is None:
        raise RepositoryError("無法核對所屬主線的知識檢索證據")
    qid, sid, conv_id, v_case, ev_type, occurred_at = voice_query
    if claimed_session is not None and claimed_session != sid:
        raise RepositoryError("語音檢索事件所屬 session 不符")
    if claimed_case is not None and claimed_case != v_case:
        raise RepositoryError("語音檢索事件所屬案件不符")
    _check_not_before(observed_at, occurred_at, "語音檢索事件時間")
    return (
        qid,
        v_case,
        claimed_work,
        sid,
        "VOICE",
        qid,
        False,
        {"voice_query_event_id": qid, "conversation_id": conv_id, "event_type": ev_type},
    )


def _verify_human_handoff_usage(
    conn,
    store: str,
    *,
    thread: str,
    source_ref: str | None,
    cost_kind: str,
    claimed_session: str | None,
    claimed_case: str | None,
    claimed_work: str | None,
    observed_at: datetime,
) -> tuple[str, str | None, str | None, str | None, str, str, bool, dict[str, Any]]:
    if cost_kind != "HUMAN":
        raise ValueError("HUMAN_HANDOFF 耗用僅支援 HUMAN 成本類別")
    if source_ref is None:
        raise ValueError("HUMAN_HANDOFF 耗用必須提供 source_ref_id")
    lease_ev = conn.execute(
        """SELECT occurred_at, payload->>'state', payload->>'owner_epoch'
           FROM outbox_event
           WHERE tenant_id=%s AND aggregate_type='Thread' AND aggregate_id=%s
             AND id=%s AND event_type='Thread.LeaseEvent'
             AND payload->>'state' IN ('HUMAN_REQUESTED', 'HUMAN_QUEUED', 'HUMAN_ACTIVE', 'AI_RESUME_PENDING')""",
        (store, thread, source_ref),
    ).fetchone()
    if lease_ev is not None:
        _check_not_before(observed_at, lease_ev[0], "人工接手租約事件時間")
        if claimed_case is None:
            raise ValueError("Thread 耗用必須歸屬可核對的 case_id")
        channel = "THREAD"
        if claimed_session is not None:
            channel = _verify_session_for_case(
                conn, store, thread=thread, session_id=claimed_session,
                case_id=claimed_case, error_message="人工接手所屬 session 與案件不符",
            )
        return (
            source_ref,
            claimed_case,
            claimed_work,
            claimed_session,
            channel,
            source_ref,
            True,
            {"handoff_source": "Thread.LeaseEvent", "lease_state": lease_ev[1], "owner_epoch": lease_ev[2]},
        )

    transfer = conn.execute(
        """SELECT vt.id::text, s.id::text, s.conversation_id::text, vs.case_id::text,
                  vt.status, vt.created_at
           FROM voice_transfer vt
           JOIN voice_session vs ON (vs.tenant_id, vs.id) = (vt.tenant_id, vt.session_id)
           JOIN channel_session s ON (s.tenant_id, s.voice_id) = (vs.tenant_id, vs.id)
           WHERE vt.tenant_id=%s AND vt.id=%s AND s.thread_id=%s""",
        (store, source_ref, thread),
    ).fetchone()
    if transfer is not None:
        tid, sid, conv_id, v_case, t_status, created_at = transfer
        if claimed_session is not None and claimed_session != sid:
            raise RepositoryError("語音轉接所屬 session 不符")
        if claimed_case is not None and claimed_case != v_case:
            raise RepositoryError("語音轉接所屬案件不符")
        _check_not_before(observed_at, created_at, "語音轉接建立時間")
        return (
            tid,
            v_case,
            claimed_work,
            sid,
            "VOICE",
            tid,
            True,
            {"handoff_source": "voice_transfer", "transfer_status": t_status, "conversation_id": conv_id},
        )

    takeover = conn.execute(
        """SELECT oe.aggregate_id::text, oe.occurred_at
           FROM outbox_event oe
           JOIN thread_case tc ON (tc.tenant_id, tc.case_id) = (oe.tenant_id, oe.aggregate_id)
           WHERE oe.tenant_id=%s AND oe.id=%s AND tc.thread_id=%s
             AND oe.aggregate_type='Case' AND oe.event_type='Conversation.TAKEOVER'""",
        (store, source_ref, thread),
    ).fetchone()
    if takeover is not None:
        t_case, occurred_at = takeover
        if claimed_case is not None and claimed_case != t_case:
            raise RepositoryError("人工接管事件所屬案件不符")
        _check_not_before(observed_at, occurred_at, "人工接管事件時間")
        channel = "THREAD"
        if claimed_session is not None:
            channel = _verify_session_for_case(
                conn, store, thread=thread, session_id=claimed_session,
                case_id=t_case, error_message="人工接管所屬 session 與案件不符",
            )
        return (
            source_ref,
            t_case,
            claimed_work,
            claimed_session,
            channel,
            source_ref,
            True,
            {"handoff_source": "Conversation.TAKEOVER"},
        )

    human_ev = conn.execute(
        """SELECT e.id::text, e.session_id::text, e.conversation_id::text, e.case_id::text,
                  e.work_id::text, s.channel, e.envelope->>'occurred_at'
           FROM conversation_event e
           JOIN channel_session s
             ON (s.tenant_id, s.id, s.thread_id, s.conversation_id)
              = (e.tenant_id, e.session_id, e.thread_id, e.conversation_id)
           WHERE e.tenant_id=%s AND e.thread_id=%s AND e.id=%s
             AND e.event_type='HUMAN_RESPONSE'""",
        (store, thread, source_ref),
    ).fetchone()
    if human_ev is not None:
        ev_id, ev_session, ev_conv, ev_case, ev_work, channel, occurred_raw = human_ev
        if claimed_session is not None and claimed_session != ev_session:
            raise RepositoryError("人工回覆所屬 session 不符")
        if ev_case is not None and claimed_case is not None and claimed_case != ev_case:
            raise RepositoryError("人工回覆所屬案件不符")
        if ev_work is not None and claimed_work is not None and claimed_work != ev_work:
            raise RepositoryError("人工回覆所屬工作不符")
        _check_not_before(observed_at, occurred_raw, "人工回覆發生時間")
        return (
            ev_id,
            ev_case or claimed_case,
            ev_work or claimed_work,
            ev_session,
            channel,
            ev_id,
            True,
            {"handoff_source": "HUMAN_RESPONSE", "conversation_id": ev_conv},
        )
    raise RepositoryError("無法核對所屬主線的人工接手證據")


def _verify_thread_usage_source(
    conn,
    store: str,
    *,
    thread: str,
    source_kind: str,
    source_ref: str | None,
    cost_kind: str,
    claimed_session: str | None,
    claimed_case: str | None,
    claimed_work: str | None,
    reply_event_id: str | None,
    observed_at: datetime,
) -> tuple[str, str | None, str | None, str | None, str, str, bool, dict[str, Any]]:
    if source_kind == "CONVERSATION_EVENT":
        return _verify_conversation_event_usage(
            conn, store, thread=thread, source_ref=source_ref, cost_kind=cost_kind,
            claimed_session=claimed_session, claimed_case=claimed_case,
            claimed_work=claimed_work, observed_at=observed_at,
        )
    if source_kind == "REPLY_DELIVERY":
        return _verify_reply_delivery_usage(
            conn, store, thread=thread, source_ref=source_ref, reply_event_id=reply_event_id,
            cost_kind=cost_kind, claimed_session=claimed_session, claimed_case=claimed_case,
            claimed_work=claimed_work, observed_at=observed_at,
        )
    if source_kind == "VOICE_MEDIA":
        return _verify_voice_media_usage(
            conn, store, thread=thread, source_ref=source_ref, cost_kind=cost_kind,
            claimed_session=claimed_session, claimed_case=claimed_case,
            claimed_work=claimed_work, observed_at=observed_at,
        )
    if source_kind == "ASYNC_MEDIA":
        return _verify_async_media_usage(
            conn, store, thread=thread, source_ref=source_ref, cost_kind=cost_kind,
            claimed_session=claimed_session, claimed_case=claimed_case,
            claimed_work=claimed_work, observed_at=observed_at,
        )
    if source_kind == "KNOWLEDGE_RETRIEVAL":
        return _verify_knowledge_retrieval_usage(
            conn, store, thread=thread, source_ref=source_ref, cost_kind=cost_kind,
            claimed_session=claimed_session, claimed_case=claimed_case,
            claimed_work=claimed_work, observed_at=observed_at,
        )
    return _verify_human_handoff_usage(
        conn, store, thread=thread, source_ref=source_ref, cost_kind=cost_kind,
        claimed_session=claimed_session, claimed_case=claimed_case,
        claimed_work=claimed_work, observed_at=observed_at,
    )


def record_thread_usage_cost(
    conn,
    *,
    thread_id: str,
    source_kind: str,
    source_ref_id: str | None = None,
    usage_id: str,
    cost_kind: str,
    quantity: int,
    unit: str,
    observed_at: datetime,
    manual_remediation: bool = False,
    case_id: str | None = None,
    session_id: str | None = None,
    reply_event_id: str | None = None,
    work_id: str | None = None,
    order_id: str | None = None,
    outcome: str | None = None,
    amount_minor_units=None,
    currency=None,
    currency_scale_ref=None,
    provider_usage_ref=None,
):
    """將統一 Thread／媒體／訊息／檢索／人工接手耗用核實後寫入單一 operational_cost_record。"""
    store = tenant(conn)
    thread = _require_uuid(thread_id, "thread_id")
    usage = _require_uuid(usage_id, "usage_id")
    source_ref = _optional_uuid(source_ref_id, "source_ref_id")
    claimed_case = _optional_uuid(case_id, "case_id")
    claimed_session = _optional_uuid(session_id, "session_id")
    claimed_reply = _optional_uuid(reply_event_id, "reply_event_id")
    claimed_work = _optional_uuid(work_id, "work_id")
    verified_order = _optional_uuid(order_id, "order_id")

    if source_kind not in _THREAD_USAGE_SOURCES:
        raise ValueError("不支援的 Thread 耗用來源類別")
    if cost_kind not in _COST_KINDS:
        raise ValueError("不支援的成本類別")
    if (type(quantity) is not int or quantity < 0 or type(manual_remediation) is not bool
            or not isinstance(unit, str) or not unit.strip()
            or not isinstance(observed_at, datetime) or observed_at.utcoffset() is None):
        raise ValueError("用量或時間無效")
    if provider_usage_ref is not None and (
        not isinstance(provider_usage_ref, str) or not provider_usage_ref.strip()
    ):
        raise ValueError("供應商耗用來源無效")
    if amount_minor_units is None:
        if currency is not None or currency_scale_ref is not None:
            raise ValueError("未到成本不得帶幣別")
        status = "INCOMPLETE"
    else:
        if (type(amount_minor_units) is not int or amount_minor_units < 0
                or not isinstance(currency, str) or not currency.strip()
                or not isinstance(currency_scale_ref, str) or not currency_scale_ref.strip()
                or not isinstance(provider_usage_ref, str) or not provider_usage_ref.strip()):
            raise ValueError("缺少正式成本來源或金額")
        status = "ACTUAL"

    (
        source_identity,
        resolved_case,
        resolved_work,
        resolved_session,
        channel,
        recorded_ref_id,
        source_manual,
        extra_evidence,
    ) = _verify_thread_usage_source(
        conn,
        store,
        thread=thread,
        source_kind=source_kind,
        source_ref=source_ref,
        cost_kind=cost_kind,
        claimed_session=claimed_session,
        claimed_case=claimed_case,
        claimed_work=claimed_work,
        reply_event_id=claimed_reply,
        observed_at=observed_at,
    )
    resolved_session = _optional_uuid(resolved_session, "session_id")
    if resolved_case is None:
        raise ValueError("Thread 耗用必須歸屬可核對的 case_id")
    if not conn.execute(
        "SELECT 1 FROM thread_case WHERE tenant_id=%s AND thread_id=%s AND case_id=%s",
        (store, thread, resolved_case),
    ).fetchone():
        raise RepositoryError("案件不屬於此對話主線")
    if resolved_session is not None:
        _verify_session_for_case(
            conn, store, thread=thread, session_id=resolved_session,
            case_id=resolved_case, error_message="session 與案件關聯不符",
        )

    if verified_order is not None:
        order_row = conn.execute(
            "SELECT status FROM order_record WHERE tenant_id=%s AND id=%s AND case_id=%s",
            (store, verified_order, resolved_case),
        ).fetchone()
        if order_row is None:
            raise RepositoryError("訂單不屬於此案件")
        order_status = order_row[0]
    else:
        order_status = None

    work_taken_over = False
    if resolved_work is not None:
        work_row = conn.execute(
            """SELECT w.status, EXISTS (
                   SELECT 1 FROM work_event e WHERE e.tenant_id=w.tenant_id AND e.work_id=w.id
                     AND e.event_type='work.taken_over'
               )
               FROM work w WHERE w.tenant_id=%s AND w.id=%s AND w.case_id=%s""",
            (store, resolved_work, resolved_case),
        ).fetchone()
        outcomes = {"COMPLETED": "SUCCEEDED", "FAILED": "FAILED", "CANCELLED": "CANCELLED"}
        if not work_row or work_row[0] not in outcomes:
            raise RepositoryError("尚無工作終態或工作不屬於此案件")
        resolved_outcome = outcomes[work_row[0]]
        if outcome is not None and outcome != resolved_outcome:
            raise ValueError("指定結果與工作終態不符")
        work_taken_over = bool(work_row[1])
    else:
        resolved_outcome = "UNCONVERTED" if outcome is None else outcome
        if resolved_outcome not in _THREAD_OUTCOMES:
            raise ValueError("不支援的耗用結果狀態")
        if resolved_outcome == "SUCCEEDED":
            has_confirmed_order = order_status in ("CONFIRMED", "COMPLETED")
            has_verified_work = bool(conn.execute(
                """SELECT 1 FROM work w
                   JOIN completion_evidence e ON (e.tenant_id, e.work_id) = (w.tenant_id, w.id)
                   WHERE w.tenant_id=%s AND w.case_id=%s AND w.status='COMPLETED'
                     AND e.verified_at IS NOT NULL""",
                (store, resolved_case),
            ).fetchone())
            if not has_confirmed_order and not has_verified_work:
                raise RepositoryError("無已確認訂單或已驗證完成工作時不得標示 SUCCEEDED")
        if resolved_outcome == "UNCONVERTED" and verified_order is not None:
            has_capture = bool(conn.execute(
                """SELECT 1 FROM payment WHERE tenant_id=%s AND order_id=%s
                     AND captured_amount_minor_units > 0""",
                (store, verified_order),
            ).fetchone())
            if has_capture:
                raise RepositoryError("已收款訂單不得標示為 UNCONVERTED")

    final_manual = bool(manual_remediation or source_manual or work_taken_over or cost_kind == "HUMAN")
    request_hash = digest([
        "thread_usage",
        thread,
        resolved_case,
        resolved_work,
        verified_order,
        usage,
        source_kind,
        source_identity,
        cost_kind,
        unit,
        quantity,
        channel,
        resolved_session,
    ])
    evidence: dict[str, Any] = {
        "usage_id": usage,
        "thread_id": thread,
        "case_id": resolved_case,
        "channel": channel,
        "source_kind": source_kind,
        "source_ref_id": recorded_ref_id,
        **extra_evidence,
    }
    if resolved_session is not None:
        evidence["session_id"] = resolved_session
    if resolved_work is not None:
        evidence["work_id"] = resolved_work
    if verified_order is not None:
        evidence["order_id"] = verified_order

    return repo.record_operational_cost(
        conn,
        tenant_id=store,
        cost_id=str(uuid4()),
        case_id=resolved_case,
        order_id=verified_order,
        business_key=f"usage:{usage}",
        request_hash=request_hash,
        cost_kind=cost_kind,
        outcome=resolved_outcome,
        cost_status=status,
        manual_remediation=final_manual,
        quantity=str(quantity),
        unit=unit,
        amount_minor_units=amount_minor_units,
        currency=currency,
        currency_scale_ref=currency_scale_ref,
        provider_usage_ref=provider_usage_ref,
        occurred_at=observed_at.isoformat(),
        evidence=evidence,
    )
