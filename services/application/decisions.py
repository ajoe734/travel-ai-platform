"""工作台的必要處理事項。列出待商家決定的訂位與退款，並投影單筆決定的目前狀態。

只讀既有 decision_request。確認 nonce、核准、拒絕與執行前核對仍由 booking 與 refunds 的原流程處理。
"""
from contextlib import contextmanager

from psycopg.errors import InsufficientPrivilege

from services.authorization.repository import PostgresAuthorizationRepository
from services.authorization.temporal import is_at_or_before
from services.workbench.errors import VersionConflictError, WorkbenchError

KINDS = {"BOOKING_APPROVAL": "booking", "AFTERCARE_EXCEPTION": "refund"}
SERVICES = dict(lodging="住宿", transport="交通", experience="體驗", ticket="票券", travel_service="旅行服務")
# 決策不再屬於旅客同意的報價或原試算時，畫面與拒絕送出用同一句說明。
CHANGED = dict(booking="報價、需求或旅客同意已變更，須重新報價", refund="訂單、付款或政策已變更，須重新試算")
TICKETS = dict(UNUSED="未使用", PARTIAL="部分使用", USED="已使用", NOT_TICKETED="未出票")


def store_roles(conn, tenant, actor):
    """目前有效的店內角色。沒有任何角色就沒有檢視權，只有店長可以決定。"""
    return {role for role, in conn.execute("""SELECT store_role FROM store_membership WHERE tenant_id=%s
        AND actor_id=%s""", (tenant, actor)).fetchall()}


def require_member(conn, tenant, actor):
    """等鎖之後重新核對。資格到期後所有資料列都查不到，先核對才不會誤報成查無此筆。"""
    roles = store_roles(conn, tenant, actor)
    if not roles:
        raise PermissionError
    return roles


@contextmanager
def member_tx(repository, tenant):
    """決定所用的交易。寫入前等鎖時資格也可能到期，資料庫的據點限制會拒絕寫入，整筆回滾。

    此時重新開啟交易核對資格：已失效由 short_tx 拒絕，資格仍在就是資料庫授權設定錯誤，照原樣拋出。
    """
    try:
        with repository.short_tx(tenant) as conn:
            yield conn
    except InsufficientPrivilege:
        with repository.short_tx(tenant):
            raise


def is_manager(conn, tenant, actor):
    return "MANAGER" in store_roles(conn, tenant, actor)


def content(decision_type, payload, matched=True):
    """原因、證據摘要、影響與金額，全部取自旅客同意的報價或原試算。

    matched 為 False 表示目前的決策已不是這份內容，只說明已變更，不說旅客已同意或仍可裁量。
    """
    kind = KINDS[decision_type]
    if kind == "booking":
        quote = payload["quote"]
        currency = quote["currency"]
        return dict(kind=kind, amount=str(quote["total_amount_minor_units"]), currency=currency,
            reason="旅客已同意這份報價，向供應商訂位需要商家核准。" if matched else CHANGED[kind] + "。",
            evidence_summary=(f"{SERVICES.get(quote['kind'], quote['kind'])}，{quote['party_size']} 人，"
                f"單價 {quote['unit_price_minor_units']} {currency}（最小單位）。"
                f"價格於 {quote['price_source']['observed_at']}、名額於 {quote['inventory_source']['observed_at']} 向來源查得。"
                f"旅客同意紀錄 {payload['required_consent_refs'][0]['id']}{'' if matched else '，不能用於這份決定'}。"),
            impact="核准後才會向供應商送出訂位，訂位確認後依報價條件收款。逾期未決定就不會送出。" if matched else
                   "這筆決定不會向供應商送出訂位。")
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
        reason=f"{reason}，其中 {money(rule['discretionary'])}需要商家裁量。" if matched else CHANGED[kind] + "。",
        evidence_summary=(f"原訂單 {order['order_id']}，已收 {money(payment['captured'])}，"
            f"已退 {money(payment['refunded'])}，處理中 {money(payment['reserved'])}。"
            f"票券{TICKETS.get(source['ticket']['state'], '狀態待查')}。適用政策 {source['policy_version']}。"),
        impact="同意後仍須旅客確認，才會退回原付款途徑。維持原條件就不會退這筆款項。" if matched else
               "這筆決定不會退回款項。")


