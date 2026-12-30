"""以原 AUTHORITY_GRANT 決策及服務管理持續規則。不在應用層簽發或消耗執行授權。"""
import re
from collections import Counter

from connectors.idempotency import request_hash
from db.repository.approval_repository import lock_authority
from services.authorization import schema_validation
from services.authorization.canonical_json import payload_hash
from services.authorization.errors import AuthorizationError
from services.authorization.policy import validate_display
from services.authorization.repository import PostgresAuthorizationRepository
from services.authorization.service import (
    REQUIRED_CANONICAL_PAYLOAD_FIELDS, AuthorizationService, validate_canonical_payload,
)
from services.authorization.temporal import parse_timestamp
from services.onboarding.service import _extract_grant_vertical_binding
from services.workbench.errors import VersionConflictError
from .http import InvalidApplicationRequest, _HttpError, store_session_time


_RULE_FIELDS = set(REQUIRED_CANONICAL_PAYLOAD_FIELDS) | {
    "root_business_key", "approval_option_id", "max_uses", "principal_kind", "resource_scope",
    "work_revision", "owner_revision", "vertical", "vertical_version", "vertical_scope", "subject",
    "beneficiary_or_commodity", "cost_bearer", "asset_usage_and_rights_version",
}
_REVISIONS = {"work_revision": 1, "target_revision": 1, "owner_revision": 0, "max_uses": 1}
_STRUCTURED = {"work_id", "target_id", "manifest_items", "required_consent_refs", "subject", "vertical_scope"}


def _reviewable(d, tenant, rule, actor):
    """只呈現可完整核准的規則。不可刪去未知條件後仍讓人批准原始內容。"""
    schema_validation.validate("DecisionRequest", d)
    p = d["display_payload"]
    if (d["tenant_id"] != tenant or d["id"] != rule or d["decision_type"] != "AUTHORITY_GRANT"
            or any(r["tenant_id"] != tenant for r in d.get("context_refs", ()))
            or not isinstance(p, dict) or not p.keys() <= _RULE_FIELDS):
        return False
    validate_canonical_payload(p)
    if (any(not isinstance(p[k], str) or not p[k].strip() for k in p.keys() - _STRUCTURED - _REVISIONS.keys())
            or any(type(p[k]) is not int or p[k] < minimum for k, minimum in _REVISIONS.items() if k in p)
            or p["required_consent_refs"] != [] or not isinstance(p["manifest_items"], list)
            or len(p["manifest_items"]) != 1 or not isinstance(p["target_id"], dict)
            or p["target_id"].keys() != {"tenant_id", "id"} or not isinstance(p["target_id"]["id"], str)
            or not p["target_id"]["id"]):
        return False
    item, = p["manifest_items"]
    schema_validation.validate("ManifestItem", item)
    validate_display(dict(d, expires_at=p["expires_at"]))
    if (not item.get("account") or not item.get("channel") or p["approval_option_id"] == "withdraw"
            or len({o["option_id"] for o in d["options"]}) != len(d["options"])
            or _extract_grant_vertical_binding(p, [item])[0] == "INVALID"
            or any(re.search(r"(?:^|_)(tenant_id|secret|token|nonce|password|credentials?|api_key)(?:_|$)", k, re.IGNORECASE)
                   for k in p.get("vertical_scope", {}))):
        return False
    for ref_data in [actor, p.get("subject")]:
        if ref_data is not None and (not isinstance(ref_data, dict)
                or not ref_data.keys() <= {"actor_kind", "actor_id", "on_behalf_of_case_owner_revision"}
                or not all(isinstance(ref_data.get(k), str) and ref_data[k] for k in ("actor_kind", "actor_id"))
                or type(ref_data.get("on_behalf_of_case_owner_revision", 0)) is not int):
            return False
    return True


def _overlapping_segment(proj):
    status = proj["status"]
    remaining = proj["remaining_uses"]
    if proj["effective"]:
        status = "ACTIVE" if remaining else "EXHAUSTED"
    elif status == "ACTIVE":
        status = "UNVERIFIED"
    entry = {
        "rule": proj["decision_id"],
        "revision": proj["reviewed_revision"],
        "policy_version": proj["policy_version"],
        "status": status,
        "effective": proj["effective"],
        "operation": proj["operation"],
        "purpose": proj["purpose"],
        "channel": proj["channel"],
        "account": proj["account"],
        "resource_scope": proj["resource_scope"],
        "remaining": remaining,
        "effective_expires_at": proj["expires_at"],
        "referenced_cases": [
            {key: row[key] for key in ("case_id", "work_id", "issued_at", "dispatched")}
            for row in proj["referenced_cases"]
        ],
    }
    scheduled = proj.get("scheduled_revocation")
    if scheduled is not None:
        entry["scheduled_revocation_at"] = scheduled["effective_at"]
    return entry


