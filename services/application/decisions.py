"""工作台的必要處理事項。列出待商家決定的訂位與退款，並投影單筆決定的目前狀態。

只讀既有 decision_request。確認 nonce、核准、拒絕與執行前核對仍由 booking 與 refunds 的原流程處理。
"""
from services.authorization.temporal import is_at_or_before
from services.workbench.errors import VersionConflictError

KINDS = {"BOOKING_APPROVAL": "booking", "AFTERCARE_EXCEPTION": "refund"}
SERVICES = dict(lodging="住宿", transport="交通", experience="體驗", ticket="票券", travel_service="旅行服務")
TICKETS = dict(UNUSED="未使用", PARTIAL="部分使用", USED="已使用", NOT_TICKETED="未出票")


def is_manager(conn, tenant, actor):
    return bool(conn.execute("""SELECT 1 FROM store_membership WHERE tenant_id=%s
        AND actor_id=%s AND store_role='MANAGER'""", (tenant, actor)).fetchone())


def content(decision_type, payload):
    """原因、證據摘要、影響與金額，全部取自批准綁定的同一份內容。"""
    kind = KINDS[decision_type]
    if kind == "booking":
        quote = payload["quote"]
        currency = quote["currency"]
        return dict(kind=kind, amount=str(quote["total_amount_minor_units"]), currency=currency,
            reason="旅客已同意這份報價，向供應商訂位需要商家核准。",
            evidence_summary=(f"{SERVICES.get(quote['kind'], quote['kind'])}，{quote['party_size']} 人，"
                f"單價 {quote['unit_price_minor_units']} {currency}（最小單位）。"
                f"價格於 {quote['price_source']['observed_at']}、名額於 {quote['inventory_source']['observed_at']} 向來源查得。"
                f"旅客同意紀錄 {payload['required_consent_refs'][0]['id']}。"),
            impact="核准後才會向供應商送出訂位，訂位確認後依報價條件收款。逾期未決定就不會送出。")
    order, source, rule = payload["order"], payload["source"], payload["decision"]
    payment, currency = order["payment"], order["currency"]

    def money(value):
        return f"{value} {currency}（最小單位）"

    limit = f"自動退款上限 {money(rule['limit'])}"
    reason = {
        "OVER_LIMIT": f"退款 {money(rule['total'])}超出{limit}",
        "OVER_BUDGET": f"退款 {money(rule['total'])}超出剩餘的退款預算 {money(rule.get('budget_remaining'))}，{limit}",
    }.get(rule["reason"], f"適用的退款政策互相矛盾，不能自動處理。退款 {money(rule['total'])}，{limit}")
    return dict(kind=kind, amount=str(source["amount"]), currency=currency, discretionary=rule["discretionary"],
        reason=f"{reason}，其中 {money(rule['discretionary'])}需要商家裁量。",
        evidence_summary=(f"原訂單 {order['order_id']}，已收 {money(payment['captured'])}，"
            f"已退 {money(payment['refunded'])}，處理中 {money(payment['reserved'])}。"
            f"票券{TICKETS.get(source['ticket']['state'], '狀態待查')}。適用政策 {source['policy_version']}。"),
        impact="同意後仍須旅客確認，才會退回原付款途徑。維持原條件就不會退這筆款項。")


def pending(journey, context):
    """尚未處理、未到期的決定，期限近的在前。內容是否仍有效由開啟時的 view 核對。"""
    tenant, store = context.tenant_id, journey.store
    if tenant != store["store"]:
        raise PermissionError
    with journey.repository.short_tx(tenant) as conn:
        rows = conn.execute("""SELECT d.id::text,d.work_id::text,d.decision_type,d.display_payload,d.expires_at
            FROM decision_request d JOIN work w ON (w.tenant_id,w.id)=(d.tenant_id,d.work_id)
            WHERE d.tenant_id=%s AND w.case_id=%s AND d.status='PENDING' AND d.expires_at>clock_timestamp()
            AND w.status NOT IN ('COMPLETED','FAILED','CANCELLED')
            AND (d.decision_type='BOOKING_APPROVAL' OR
                 (d.decision_type='AFTERCARE_EXCEPTION' AND d.display_payload->>'operation'='REFUND'))
            ORDER BY d.expires_at,d.id""", (tenant, store["case"])).fetchall()
    items = []
    for decision, work, decision_type, payload, expires_at in rows:
        shown = content(decision_type, payload)
        items.append(dict(id=work if shown["kind"] == "booking" else decision, expires_at=expires_at,
                          **{k: shown[k] for k in ("kind", "reason", "amount", "currency")}))
    return dict(items=items, view_state="READY" if items else "EMPTY")


def expired(conn, decision):
    """以資料庫目前時間核對期限。須在取得所有需要的鎖之後才呼叫，等鎖的時間才會算進去。"""
    return is_at_or_before(decision["expires_at"], conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat())


def view(conn, decision, shown, unchanged, actor):
    """畫面內容與目前狀態。shown 是 content() 的結果。已處理、過期或內容已變更時照樣回傳，讓畫面說明為什麼不能再決定。"""
    tenant, status = decision["tenant_id"], decision["status"]
    decided_by = None
    if status == "PENDING":
        same = unchanged()  # 會等候訂單或預算的鎖，因此先核對內容，再核對期限。
        status = "EXPIRED" if expired(conn, decision) else "PENDING" if same else "CHANGED"
    elif status == "APPROVED":
        decided_by, revoked = conn.execute("""SELECT a.approved_by,EXISTS (SELECT FROM approval_revocation r
            WHERE (r.tenant_id,r.approval_id)=(a.tenant_id,a.id) AND r.effective_at<=clock_timestamp())
            FROM approval_record a WHERE a.tenant_id=%s AND a.decision_id=%s AND a.reviewed_revision=%s""",
            (tenant, decision["id"], decision["revision"])).fetchone()
        status = "REVOKED" if revoked else status
    elif status == "REJECTED":
        row = conn.execute("""SELECT response_snapshot->'rejected_by' FROM idempotency_key_record
            WHERE tenant_id=%s AND actor_id=%s AND operation='authorization.rejection' AND idempotency_key=%s""",
            (tenant, decision["id"], str(decision["revision"]))).fetchone()
        decided_by = row and row[0]
    work = conn.execute("SELECT status FROM work WHERE tenant_id=%s AND id=%s",
                        (tenant, decision["work_id"]["id"])).fetchone()[0]
    return dict(shown,
        id=decision["id"], revision=decision["revision"], payload_hash=decision["payload_hash"],
        work_id=decision["work_id"]["id"], work_status=work, status=status, expires_at=decision["expires_at"],
        options=decision["options"], selected_option_id=decision.get("selected_option_id"),
        decided_by=(decided_by or {}).get("actor_id"), can_decide=is_manager(conn, tenant, actor))


def require_open(shown, body, changed):
    """送出與畫面用同一個判定：店長、目前版本、仍待決定。changed 說明內容變更後該怎麼做。"""
    if not shown["can_decide"]:
        raise PermissionError
    binding = {k: shown[k] for k in ("id", "revision", "payload_hash")}
    if type(body["revision"]) is not int or {k: body[k] for k in binding} != binding:
        raise VersionConflictError("決策內容已改變")
    if shown["status"] != "PENDING":
        raise VersionConflictError({"EXPIRED": "決策已過期", "CHANGED": changed}.get(shown["status"], "決策已處理"))
