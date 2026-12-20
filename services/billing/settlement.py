"""消費已入庫的收款與成功退款。金額只取自 payment、refund 與契約。"""
from uuid import UUID, uuid4

from db.repository import billing_repository as repo
from db.repository.errors import RepositoryError
from services.billing.results import contract_at, tenant


def split_capture(amount, attribution, terms):
    rules = terms.get("settlement_bps", {}).get(attribution)
    if not isinstance(rules, dict) or set(rules) != {"PLATFORM_REVENUE", "CHANNEL_COMMISSION"}:
        raise ValueError("缺少歸因對應的結算規則")
    if (any(type(v) is not int or v < 0 for v in rules.values()) or sum(rules.values()) > 10000
            or (attribution != "CHANNEL_CUSTOMER" and rules["CHANNEL_COMMISSION"])):
        raise ValueError("結算比例與渠道歸因不符")
    values = {kind: amount * bps // 10000 for kind, bps in rules.items()}
    values["SUPPLIER_PAYABLE"] = amount - sum(values.values())
    values["GMV"] = amount
    return {kind: value for kind, value in sorted(values.items()) if value}


def settle_capture(conn, *, payment_id: str, contract_id: str):
    store = tenant(conn)
    payment = str(UUID(payment_id))
    with conn.transaction():
        row = conn.execute(
            """SELECT p.order_id::text,p.captured_amount_minor_units,p.currency,p.currency_scale_ref,
                      p.created_at,a.attribution_kind
               FROM payment p JOIN order_attribution a USING (tenant_id,order_id)
               WHERE p.tenant_id=%s AND p.id=%s AND p.captured_amount_minor_units>0
               FOR SHARE OF p""", (store, payment)
        ).fetchone()
        if not row:
            raise RepositoryError("缺少收款或不可變訂單歸因")
        order, amount, currency, scale, at, attribution = row
        version, terms, fingerprint, code, ref = contract_at(conn, store, contract_id, at)
        if (currency, scale) != (code, ref):
            raise RepositoryError("契約與收款幣別或尺度不同")
        parts = split_capture(amount, attribution, terms)
        return [repo.record_settlement_entry(
            conn, tenant_id=store, entry_id=str(uuid4()), order_id=order, contract_version_id=version,
            attribution_kind=attribution, entry_kind=kind, business_key=f"capture:{payment}:{kind}",
            amount_minor_units=value, currency=currency, currency_scale_ref=scale,
            basis={"payment_id": payment, "terms_hash": fingerprint, "captured": amount},
            occurred_at=at.isoformat(),
        ) for kind, value in parts.items()]


def allocate_refund(originals, previous, amount):
    """按累計比例取整，各層餘數保留至後續退款。各項均單調、全退時恰好歸零。"""
    total = originals["GMV"]
    if previous < 0 or amount <= 0 or previous + amount > total:
        raise RepositoryError("退款超過剩餘收款")
    # 先分供應商與其餘兩項，再於其餘金額分佣金，避免各自取整使單次沖回失衡。
    def cumulative(value):
        supplier = value * originals.get("SUPPLIER_PAYABLE", 0) // total
        rest = total - originals.get("SUPPLIER_PAYABLE", 0)
        commission = (value - supplier) * originals.get("CHANNEL_COMMISSION", 0) // rest if rest else 0
        return {"GMV": value, "SUPPLIER_PAYABLE": supplier, "CHANNEL_COMMISSION": commission,
                "PLATFORM_REVENUE": value - supplier - commission}

    start, end = cumulative(previous), cumulative(previous + amount)
    return {key: end[key] - start[key] for key in originals if end[key] > start[key]}


def settle_refund(conn, *, refund_id: str):
    store = tenant(conn)
    refund = str(UUID(refund_id))
    with conn.transaction():
        row = conn.execute(
            """SELECT p.id::text,r.amount_minor_units,r.updated_at,p.captured_amount_minor_units,
                      p.order_id::text,p.currency,p.currency_scale_ref
               FROM refund r JOIN payment p ON p.tenant_id=r.tenant_id AND p.id=r.payment_id
               WHERE r.tenant_id=%s AND r.id=%s AND r.state='SUCCEEDED'
                 AND r.currency=p.currency AND r.currency_scale_ref=p.currency_scale_ref
                 AND r.evidence IS NOT NULL AND r.provider_refund_id IS NOT NULL
               FOR UPDATE OF p""", (store, refund)
        ).fetchone()
        if not row:
            raise RepositoryError("缺少同幣別已成功退款")
        payment, amount, at, captured, order, currency, scale = row
        rows = conn.execute(
            """SELECT id::text,entry_kind,amount_minor_units FROM settlement_entry
               WHERE tenant_id=%s AND order_id=%s AND currency=%s AND currency_scale_ref=%s
                 AND business_key='capture:' || %s || ':' || entry_kind AND reversal_of IS NULL
                 AND basis->>'payment_id'=%s ORDER BY entry_kind""",
            (store, order, currency, scale, payment, payment)
        ).fetchall()
        ids = {kind: key for key, kind, _ in rows}
        originals = {kind: value for _, kind, value in rows}
        if originals.get("GMV") != captured or sum(originals.values()) != 2 * captured:
            raise RepositoryError("原收款尚未完整入帳")
        prior = conn.execute(
            """SELECT refund_id::text, -amount_minor_units, basis FROM settlement_entry
               WHERE tenant_id=%s AND reversal_of=%s""", (store, ids["GMV"])
        ).fetchall()
        previous = sum(value for _, value, _ in prior)
        for identity, _, basis in prior:
            if identity == refund:
                previous = basis["previous_minor_units"]
        parts = allocate_refund(originals, previous, amount)
        return [repo.record_settlement_reversal(
            conn, tenant_id=store, reversal_id=str(uuid4()), refund_id=refund,
            original_entry_id=ids[kind], business_key=f"refund:{refund}:{kind}",
            amount_minor_units=value, occurred_at=at.isoformat(),
            basis={"payment_id": payment, "previous_minor_units": previous, "refund_minor_units": amount},
        ) for kind, value in parts.items()]