def pending(journey, context):
    """尚未處理、未到期的決定，期限近的在前。

    以決定的來源為準：訂位是旅客同意的報價，退款是試算。識別、工作、金額與原因都取自來源，不取自決策目前的版本，
    因此失配的一筆只會說明已變更，仍連到原來的工作。這裡不等鎖，需求、訂單與付款是否仍相同由開啟時的 view 核對。
    來源本身已無法核對時沒有可信的內容可以顯示，只回報筆數，不影響其他項目。
    """
    from .booking import BookingAuthority
    from .refunds import POLICY, bound
    from .runtime import ACTOR
    tenant, store = context.tenant_id, journey.store
    if tenant != store["store"]:
        raise PermissionError
    items, unavailable = [], 0
    with journey.repository.short_tx(tenant) as conn:
        bookings = conn.execute("""SELECT DISTINCT ON (d.id) d.id::text,d.expires_at,q.work_id::text
            FROM decision_request q JOIN work w ON (w.tenant_id,w.id)=(q.tenant_id,q.work_id)
            JOIN idempotency_key_record i ON (i.tenant_id,i.actor_id)=(q.tenant_id,q.id)
                AND i.operation='authorization.offline-consent' AND i.idempotency_key='1'
            JOIN decision_request d ON d.tenant_id=i.tenant_id
                AND d.id=(i.response_snapshot->>'merchant_decision')::uuid
            WHERE q.tenant_id=%s AND w.case_id=%s AND q.decision_type='BOOKING_QUOTE_APPROVAL'
            AND w.work_type='BOOKING' AND w.status NOT IN ('COMPLETED','FAILED','CANCELLED')
            AND d.status='PENDING' AND d.expires_at>clock_timestamp()
            ORDER BY d.id,q.revision""", (tenant, store["case"])).fetchall()
        previews = conn.execute("""SELECT d.id::text,d.expires_at,p.preview_payload,p.payload_hash
            FROM remedy_preview p JOIN work w ON (w.tenant_id,w.id)=(p.tenant_id,p.work_id)
            JOIN decision_request d ON (d.tenant_id,d.id)=(p.tenant_id,p.id)
            WHERE p.tenant_id=%s AND p.case_id=%s AND p.work_id=%s AND p.policy_version=%s
            AND w.status NOT IN ('COMPLETED','FAILED','CANCELLED')
            AND d.status='PENDING' AND d.expires_at>clock_timestamp()""",
            (tenant, store["case"], store["work"], POLICY)).fetchall()

        def booking(decision, work):
            auth = BookingAuthority(conn, store, work, merchant=True)
            if not auth.confirmed or auth.confirmed["merchant_decision"] != decision:
                return None  # 同一工作已改用較新的報價，這筆舊決策沒有入口可以開啟。
            d = auth.repo.get_decision_latest(tenant, decision)
            return work, content("BOOKING_APPROVAL", auth.target, matched=auth.bound(d) and auth.consented())

        def refund(decision, plan, digest):
            d = PostgresAuthorizationRepository(conn, tenant_id=tenant, authority=None).get_decision_latest(tenant, decision)
            return decision, content("AFTERCARE_EXCEPTION", plan, matched=bound(d, plan, digest))

        for project, rows in ((booking, bookings), (refund, previews)):
            for decision, expires_at, *source in rows:
                try:
                    found = project(decision, *source)
                except (LookupError, TypeError, ValueError, PermissionError, WorkbenchError):
                    unavailable += 1
                    continue
                if found:
                    key, shown = found
                    items.append(dict(id=key, expires_at=expires_at,
                                      **{k: shown[k] for k in ("kind", "reason", "amount", "currency")}))
        require_member(conn, tenant, ACTOR)
    items.sort(key=lambda item: (item["expires_at"], item["id"]))
    return dict(items=items, view_state="READY" if items or unavailable else "EMPTY",
                **(dict(unavailable=unavailable) if unavailable else {}))


