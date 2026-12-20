"""由內部事件消費者在 tenant_transaction 中呼叫。通知與工作均按結果識別計次。"""
import hashlib
import json
from datetime import datetime, timezone
from uuid import UUID, uuid4

from db.repository import billing_repository as repo
from db.repository.errors import RepositoryError
from services.delivery.receipt_replay import replay_notification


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
    return unit, rate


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
    ids = [key for key, (_, kind) in replay.state.receipts.items() if kind in ("DELIVERED", "READ")]
    row = conn.execute(
        """SELECT received_at, id::text FROM inbox_event
           WHERE tenant_id=%s AND id=ANY(%s::uuid[]) ORDER BY received_at,id LIMIT 1""", (store, ids)
    ).fetchone()
    if not row:
        raise RepositoryError("缺少送達回執")
    return row[0], {"receipt_id": row[1]}


def charge_result(conn, *, contract_id: str, kind: str, source_id: str):
    """事件只作喚醒。重讀同租戶結果，重送、不同 attempt 或契約切換不另開業務鍵。"""
    store = tenant(conn)
    identity = str(UUID(source_id))
    reader = {"WORK_COMPLETED": _work, "NOTIFICATION_DELIVERED": _delivery}.get(kind)
    if reader is None:
        raise ValueError("不支援的計費事件")
    at, proof = reader(conn, store, identity)
    version, terms, fingerprint, currency, scale = contract_at(conn, store, contract_id, at)
    unit, rate = rate_for(terms, kind)
    key = f"result:{kind}:{identity}"
    evidence = dict(proof, source_id=identity, terms_hash=fingerprint, rate_minor_units=rate)
    return repo.record_business_fee(
        conn, tenant_id=store, fee_id=str(uuid4()), contract_version_id=version, business_key=key,
        request_hash=digest([key, version, at.astimezone(timezone.utc).isoformat(), evidence]),
        usage_kind=kind, usage_quantity=1, unit=unit, amount_minor_units=rate,
        currency=currency, currency_scale_ref=scale, occurred_at=at.isoformat(), evidence=evidence,
    )
