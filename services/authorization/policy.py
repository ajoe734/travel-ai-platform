"""商家決策、政策上限與旅客接受的獨立判定。"""
from typing import Protocol

from .canonical_json import payload_hash
from .errors import (authorization_scope_mismatch, authorization_stale,
                     unverified_approval_rejected)
from .temporal import is_at_or_before, parse_timestamp


class Authority(Protocol):
    """由受信任的身分、資源與確認服務提供。不可從模型參數建立。"""

    # 僅供查回報價或確認的實作繼承此契約，只能提供其明確覆寫的權限。
    def permits(self, tenant, actor, action, verified_ref, resource_id) -> bool:
        return False

    def current(self, tenant, work_id, root_business_key) -> dict | None:
        return None

    def confirmation(self, tenant, evidence_ref) -> dict | None:
        return None


def require(condition):
    if not condition:
        raise authorization_scope_mismatch("執行內容超出已驗證範圍")


def validate_display(d):
    p = d["display_payload"]
    tenant = d["tenant_id"]
    items = p.get("manifest_items")
    require(p.get("work_id") == d["work_id"] and p.get("tenant_id") == tenant
            and p.get("target_revision") == d["target_revision"]
            and p.get("expires_at") == d["expires_at"]
            and isinstance(p.get("root_business_key"), str) and bool(p["root_business_key"].strip())
            and isinstance(p.get("target_id"), dict) and p["target_id"].get("tenant_id") == tenant
            and d["requested_role"] == "EMPLOYEE"
            and p.get("approval_option_id") in {o["option_id"] for o in d["options"]}
            and isinstance(p.get("required_consent_refs"), list)
            and all(isinstance(r, dict) and r.get("tenant_id") == tenant for r in p["required_consent_refs"]))
    require(isinstance(items, list) and items and all(isinstance(i, dict) for i in items))
    require(all(isinstance(i.get("item_id"), str) and bool(i["item_id"]) for i in items))
    require([i["item_id"] for i in items] == sorted({i["item_id"] for i in items}))
    for item in items:
        require(isinstance(item.get("resource_ref"), dict)
                and item["resource_ref"].get("tenant_id") == tenant
                and type(item.get("resource_revision")) is int and item["resource_revision"] >= 1
                and item.get("operation") == p["operation"]
                and item.get("purpose") == p["purpose"]
                and item.get("expires_at") == p["expires_at"])
    if d["decision_type"] == "AUTHORITY_GRANT":
        require(len(items) == 1 and not p["required_consent_refs"]
                and type(p.get("max_uses")) is int and p["max_uses"] > 0
                and p.get("principal_kind") and p.get("target_type"))


def target_hash(payload):
    # 確認當時尚無 consent ID。其他所有交易欄位均納入證據。
    return payload_hash({k: v for k, v in payload.items() if k != "required_consent_refs"})


def validate_evidence(evidence, consent, now):
    if not evidence or not (
        evidence.get("method") in ("TEXT_CONFIRMATION", "VOICE_CONFIRMATION")
        and evidence.get("response") == "EXPLICIT_ACCEPT"
        and evidence.get("subject", {}).get("actor_kind") == "CUSTOMER"
        and all(evidence.get(k) == consent[k] for k in (
            "tenant_id", "case_id", "subject", "target_type", "target_id", "target_revision",
            "target_hash", "purpose", "confirmation_nonce_id"))
        and all(evidence.get(k) and parse_timestamp(evidence[k]) == parse_timestamp(consent[k])
                for k in ("issued_at", "expires_at"))
        and evidence.get("confirmation_nonce_id") and evidence.get("evidence_ref") == consent["evidence_ref"]
        and (evidence["method"] != "VOICE_CONFIRMATION" or (
            evidence.get("readback_hash") == consent["target_hash"] and evidence.get("utterance_ref")))
    ):
        raise unverified_approval_rejected("缺少對應文字確認或語音覆誦後明確接受的證據")
    if not is_at_or_before(consent["issued_at"], now) or is_at_or_before(consent["expires_at"], now):
        raise authorization_stale("旅客同意不在有效期間")