def expired(conn, decision):
    """以資料庫目前時間核對期限。須在取得所有需要的鎖之後才呼叫，等鎖的時間才會算進去。"""
    return is_at_or_before(decision["expires_at"], conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat())


def view(conn, decision, work, describe, bound, unchanged, actor):
    """畫面內容與目前狀態。已處理、過期或內容已變更時照樣回傳，讓畫面說明為什麼不能再決定。

    work 是報價或試算所屬的工作，describe(matched) 是同一來源的 content()。兩者不取自決策，失配時才不會連到別的工作。
    bound 是決策仍屬於這個來源，不論處理與否都要成立，否則不顯示它的狀態、選項與決定人。
    unchanged() 是待決定的內容仍可執行，只在尚未處理時核對。
    店內角色只決定能不能看與能不能決定，不影響內容是否變更。
    """
    tenant, status = decision["tenant_id"], decision["status"]
    row = None
    if not bound:
        status = "CHANGED"
    elif status == "PENDING":
        same = unchanged()  # 會等候訂單或預算的鎖，因此先核對內容，再核對期限。
        status = "EXPIRED" if expired(conn, decision) else "PENDING" if same else "CHANGED"
    elif status == "APPROVED":
        row = conn.execute("""SELECT a.approved_by,EXISTS (SELECT FROM approval_revocation r
            WHERE (r.tenant_id,r.approval_id)=(a.tenant_id,a.id) AND r.effective_at<=clock_timestamp())
            FROM approval_record a WHERE a.tenant_id=%s AND a.decision_id=%s AND a.reviewed_revision=%s""",
            (tenant, decision["id"], decision["revision"])).fetchone()
        status = "REVOKED" if row and row[1] else status
    elif status == "REJECTED":
        row = conn.execute("""SELECT response_snapshot->'rejected_by' FROM idempotency_key_record
            WHERE tenant_id=%s AND actor_id=%s AND operation='authorization.rejection' AND idempotency_key=%s""",
            (tenant, decision["id"], str(decision["revision"]))).fetchone()
    found = conn.execute("SELECT status FROM work WHERE tenant_id=%s AND id=%s", (tenant, work)).fetchone()
    # 最後才核對資格。此時仍有效，前面查不到的資料列就不是因為資格到期。
    roles = require_member(conn, tenant, actor)
    if not found:
        raise PermissionError
    decided_by = row and row[0]
    return dict(describe(status != "CHANGED"),
        id=decision["id"], revision=decision["revision"], payload_hash=decision["payload_hash"],
        work_id=work, work_status=found[0], status=status, expires_at=decision["expires_at"],
        options=decision["options"] if bound else [],
        selected_option_id=decision.get("selected_option_id") if bound else None,
        decided_by=(decided_by or {}).get("actor_id"), can_decide="MANAGER" in roles)


def require_open(shown, body):
    """送出與畫面用同一個判定：店長、目前版本、仍待決定。"""
    if not shown["can_decide"]:
        raise PermissionError
    binding = {k: shown[k] for k in ("id", "revision", "payload_hash")}
    if type(body["revision"]) is not int or {k: body[k] for k in binding} != binding:
        raise VersionConflictError("決策內容已改變")
    if shown["status"] != "PENDING":
        raise VersionConflictError({"EXPIRED": "決策已過期", "CHANGED": CHANGED[shown["kind"]]}.get(
            shown["status"], "決策已處理"))