class Rules:
    def __init__(self, ctx, context, authority):
        ctx.require("MANAGER")
        if not callable(getattr(authority, "permits", None)):
            raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "尚未設定持續規則權限來源")
        self.ctx, self.context, self.authority = ctx, context, authority
        self.tenant = ctx.tenant
        self.repo = PostgresAuthorizationRepository(ctx.conn, tenant_id=ctx.tenant, authority=authority)
        self.service = AuthorizationService(self.repo)
        self.verified = "session:" + context.session_id

    def _permits(self, d, approval, action):
        if "workbench:write" not in self.context.capabilities:
            return False
        if action in ("preview", "save"):
            if self.authority.permits(self.tenant, self.context.actor, "preview_standing_rule_impact",
                                      self.verified, None) is not True:
                return False
            method, resource, proof = "approve_decision", d["id"], self.verified
        elif action in ("pause", "resume"):
            method, resource, proof = f"{action}_standing_rule", approval, self.verified
        elif approval:
            method, resource, proof = "revoke_approval", approval, None
        else:
            method, resource, proof = "reject_decision", d["id"], None
        return self.authority.permits(self.tenant, self.context.actor, method, proof, resource) is True

    def _load(self, *, lock=False):
        if lock:
            # 與批准、暫停及恢復共用同一租戶交易鎖，等鎖後再重讀次數與序號。
            lock_authority(self.ctx.conn, self.tenant)
        now = store_session_time(self.ctx.conn, self.context)
        rows = self.ctx.conn.execute("""
            SELECT d.id::text,a.id::text,a.approved_by,a.approved_at,a.expires_at,r.reason,
                   w.revision,c.owner_revision,s.id::text,c.status,w.status,
                   d.display_payload->>'target_type'<>'ORDER'
                     OR o.revision::text=d.display_payload->>'target_revision'
            FROM decision_request d JOIN work w ON (w.tenant_id,w.id)=(d.tenant_id,d.work_id)
            JOIN case_record c ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
            LEFT JOIN source_account s ON s.tenant_id=d.tenant_id
              AND s.id::text=d.display_payload#>>'{manifest_items,0,account}'
              AND s.channel=d.display_payload#>>'{manifest_items,0,channel}'
            LEFT JOIN order_record o ON (o.tenant_id,o.case_id)=(w.tenant_id,w.case_id)
              AND o.id::text=d.display_payload#>>'{target_id,id}'
            LEFT JOIN approval_record a
              ON (a.tenant_id,a.decision_id,a.reviewed_revision)=(d.tenant_id,d.id,d.revision)
            LEFT JOIN LATERAL (SELECT reason FROM approval_revocation
              WHERE tenant_id=a.tenant_id AND approval_id=a.id AND effective_at<=%s
              ORDER BY effective_at DESC LIMIT 1) r ON true
            WHERE d.tenant_id=%s AND d.decision_type='AUTHORITY_GRANT'
              AND NOT EXISTS (SELECT FROM decision_request n WHERE n.tenant_id=d.tenant_id AND n.id=d.id
                              AND n.revision>d.revision)
            ORDER BY d.created_at DESC,d.id""" + (" FOR SHARE OF w,c" if lock else ""), (now, self.tenant))
        records, active = {}, Counter()
        unresolved = False
        for rule, aid, actor, approved, expires, revoked, work_revision, owner, account, case, work, target_ok in rows:
            d = self.repo.get_decision_latest(self.tenant, rule)
            try:
                if (aid and not actor) or not _reviewable(d, self.tenant, rule, actor):
                    raise ValueError("無法核實完整規則")
                p = d["display_payload"]
                end = parse_timestamp(p["expires_at"])
                if end != parse_timestamp(d["expires_at"]) or payload_hash(p) != d["payload_hash"]:
                    raise ValueError("規則條件不符")
            except (AuthorizationError, KeyError, TypeError, ValueError):
                if aid and not revoked and (not expires or parse_timestamp(str(expires)) > now):
                    unresolved = True
                continue
            scope = p["operation"], p["service_or_policy_version"]
            fresh = (account and target_ok and work_revision == p.get("work_revision") and owner == p.get("owner_revision")
                     and case == "OPEN" and work not in ("COMPLETED", "FAILED", "CANCELLED"))
            remaining, sequence = None, 0
            cases = []
            retained = False
            scheduled_at = None
            if aid:
                try:
                    current = self.service.get_standing_rule(tenant_id=self.tenant, actor=self.context.actor,
                        approval_id=aid, verified_actor_ref=self.verified)
                except AuthorizationError:
                    # 缺少讀權或原批准無法核實，不能用缺漏的清單排除衝突。
                    if not revoked and (not expires or parse_timestamp(str(expires)) > now):
                        unresolved = True
                    continue
                if (current["decision_id"], current["reviewed_revision"], current["payload_hash"]) != (
                        rule, d["revision"], d["payload_hash"]):
                    unresolved = True
                    continue
                remaining, sequence = current["remaining_uses"], current["control_sequence"]
                # 派送前後的影響不同。引用案件納入版本判定，不回傳內部業務鍵及執行授權識別。
                cases = [{key: row[key] for key in ("case_id", "work_id", "issued_at", "dispatched")}
                         for row in current["referenced_cases"]]
                retained = current["approver_authority_valid"]
                if current["scheduled_revocation"] is not None:
                    scheduled_at = current["scheduled_revocation"]["effective_at"]
                status = current["status"]
                if current["effective"]:
                    active[scope] += 1
                    status = "ACTIVE" if remaining else "EXHAUSTED"
                elif status == "REVOKED":
                    status = "WITHDRAWN"
                elif status == "ACTIVE":
                    status = "UNVERIFIED"
            elif d["status"] == "REJECTED":
                status = "WITHDRAWN"
            elif end <= now or d["status"] == "EXPIRED":
                status = "EXPIRED"
            elif d["status"] == "PENDING":
                status = "PENDING" if fresh else "CHANGED"
            else:
                status = "UNVERIFIED"
            # 對外只顯示業務條件，核准與版本比對仍使用含原業務鍵的完整決策。
            conditions = {k: v for k, v in p.items() if k != "root_business_key"}
            item = dict(rule=rule, revision=d["revision"], payload_hash=d["payload_hash"], status=status,
                        conditions=conditions, approval_id=aid, approved_by=actor, approved_at=approved,
                        remaining=remaining, control_sequence=sequence, referenced_cases=cases, actions=[])
            if aid:
                item["effective_expires_at"] = current["expires_at"]
            if scheduled_at is not None:
                item["scheduled_revocation_at"] = scheduled_at
            records[rule] = item, d, scope, fresh, expires, retained
        for item, d, scope, fresh, expires, retained in records.values():
            aid = item["approval_id"]
            actions = item["actions"]
            # 與 find_covering_grant 相同，兩個同操作同版批准即有歧義。
            if item["status"] == "PENDING":
                if unresolved or active[scope]:
                    item["status"] = "CONFLICT"
                elif self._permits(d, aid, "preview"):
                    actions.append("preview")
                if (any(o["option_id"] == "withdraw" for o in d["options"])
                        and self._permits(d, aid, "withdraw")):
                    actions.append("withdraw")
            elif item["status"] in ("ACTIVE", "EXHAUSTED", "PAUSED"):
                paused = item["status"] == "PAUSED"
                if not paused and active[scope] > 1:
                    item["status"] = "CONFLICT"
                control = "resume" if paused else "pause"
                if (item["remaining"] > 0 and fresh and expires
                        and parse_timestamp(str(expires)) <= parse_timestamp(d["expires_at"])
                        and (not paused or (retained and not unresolved and not active[scope]))
                        and self._permits(d, aid, control)):
                    actions.append(control)
                if "scheduled_revocation_at" not in item and self._permits(d, aid, "withdraw"):
                    actions.append("withdraw")
            item["version"] = request_hash(dict(tenant=self.tenant, actor=self.ctx.actor,
                                                session=self.context.view_session, item=item))
        return records

    def view(self):
        records = self._load()
        store_session_time(self.ctx.conn, self.context)
        return {"rules": [item for item, *_ in records.values()]}

    def command(self, action, payload, key, nonce, prior):
        fields = {"rule", "expected_version"}
        if action == "save":
            fields.update(("revision", "payload_hash"))
            if not nonce or type(payload.get("revision")) is not int:
                raise InvalidApplicationRequest("缺少規則版本或核准識別")
        if action not in ("preview", "save", "pause", "resume", "withdraw") or payload.keys() != fields or not isinstance(payload["rule"], str):
            raise InvalidApplicationRequest("請指定規則及其版本")
        record = self._load(lock=True).get(payload["rule"])
        if record is None:
            raise PermissionError
        item, d, *_ = record
        rule, aid = item["rule"], item["approval_id"]
        if not self._permits(d, aid, action):
            raise PermissionError
        if prior is not None and action != "preview":
            store_session_time(self.ctx.conn, self.context)
            return prior
        if (item["version"] != payload["expected_version"]
                or ("preview" if action == "save" else action) not in item["actions"]):
            raise VersionConflictError("規則範圍、授權或有效期限已變更")
        tenant, actor = self.tenant, self.context.actor
        p = d["display_payload"]
        revision, digest = d["revision"], d["payload_hash"]
        if action in ("preview", "save"):
            impact = self.service.preview_standing_rule_impact(tenant_id=tenant, actor=actor, action="CREATE",
                candidate_payload=p, verified_actor_ref=self.verified)
            # 僅回傳本規則覆蓋結果及跨版本仍有效的重疊段，不含內部業務鍵、理由或授權識別。
            coverage = impact["auto_coverage"]
            if not impact["can_apply"] or not coverage["candidate_becomes_effective"]:
                raise VersionConflictError("持續規則已失效或與現有批准衝突")
            overlapping = sorted(
                (_overlapping_segment(proj) for proj in impact["overlapping_rules"]),
                key=lambda row: (row["rule"], row["revision"], row["policy_version"]),
            )
            impact_hash = request_hash({
                "coverage": coverage["after_status"],
                "overlapping_rules": overlapping,
                "overlapping_state": sorted(
                    (
                        proj["decision_id"],
                        proj["reviewed_revision"],
                        proj["control_sequence"],
                        proj["expires_at"],
                        proj["approver_authority_valid"],
                        proj["scheduled_revocation"]["effective_at"] if proj.get("scheduled_revocation") else None,
                    )
                    for proj in impact["overlapping_rules"]
                ),
            })
        # 清單以 LEFT JOIN 讀取訂單，鎖住的工作和案件無法阻止改期更新訂單版本。
        if action in ("preview", "save", "resume") and p["target_type"] == "ORDER":
            order = self.ctx.conn.execute("""
                SELECT 1 FROM order_record o JOIN work w ON (w.tenant_id,w.case_id)=(o.tenant_id,o.case_id)
                WHERE w.tenant_id=%s AND w.id=%s AND o.id=%s AND o.revision=%s FOR SHARE OF o""",
                (tenant, p["work_id"]["id"], p["target_id"]["id"], p["target_revision"])).fetchone()
            if not order:
                raise VersionConflictError("原訂單已變更，請重新核對規則")
        checked_at = store_session_time(self.ctx.conn, self.context)
        if (parse_timestamp(item.get("effective_expires_at", p["expires_at"])) <= checked_at
                or ("scheduled_revocation_at" in item and parse_timestamp(item["scheduled_revocation_at"]) <= checked_at)):
            raise VersionConflictError("規則已到期或撤回")
        if action == "preview":
            token = self.repo.issue_nonce(tenant, rule, revision, digest)
            self.repo.put_idempotency(tenant, self.ctx.actor, "rule-preview", payload_hash(token),
                                      item["version"], {"rule": rule, "impact_hash": impact_hash})
            return dict(item, nonce=token, coverage=coverage["after_status"], overlapping_rules=overlapping)
        now = checked_at.isoformat()
        if action == "save":
            if (payload["revision"], payload["payload_hash"]) != (revision, digest):
                raise VersionConflictError("核准內容與預覽不符")
            preview = self.repo.get_idempotency(tenant, self.ctx.actor, "rule-preview", payload_hash(nonce))
            if not preview or preview["request_hash"] != item["version"] or preview["result_ref"]["rule"] != rule:
                raise PermissionError
            if preview["result_ref"].get("impact_hash") != impact_hash:
                raise VersionConflictError("重疊規則狀態已變更，請重新預覽")
            approval = self.service.approve_decision(
                tenant_id=tenant, decision_id=rule, expected_revision=revision, nonce_id=nonce,
                selected_option_id=p["approval_option_id"], approved_by=actor, verified_actor_ref=self.verified,
                scope_manifest=p["manifest_items"], approved_at=now, idempotency_key="rules:" + key)
            return dict(status="APPROVED", rule=rule, approval_id=approval["id"], revision=revision)
        if not aid:
            self.service.reject_decision(tenant_id=tenant, decision_id=rule, expected_revision=revision,
                selected_option_id="withdraw", rejected_by=actor, reason="MERCHANT_WITHDRAWN", idempotency_key="rules:" + key)
            return dict(status="WITHDRAWN", rule=rule)
        if action in ("pause", "resume"):
            control = dict(tenant_id=tenant, approval_id=aid, idempotency_key=key,
                           expected_sequence=item["control_sequence"], verified_actor_ref=self.verified)
            if action == "pause":
                result = self.service.pause_standing_rule(**control, paused_by=actor, reason="MERCHANT_PAUSED")
            else:
                result = self.service.resume_standing_rule(**control, resumed_by=actor, reason="MERCHANT_RESUMED",
                                                           expected_policy_version=p["service_or_policy_version"])
            return dict(rule=rule, approval_id=aid, status=result["status"],
                        control_sequence=result["control"]["sequence"], affected=result.get("affected_authorizations", []))
        revoked = self.service.revoke_approval(tenant_id=tenant, approval_id=aid, revoked_by=actor,
            reason="MERCHANT_WITHDRAWN", effective_at=now, created_at=now)
        if revoked["resent"]:
            raise VersionConflictError("此規則已有撤回安排")
        return dict(status="WITHDRAWN", rule=rule, affected=revoked["affected_authorizations"])