def covers(policy, payload, principal):
    """每次核對政策版本、執行主體、用途、原路帳號及整筆金額上限。"""
    if (policy["principal_kind"] != principal["actor_kind"]
            or any(policy[k] != payload[k] for k in (
                "operation", "purpose", "data_purpose", "target_type", "service_or_policy_version"))):
        return False
    limit = policy["manifest_items"][0]
    total = 0
    for item in payload["manifest_items"]:
        if any(item.get(k) != limit.get(k) for k in ("operation", "purpose", "channel", "account")):
            return False
        if policy.get("resource_scope") != "TENANT_TARGET_TYPE" and any(
                item.get(k) != limit.get(k) for k in ("resource_ref", "resource_revision")):
            return False
        if ("amount" in item) != ("amount" in limit):
            return False
        if "amount" in item:
            amount = item["amount"]
            if any(amount[k] != limit["amount"][k] for k in ("currency", "currency_scale_ref")):
                return False
            total += int(amount["amount_minor_units"])
    return total <= int(limit["amount"]["amount_minor_units"]) if "amount" in limit else True


STANDING_RULE_STATUSES = ("ACTIVE", "PAUSED", "REVOKED", "EXPIRED")


def standing_rule_effective_expiry(approval: dict, payload: dict) -> str | None:
    """回傳批准紀錄與展示內容之間較早的有效期限。"""
    candidates = [v for v in (approval.get("expires_at"), payload.get("expires_at")) if v is not None]
    if not candidates:
        return None
    return min(candidates, key=parse_timestamp)


def standing_rule_status(
    *,
    expires_at: str | None,
    revoked: bool,
    control_history: list[dict],
    now: str,
) -> str:
    """依不可逆優先序判定持續規則狀態：REVOKED > EXPIRED > PAUSED > ACTIVE。"""
    if revoked:
        return "REVOKED"
    if expires_at is not None and is_at_or_before(expires_at, now):
        return "EXPIRED"
    effective_controls = [
        rec for rec in control_history if is_at_or_before(rec["effective_at"], now)
    ]
    effective_controls.sort(key=lambda rec: rec["sequence"])
    if effective_controls and effective_controls[-1]["action"] == "PAUSE":
        return "PAUSED"
    return "ACTIVE"


def evaluate_standing_rule_effective(
    status: str,
    *,
    approver_permitted: bool = True,
    approved_at: str | None = None,
    now: str | None = None,
) -> tuple[bool, str | None]:
    """回傳 ``(effective, reason)`` 供查詢、簽發、消耗與派送共用。"""
    if status == "REVOKED":
        return False, "REVOKED"
    if status == "EXPIRED":
        return False, "EXPIRED"
    if status == "PAUSED":
        return False, "PAUSED"
    if approved_at is not None and now is not None and not is_at_or_before(approved_at, now):
        return False, "NOT_YET_EFFECTIVE"
    if not approver_permitted:
        return False, "APPROVER_AUTHORITY_REVOKED"
    return True, None


def standing_rules_overlap(payload_a: dict, payload_b: dict) -> bool:
    """兩條規則的操作、用途、目標類型、主體種類、渠道帳號與資源範圍是否重疊。"""
    if any(
        payload_a.get(k) != payload_b.get(k)
        for k in ("operation", "purpose", "target_type", "principal_kind")
    ):
        return False
    items_a = payload_a.get("manifest_items") or []
    items_b = payload_b.get("manifest_items") or []
    if len(items_a) != 1 or len(items_b) != 1:
        return False
    item_a, item_b = items_a[0], items_b[0]
    if any(item_a.get(k) != item_b.get(k) for k in ("channel", "account")):
        return False
    if (
        payload_a.get("resource_scope") == "TENANT_TARGET_TYPE"
        or payload_b.get("resource_scope") == "TENANT_TARGET_TYPE"
    ):
        return True
    return (
        item_a.get("resource_ref") == item_b.get("resource_ref")
        and item_a.get("resource_revision") == item_b.get("resource_revision")
    )


def standing_rules_conflict(payload_a: dict, payload_b: dict) -> bool:
    """與 find_covering_grant 的歧義鍵一致：同 operation 與同 service_or_policy_version。"""
    return (
        payload_a.get("operation") == payload_b.get("operation")
        and payload_a.get("service_or_policy_version") == payload_b.get("service_or_policy_version")
    )
