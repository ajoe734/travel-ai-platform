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
