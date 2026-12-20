"""正式來源快照的判定。只接受內部 adapter 提供的資料，金額為最小單位。"""
from datetime import datetime
from uuid import UUID

from services.aftercare.complaint_lifecycle import required
from services.authorization.canonical_json import payload_hash

OPERATIONS = {"REFUND", "CREDIT_GRANT", "CANCEL", "RESCHEDULE", "RESEND", "REMINDER", "IN_TRIP"}
MESSAGES = {"RESEND", "REMINDER", "IN_TRIP"}


def check(condition, message):
    if not condition:
        raise ValueError(message)


def money(value):
    check(type(value) is int and value >= 0, "無效金額")
    return value


def instant(value):
    result = datetime.fromisoformat(value)
    check(result.utcoffset() is not None, "缺少時區")
    return result


def evaluate(order, operation, source, now):
    """來源對應一個已驗證的選項。其他行程段只呈現影響，不自動連動。"""
    check(operation in OPERATIONS, "未知用途")
    for field in ("policy_version", "evidence", "item", "segment", "owner", "account"):
        required(source[field], field)
    check(source["order_revision"] == order["revision"] and source["quote_hash"] == order["quote_hash"]
          and source["order_id"] == order["order_id"] and source["tenant_id"] == order["tenant_id"]
          and source["operation"] == operation, "來源與原單不符")
    check(now < instant(source["expires_at"]), "來源過期")
    check(type(source["conflict"]) is bool and source["enabled"] is True, "能力或授權未啟用")
    check(source["segment"] in source["segments"] and
          set(source["impacts"]) == set(source["segments"]) - {source["segment"]}, "缺少銜接影響")
    for impact in source["impacts"].values():
        required(impact, "impact")
    amount = money(source["amount"])
    fee = money(source["fee"])
    delta = 0
    if operation not in {"REFUND", "CREDIT_GRANT"}:
        check(order["status"] == "CONFIRMED", "訂單已異動")
    if operation in {"CANCEL", "RESCHEDULE", "REFUND", "RESEND"}:
        ticket = source["ticket"]
        check(ticket["state"] in {"UNUSED", "PARTIAL", "USED", "NOT_TICKETED"}, "使用結果待查")
        required(ticket["issuer_evidence"], "issuer_evidence")
        check(operation in ticket["allowed"], "發行方未允許")
        if operation == "REFUND":
            check(amount <= money(ticket["refundable"]), "超出發行方可退餘額")
        if operation == "RESEND":
            check(source["content_ref"] == ticket["voucher_ref"], "僅可補送原憑證")
            check(ticket["state"] != "NOT_TICKETED" and ticket["issued"] is True, "尚未出票")
            required(ticket["voucher_ref"], "voucher_ref")
    if operation in MESSAGES:
        check(amount == fee == 0 and source["purpose"] == "SERVICE", "僅限服務通知")
        required(source["channel"], "channel")
        required(source["content_ref"], "content_ref")
        check(instant(source["due_at"]) <= now, "未到通知時間")
    if operation == "RESCHEDULE":
        if len(source["segments"]) == 1:
            check(money(source["original_price"]) == int(order["total"]), "原成交金額不符")
        check(source["available"] is True, "新日期不可售")
        required(source["new_slot"], "new_slot")
        delta = money(source["new_price"]) - money(source["original_price"]) + fee
        check(source["original_price"] <= int(order["total"]) and int(order["total"]) + delta >= 0,
              "原成交分項超出訂單總額")
        check(amount == abs(delta), "價差與費用不符")
    if operation == "REFUND":
        p = order["payment"]
        required(p["transaction"], "transaction")
        UUID(source["connector"])
        check(source["balance_reconciled"] is True and source["cap_enforced"] is True, "付款來源待核對")
        check(source["route"] == p and source["account"] == p["collector"], "原收款或餘額不符")
        check(0 < amount <= min(money(source["available_balance"]),
                                p["captured"] - p["refunded"] - p["reserved"]), "可退餘額不足")
    if operation == "CREDIT_GRANT":
        terms = source["credit"]
        for field in ("issuer", "terms_version", "payer", "account_id"):
            required(terms[field], field)
        check(amount > 0 and terms["beneficiary"] and terms["scope"]
              and instant(terms["valid_from"]) <= now < instant(terms["expires_at"]), "缺少有效抵用條款")
    plan = dict(order=order, operation=operation, source=source, difference=str(delta))
    return apply_policy(plan)


def apply_policy(plan, remaining=None):
    source, order = plan["source"], plan["order"]
    limit = money(source["limit"])
    amount = source["amount"]
    over_budget = remaining is not None and amount > remaining
    automatic = min(limit, remaining) if over_budget else limit
    decision = None
    if source["conflict"] or amount > automatic:
        decision = dict(reason="POLICY_CONFLICT" if source["conflict"] else ("OVER_BUDGET" if over_budget else "OVER_LIMIT"),
                        discretionary=str(amount if source["conflict"] else amount - automatic),
                        total=str(amount), currency=order["currency"], limit=str(limit),
                        options=["APPROVE_EXCEPTION", "KEEP_ORIGINAL"], evidence=source["evidence"],
                        policy=source["policy_version"], segment=source["segment"])
        if over_budget:
            decision.update(budget_remaining=str(remaining), budget_limit=str(source["budget_limit"]))
    return dict(plan, decision=decision)


def authorize(plan, consent, exception, now):
    digest = payload_hash(plan)
    for kind, needed, proof in (
        ("CUSTOMER", plan["operation"] not in MESSAGES, consent),
        ("MERCHANT", plan["decision"] is not None, exception),
    ):
        if needed:
            check(proof and proof["kind"] == kind and proof["hash"] == digest
                  and proof["accepted"] is True and proof["revoked"] is False
                  and instant(proof["issued_at"]) <= now < instant(proof["expires_at"]), "缺少有效同意或批准")
            required(proof["ref"], "ref")
    return digest


def observe(command, receipt):
    """無法對應原操作的回應不能當成功或釋放依據。"""
    if not isinstance(receipt, dict) or receipt.get("key") != command["key"] or (
        receipt.get("hash") != command["hash"] or not receipt.get("evidence")
    ):
        return "UNKNOWN"
    if command["operation"] == "REFUND":
        plan = command["plan"]
        order, source = plan["order"], plan["source"]
        if receipt.get("payment") != order["payment"] or receipt.get("connector") != source["connector"] or (
            receipt.get("amount") != str(source["amount"]) or receipt.get("currency") != order["currency"]
            or receipt.get("scale") != order["scale"]
        ):
            return "UNKNOWN"
    state = receipt.get("state")
    if state in ("ACCEPTED", "PENDING"):
        return "PENDING"
    if state == "FAILED" and receipt.get("no_effect") is True and receipt.get("verified") is True:
        return "FAILED"
    if state != "SUCCEEDED" or receipt.get("verified") is not True:
        return "UNKNOWN"
    if not all(isinstance(receipt.get(k), str) and receipt[k].strip()
               for k in ("provider_id", "revision", "occurred_at")):
        return "UNKNOWN"
    try:
        instant(receipt["occurred_at"])
    except ValueError:
        return "UNKNOWN"
    if command["operation"] in MESSAGES and receipt.get("delivered") is not True:
        return "PENDING"
    return "SUCCEEDED"
