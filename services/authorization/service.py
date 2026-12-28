"""ENG-03 共用決策、批准、持續政策、旅客接受與執行前判定。

公開契約見 specs/authorization/api-contract.md。FV1 的可信來源與 PostgreSQL
交易介面見 specs/full_v1/authorization/README.md。
"""
from __future__ import annotations

import uuid
from functools import wraps
from typing import Any, Callable

from . import canonical_json, schema_validation
from .errors import (
    AuthorizationError,
    actor_role_mismatch,
    authorization_revoked,
    authorization_scope_mismatch,
    authorization_stale,
    authorization_use_already_bound,
    cross_tenant_rejected,
    idempotency_conflict,
    policy_approval_required,
    revocation_not_permitted,
    unverified_approval_rejected,
    version_conflict,
)
from .policy import (
    STANDING_RULE_STATUSES,
    evaluate_standing_rule_effective,
    standing_rule_effective_expiry,
    standing_rule_status,
    standing_rules_conflict,
    standing_rules_overlap,
    validate_display,
)
from .repository import PostgresAuthorizationRepository
from .temporal import is_at_or_before

REQUIRED_CANONICAL_PAYLOAD_FIELDS = (
    # SD §3.1 "批准 payload 至少包含" checklist, operationalized as field names.
    # amount/currency, beneficiary_or_commodity, cost_bearer and
    # asset_usage_and_rights_version are conditional ("適用時") and not
    # required here; everything else in the prose list is mandatory.
    "schema_version",
    "canonicalization_version",
    "tenant_id",
    "purpose",
    "target_type",
    "target_id",
    "target_revision",
    "work_id",
    "operation",
    "service_or_policy_version",
    "expires_at",
    "data_purpose",
    "manifest_items",
    "customer_impact",
    "required_consent_refs",
)


def _default_id_factory() -> str:
    return str(uuid.uuid4())


def validate_canonical_payload(payload: dict[str, Any]) -> None:
    """Raise ValueError listing any SD §3.1 mandatory field missing from ``payload``.

    This is a service-level business rule on top of (not a replacement for)
    decision-request.schema.json's generic ``display_payload`` shape, which
    deliberately leaves the payload's internal fields open so each
    decision_type can carry its own content.
    """
    missing = [f for f in REQUIRED_CANONICAL_PAYLOAD_FIELDS if f not in payload]
    if missing:
        raise ValueError(f"display_payload is missing required SD §3.1 fields: {missing}")
    if payload["canonicalization_version"] != canonical_json.CANONICALIZATION_VERSION:
        raise ValueError(
            f"display_payload.canonicalization_version must be {canonical_json.CANONICALIZATION_VERSION!r}"
        )


def _require_same_tenant(tenant_id: str, ref: dict[str, Any] | None, what: str) -> None:
    """SA 08.3: every TenantScopedRef a caller supplies must belong to the requesting tenant."""
    if ref is not None and ref.get("tenant_id") != tenant_id:
        raise cross_tenant_rejected(f"{what} belongs to a different tenant")


def _require_same_tenant_refs(tenant_id: str, refs: list[dict[str, Any]] | None, what: str) -> None:
    for ref in refs or []:
        _require_same_tenant(tenant_id, ref, what)


def _validate_scope_manifest_matches_payload(scope_manifest: list[dict[str, Any]], display_payload: dict[str, Any]) -> None:
    """SD §5/SD-A-05: the manifest a human approves must be the one the decision displayed,
    not whatever the caller happens to pass to approve_decision."""
    displayed = display_payload["manifest_items"]
    if displayed and isinstance(displayed[0], dict):
        ids = [item["item_id"] for item in displayed]
        if (ids != sorted(set(ids)) or
                canonical_json.payload_hash(displayed) != canonical_json.payload_hash(scope_manifest)):
            raise authorization_scope_mismatch("完整 manifest 與展示內容不同")
        return
    # ENG-03 舊測試向量只列 item_id。正式簽發另要求完整物件。
    allowed_items = set(display_payload.get("manifest_items", []))
    operation = display_payload.get("operation")
    seen_item_ids: set[str] = set()
    for item in scope_manifest:
        if item["item_id"] in seen_item_ids:
            # A duplicate item_id would let a second, differently-scoped entry for the same
            # manifest item silently win the item_id -> scope_item lookup at execution time.
            raise authorization_scope_mismatch(
                f"scope_manifest item_id {item['item_id']!r} is listed more than once"
            )
        seen_item_ids.add(item["item_id"])
        if item["item_id"] not in allowed_items:
            raise authorization_scope_mismatch(
                f"scope_manifest item {item['item_id']!r} is not one of the approved "
                f"display_payload.manifest_items {sorted(allowed_items)}"
            )
        if item["operation"] != operation:
            raise authorization_scope_mismatch(
                f"scope_manifest item {item['item_id']!r} operation {item['operation']!r} does not match "
                f"the approved display_payload.operation {operation!r}"
            )


def _manifest_item_within_scope(item: dict[str, Any], scope_item: dict[str, Any], now: str) -> bool:
    return (canonical_json.payload_hash(item) == canonical_json.payload_hash(scope_item)
            and ("expires_at" not in item or not is_at_or_before(item["expires_at"], now)))


def _command(method):
    @wraps(method)
    def run(self, **kwargs):
        with self.repository.command(method.__name__, kwargs):
            return method(self, **kwargs)
    return run


class AuthorizationService:
    def __init__(
        self,
        repository: PostgresAuthorizationRepository,
        id_factory: Callable[[], str] = _default_id_factory,
    ) -> None:
        self.repository = repository
        self._new_id = id_factory

    @_command
    def record_customer_consent(self, *, tenant_id: str, evidence_ref: str, now: str = "") -> dict:
        return self.repository.record_consent(evidence_ref, now)

    # -- DecisionRequest lifecycle (SD §4) --------------------------------------

    @_command
    def create_decision(
        self,
        *,
        tenant_id: str,
        work_id: dict[str, Any],
        decision_type: str,
        options: list[dict[str, Any]],
        display_payload: dict[str, Any],
        target_revision: int,
        expires_at: str,
        requested_role: str,
        created_at: str,
        context_refs: list[dict[str, Any]] | None = None,
        id: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        _require_same_tenant(tenant_id, work_id, "work_id")
        _require_same_tenant_refs(tenant_id, context_refs, "context_refs")
        if display_payload.get("tenant_id") != tenant_id:
            raise cross_tenant_rejected("display_payload.tenant_id does not match the requesting tenant")
        validate_canonical_payload(display_payload)
        decision: dict[str, Any] = {
            "tenant_id": tenant_id,
            "id": id or self._new_id(),
            "work_id": work_id,
            "decision_type": decision_type,
            "revision": 1,
            "status": "PENDING",
            "options": options,
            "payload_hash": canonical_json.payload_hash(display_payload),
            "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
            "display_payload": display_payload,
            "target_revision": target_revision,
            "expires_at": expires_at,
            "requested_role": requested_role,
            "created_at": created_at,
        }
        if context_refs:
            decision["context_refs"] = context_refs
        schema_validation.validate("DecisionRequest", decision)
        self.repository.put_decision(decision)
        nonce_id = self.repository.issue_nonce(tenant_id, decision["id"], 1, decision["payload_hash"])
        return decision, nonce_id

    @_command
    def propose_revision(
        self,
        *,
        tenant_id: str,
        decision_id: str,
        expected_revision: int,
        decision_type: str,
        options: list[dict[str, Any]],
        display_payload: dict[str, Any],
        target_revision: int,
        expires_at: str,
        requested_role: str,
        created_at: str,
        context_refs: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], str]:
        current = self.repository.get_decision_latest(tenant_id, decision_id)
        if current is None:
            raise cross_tenant_rejected("decision not found in this tenant")
        if current["revision"] != expected_revision or current["status"] != "PENDING":
            raise version_conflict(
                f"decision {decision_id} is at revision {current['revision']} ({current['status']}), "
                f"not the expected PENDING revision {expected_revision}"
            )
        _require_same_tenant_refs(tenant_id, context_refs, "context_refs")
        if display_payload.get("tenant_id") != tenant_id:
            raise cross_tenant_rejected("display_payload.tenant_id does not match the requesting tenant")
        validate_canonical_payload(display_payload)
        self.repository.update_decision_status(tenant_id, decision_id, expected_revision, "SUPERSEDED")
        new_revision = expected_revision + 1
        decision: dict[str, Any] = {
            "tenant_id": tenant_id,
            "id": decision_id,
            "work_id": current["work_id"],
            "decision_type": decision_type,
            "revision": new_revision,
            "status": "PENDING",
            "options": options,
            "payload_hash": canonical_json.payload_hash(display_payload),
            "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
            "display_payload": display_payload,
            "target_revision": target_revision,
            "expires_at": expires_at,
            "requested_role": requested_role,
            "created_at": created_at,
        }
        if context_refs:
            decision["context_refs"] = context_refs
        schema_validation.validate("DecisionRequest", decision)
        self.repository.put_decision(decision)
        nonce_id = self.repository.issue_nonce(tenant_id, decision_id, new_revision, decision["payload_hash"])
        return decision, nonce_id

    @_command
    def approve_decision(
        self,
        *,
        tenant_id: str,
        decision_id: str,
        expected_revision: int,
        selected_option_id: str,
        nonce_id: str,
        approved_by: dict[str, Any],
        verified_actor_ref: str,
        scope_manifest: list[dict[str, Any]],
        approved_at: str,
        idempotency_key: str,
        if_match_revision: int | None = None,
        policy_version: str | None = None,
        expires_at: str | None = None,
        confirmation_evidence: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        if if_match_revision is not None and if_match_revision != expected_revision:
            raise version_conflict("expected_revision and If-Match ETag disagree; refusing to guess which applies")

        request_hash = canonical_json.payload_hash(
            {
                "decision_id": decision_id,
                "reviewed_revision": expected_revision,
                "selected_option_id": selected_option_id,
                "policy_version": policy_version,
                "expires_at": expires_at,
                "verified_actor_ref": verified_actor_ref,
                "confirmation_evidence": confirmation_evidence,
                "scope_manifest": sorted(scope_manifest, key=lambda item: item["item_id"]),
            }
        )
        idem = self.repository.get_idempotency(tenant_id, approved_by["actor_id"], "approve_decision", idempotency_key)
        if idem is not None:
            if idem["request_hash"] != request_hash:
                raise idempotency_conflict(
                    "Idempotency-Key reused with different amount/content/tenant for approve_decision"
                )
            return self.repository.get_approval(tenant_id, idem["result_ref"]["id"])  # SD-A-03 replay

        decision = self.repository.get_decision_latest(tenant_id, decision_id)
        if decision is None:
            raise cross_tenant_rejected("decision not found in this tenant")
        if decision["revision"] != expected_revision:
            raise authorization_stale(
                f"decision {decision_id} is now at revision {decision['revision']}, not {expected_revision}"
            )
        if decision["status"] != "PENDING":
            raise version_conflict(f"decision {decision_id} revision {expected_revision} is already {decision['status']}")
        if is_at_or_before(decision["expires_at"], approved_at):
            raise authorization_stale(
                f"decision {decision_id} revision {expected_revision} expired at {decision['expires_at']}, "
                f"cannot approve at {approved_at}"
            )

        for item in scope_manifest:
            _require_same_tenant(tenant_id, item.get("resource_ref"), "scope_manifest resource_ref")
        _validate_scope_manifest_matches_payload(scope_manifest, decision["display_payload"])

        # Validate the nonce (SD §1/SD-A-01) without destroying it until every other check has
        # passed (finding F5): a cross-tenant/wrong-role/stale call must not burn a legitimate
        # decision's nonce just because it happened to try consuming it first.
        nonce = self.repository.peek_nonce(nonce_id)
        if nonce is None or nonce["consumed"]:
            raise unverified_approval_rejected(
                "approve_decision requires a confirmation nonce issued by create_decision/propose_revision "
                "through a trusted UI or voice confirmation flow; no model text or client flag substitutes for it"
            )
        if nonce["tenant_id"] != tenant_id or nonce["decision_id"] != decision_id:
            raise unverified_approval_rejected("confirmation nonce was not issued for this tenant/decision")
        if nonce["revision"] != expected_revision or nonce["payload_hash"] != decision["payload_hash"]:
            raise authorization_stale("confirmation nonce is bound to a superseded display content")

        if approved_by["actor_kind"] != decision["requested_role"]:
            raise actor_role_mismatch(
                f"decision requires requested_role={decision['requested_role']!r}, "
                f"approved_by.actor_kind={approved_by['actor_kind']!r}"
            )
        option_ids = {o["option_id"] for o in decision["options"]}
        if selected_option_id not in option_ids:
            raise ValueError(f"selected_option_id {selected_option_id!r} is not one of {sorted(option_ids)}")

        # Assemble and schema-validate the would-be ApprovalRecord before consuming the nonce
        # (finding F5, Round 2): a ContractShapeError here (e.g. a blank verified_actor_ref) is a
        # caller input problem the caller can retry with a corrected call, and must not burn the
        # legitimate nonce it was about to retry with.
        approval: dict[str, Any] = {
            "tenant_id": tenant_id,
            "id": approval_id or self._new_id(),
            "decision_id": {"tenant_id": tenant_id, "id": decision_id},
            "reviewed_revision": expected_revision,
            "approved_by": approved_by,
            "verified_actor_ref": verified_actor_ref,
            "approved_payload": decision["display_payload"],
            "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
            "payload_hash": decision["payload_hash"],
            "scope_manifest": scope_manifest,
            "approved_at": approved_at,
        }
        if policy_version is not None:
            approval["policy_version"] = policy_version
        if expires_at is not None:
            approval["expires_at"] = expires_at
        if confirmation_evidence is not None:
            approval["confirmation_evidence"] = confirmation_evidence
        schema_validation.validate("ApprovalRecord", approval)

        if self.repository.consume_nonce(nonce_id) is None:
            raise unverified_approval_rejected("confirmation nonce was consumed by a concurrent request")

        stored, created = self.repository.approve(approval, selected_option_id)
        if not created and stored["id"] != approval["id"]:
            # UNIQUE(tenant_id, decision_id, reviewed_revision): a concurrent approve under a
            # different Idempotency-Key already landed between our PENDING check and here.
            raise version_conflict(f"decision {decision_id} revision {expected_revision} was already approved")

        if created:
            self.repository.put_idempotency(
                tenant_id, approved_by["actor_id"], "approve_decision", idempotency_key, request_hash, {"id": stored["id"]}
            )
        return stored

    @_command
    def reject_decision(
        self,
        *,
        tenant_id: str,
        decision_id: str,
        expected_revision: int,
        selected_option_id: str,
        rejected_by: dict[str, Any],
        reason: str,
        idempotency_key: str,
        if_match_revision: int | None = None,
    ) -> dict[str, Any]:
        if if_match_revision is not None and if_match_revision != expected_revision:
            raise version_conflict("expected_revision and If-Match ETag disagree; refusing to guess which applies")

        request_hash = canonical_json.payload_hash(
            {
                "decision_id": decision_id,
                "revision": expected_revision,
                "selected_option_id": selected_option_id,
                "reason": reason,
            }
        )
        idem = self.repository.get_idempotency(tenant_id, rejected_by["actor_id"], "reject_decision", idempotency_key)
        if idem is not None:
            if idem["request_hash"] != request_hash:
                raise idempotency_conflict("Idempotency-Key reused with different content for reject_decision")
            replayed = self.repository.get_decision_revision(tenant_id, decision_id, idem["result_ref"]["revision"])
            stored_reason = self.repository.get_rejection_reason(tenant_id, decision_id, idem["result_ref"]["revision"])
            if stored_reason is not None:
                replayed["reason"] = stored_reason["reason"]
            return replayed

        decision = self.repository.get_decision_latest(tenant_id, decision_id)
        if decision is None:
            raise cross_tenant_rejected("decision not found in this tenant")
        if decision["revision"] != expected_revision:
            raise authorization_stale(
                f"decision {decision_id} is now at revision {decision['revision']}, not {expected_revision}"
            )
        if decision["status"] != "PENDING":
            raise version_conflict(f"decision {decision_id} revision {expected_revision} is already {decision['status']}")
        if rejected_by["actor_kind"] != decision["requested_role"]:
            raise actor_role_mismatch(
                f"decision requires requested_role={decision['requested_role']!r}, "
                f"rejected_by.actor_kind={rejected_by['actor_kind']!r}"
            )
        option_ids = {o["option_id"] for o in decision["options"]}
        if selected_option_id not in option_ids:
            raise ValueError(f"selected_option_id {selected_option_id!r} is not one of {sorted(option_ids)}")

        updated = self.repository.update_decision_status(tenant_id, decision_id, expected_revision, "REJECTED", selected_option_id)
        self.repository.put_rejection_reason(tenant_id, decision_id, expected_revision, reason, rejected_by)
        self.repository.put_idempotency(
            tenant_id, rejected_by["actor_id"], "reject_decision", idempotency_key, request_hash,
            {"decision_id": decision_id, "revision": expected_revision},
        )
        updated["reason"] = reason
        return updated

    @_command
    def expire_decisions(self, *, tenant_id: str, now: str) -> list[dict[str, Any]]:
        expired = []
        for decision in self.repository.list_pending_decisions(tenant_id):
            if is_at_or_before(decision["expires_at"], now):
                expired.append(
                    self.repository.update_decision_status(tenant_id, decision["id"], decision["revision"], "EXPIRED")
                )
        return expired

    # -- ExecutionAuthorization (SD §1/§5) ----------------------------------------

    @_command
    def issue_execution_authorization(
        self,
        *,
        tenant_id: str,
        work_id: dict[str, Any],
        root_business_key: str,
        capabilities: list[str],
        manifest: list[dict[str, Any]],
        issued_at: str,
        now: str,
        resource_refs: list[dict[str, Any]] | None = None,
        grant_refs: list[dict[str, Any]] | None = None,
        approval_refs: list[dict[str, Any]] | None = None,
        consent_refs: list[dict[str, Any]] | None = None,
        policy_versions: list[str] | None = None,
        expiry: str | None = None,
        id: str | None = None,
    ) -> dict[str, Any]:
        if not grant_refs and not approval_refs:
            raise policy_approval_required(
                "ExecutionAuthorization needs at least one of grant_refs (policy) or approval_refs (decision)"
            )
        _require_same_tenant(tenant_id, work_id, "work_id")
        _require_same_tenant_refs(tenant_id, resource_refs, "resource_refs")
        _require_same_tenant_refs(tenant_id, consent_refs, "consent_refs")
        for item in manifest:
            _require_same_tenant(tenant_id, item.get("resource_ref"), "manifest resource_ref")

        for ref in approval_refs or []:
            if ref["tenant_id"] != tenant_id:
                raise cross_tenant_rejected("approval_refs entry belongs to a different tenant")
            approval = self._require_approval_effective(tenant_id, ref["id"], now, for_issue=True)
            scope_by_item_id = {s["item_id"]: s for s in approval["scope_manifest"]}
            for item in manifest:
                scope_item = scope_by_item_id.get(item["item_id"])
                if scope_item is None or not _manifest_item_within_scope(item, scope_item, now):
                    raise authorization_scope_mismatch(
                        f"manifest item {item['item_id']!r} is outside approval {ref['id']}'s scope_manifest "
                        "(operation/resource_ref/resource_revision/channel/account/amount/purpose/expires_at "
                        "must match the approved item exactly)"
                    )

        # SD §1/§5: a single reusable grant may cover one capability while a sibling grant_ref
        # covers another; coverage is the union across every referenced grant, not a demand that
        # any one grant alone list every requested capability (finding F6).
        grants = {}
        covered_capabilities: set[str] = set()
        for ref in grant_refs or []:
            if ref["tenant_id"] != tenant_id:
                raise cross_tenant_rejected("grant_refs entry belongs to a different tenant")
            grant = self._require_grant_effective(tenant_id, ref["id"], now, for_issue=True)
            grants[ref["id"]] = grant
            covered_capabilities.update(grant.get("capabilities", []))
        if grant_refs:
            missing = [c for c in capabilities if c not in covered_capabilities]
            if missing:
                raise policy_approval_required(f"grant_refs do not cover capabilities {missing}")

        sorted_manifest = sorted(manifest, key=lambda item: item["item_id"])
        authorization: dict[str, Any] = {
            "tenant_id": tenant_id,
            "id": id or self._new_id(),
            "work_id": work_id,
            "root_business_key": root_business_key,
            "capabilities": capabilities,
            "manifest_hash": canonical_json.payload_hash(sorted_manifest),
            "issued_at": issued_at,
        }
        if resource_refs:
            authorization["resource_refs"] = resource_refs
        if grant_refs:
            authorization["grant_refs"] = grant_refs
        if consent_refs:
            authorization["consent_refs"] = consent_refs
        if approval_refs:
            authorization["approval_refs"] = approval_refs
        if policy_versions:
            authorization["policy_versions"] = policy_versions
        if expiry:
            authorization["expiry"] = expiry
        existing = self.repository.validate_issue(authorization, now)
        if existing:
            self._check_authorization_still_valid(tenant_id, existing, now)
            return existing
        schema_validation.validate("ExecutionAuthorization", authorization)
        # PostgreSQL 在相同交易鎖內依持久授權數計算用量，重送不重扣。
        for grant in grants.values():
            if grant.get("budget_remaining") is not None and grant["budget_remaining"] <= 0:
                raise policy_approval_required("grant budget exhausted")

        self.repository.put_authorization(authorization)
        return authorization

    @_command
    def try_issue_policy_covered_authorization(
        self,
        *,
        tenant_id: str,
        work_id: dict[str, Any],
        root_business_key: str,
        capabilities: list[str],
        manifest: list[dict[str, Any]],
        issued_at: str,
        now: str,
        expiry: str | None = None,
        consent_refs: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Backlog ENG-03 acceptance / SD-A-10: skip the manual decision entirely
        when a reusable grant already covers every requested capability.
        Returns None (never raises) when no covering grant exists, so the
        caller falls back to create_decision/approve_decision."""
        grant_refs: list[dict[str, Any]] = []
        seen_grant_ids: set[str] = set()
        for capability in capabilities:
            grant = self.repository.find_covering_grant(tenant_id, capability, now, work_id=work_id, root_business_key=root_business_key)
            if grant is None:
                return None
            if grant["id"] not in seen_grant_ids:
                seen_grant_ids.add(grant["id"])
                grant_refs.append({"tenant_id": tenant_id, "id": grant["id"]})
        return self.issue_execution_authorization(
            tenant_id=tenant_id,
            work_id=work_id,
            root_business_key=root_business_key,
            capabilities=capabilities,
            manifest=manifest,
            grant_refs=grant_refs,
            consent_refs=consent_refs,
            issued_at=issued_at,
            now=now,
            expiry=expiry,
        )

    # -- AuthorizationUse + pre-dispatch recheck (SD §5/§6) -----------------------

    def _require_approval_effective(
        self, tenant_id: str, approval_id: str, now: str, *, for_issue: bool
    ) -> dict[str, Any] | None:
        approval = None
        if for_issue:
            approval = self.repository.get_approval(tenant_id, approval_id)
            if approval is None:
                raise cross_tenant_rejected("approval not found in this tenant")
        if not self.repository.is_approval_effective(tenant_id, approval_id, now):
            raise authorization_revoked(f"approval {approval_id} has been revoked, paused, or expired")
        return approval

    def _require_grant_effective(
        self, tenant_id: str, grant_id: str, now: str, *, for_issue: bool
    ) -> dict[str, Any]:
        grant = self.repository.get_grant(tenant_id, grant_id, now=now)
        if grant is not None and not grant.get("revoked") and not grant.get("paused") and not is_at_or_before(grant["expiry"], now):
            return grant
        if for_issue and not self.repository.has_grant_or_standing_rule(tenant_id, grant_id):
            raise cross_tenant_rejected("grant not found in this tenant")
        raise authorization_revoked(
            f"grant {grant_id} backing this authorization is paused, revoked, expired, or unavailable"
        )

    def _check_authorization_still_valid(self, tenant_id: str, authorization: dict[str, Any], now: str) -> None:
        if authorization.get("expiry") and is_at_or_before(authorization["expiry"], now):
            raise authorization_stale(f"authorization {authorization['id']} expired at {authorization['expiry']}")
        for ref in authorization.get("approval_refs", []):
            self._require_approval_effective(tenant_id, ref["id"], now, for_issue=False)
        for ref in authorization.get("grant_refs", []):
            self._require_grant_effective(tenant_id, ref["id"], now, for_issue=False)

    def is_execution_authorization_reference_effective(
        self, *, tenant_id: str, reference_id: str, now: str, grant: bool
    ) -> bool:
        """唯讀投影單筆 ExecutionAuthorization 參照在 ``now`` 是否仍可用。

        排程預覽不能消耗額度或寫入 AuthorizationUse，但必須與簽發、消耗及
        派送前重查採用同一條持續規則生命週期判定（暫停、撤回、到期與
        approver 權限）。呼叫端將 ``False`` 視為 fail-closed。
        """
        try:
            if grant:
                self._require_grant_effective(tenant_id, reference_id, now, for_issue=False)
            else:
                self._require_approval_effective(tenant_id, reference_id, now, for_issue=False)
        except AuthorizationError:
            return False
        return True

    def is_execution_authorization_effective(
        self, *, tenant_id: str, authorization_id: str, now: str,
        child_task_id: dict[str, Any] | None = None,
    ) -> bool:
        """排程唯讀閘道與派送前重查共用的完整有效性判定。

        此入口刻意不鎖列、不建立 AuthorizationUse／item binding、不扣持續規則
        用量；正式 ``mark_dispatched`` 仍在寫入交易內重跑相同規則。
        """
        try:
            if child_task_id is not None:
                _require_same_tenant(tenant_id, child_task_id, "child_task_id")
            authorization = self.repository.get_authorization(tenant_id, authorization_id)
            if authorization is None:
                return False
            self._check_authorization_still_valid(tenant_id, authorization, now)
            self.repository.preview_recheck(authorization, now, child=child_task_id)
        except AuthorizationError:
            return False
        return True

    @_command
    def consume_authorization_use(
        self,
        *,
        tenant_id: str,
        authorization_id: str,
        root_task_id: dict[str, Any],
        root_business_key: str,
        request_hash: str,
        used_at: str,
        now: str,
    ) -> dict[str, Any]:
        _require_same_tenant(tenant_id, root_task_id, "root_task_id")
        with self.repository.lock_for(tenant_id, authorization_id):
            authorization = self.repository.get_authorization(tenant_id, authorization_id)
            if authorization is None:
                raise cross_tenant_rejected("authorization not found in this tenant")
            self._check_authorization_still_valid(tenant_id, authorization, now)
            self.repository.recheck(authorization, now, dispatch=False)
            if authorization["root_business_key"] != root_business_key:
                raise authorization_scope_mismatch(
                    f"authorization {authorization_id} is bound to root_business_key "
                    f"{authorization['root_business_key']!r}, not {root_business_key!r}"
                )

            existing = self.repository.get_authorization_use(tenant_id, authorization_id)
            if existing is not None:
                if existing["root_task_id"]["id"] == root_task_id["id"]:
                    if existing["request_hash"] != request_hash:
                        raise idempotency_conflict(
                            f"authorization {authorization_id} was already used by root task "
                            f"{root_task_id['id']} with a different request_hash"
                        )
                    return existing  # SD-A-06: resend finds the same use, not a new one
                raise authorization_use_already_bound(
                    f"authorization {authorization_id} already consumed by root task "
                    f"{existing['root_task_id']['id']}; cannot bind a second root"
                )

            use: dict[str, Any] = {
                "tenant_id": tenant_id,
                "id": self._new_id(),
                "authorization_id": {"tenant_id": tenant_id, "id": authorization_id},
                "root_task_id": root_task_id,
                "root_business_key": root_business_key,
                "request_hash": request_hash,
                "used_at": used_at,
            }
            schema_validation.validate("AuthorizationUse", use)
            stored, _created = self.repository.put_authorization_use_if_absent(tenant_id, authorization_id, use)
            return stored

    def _dispatch(self, tenant_id, authorization_id, now, child_task_id, *, mark):
        _require_same_tenant(tenant_id, child_task_id, "child_task_id")
        with self.repository.lock_for(tenant_id, authorization_id):
            authorization = self.repository.get_authorization(tenant_id, authorization_id)
            if authorization is None:
                raise cross_tenant_rejected("authorization not found in this tenant")
            self._check_authorization_still_valid(tenant_id, authorization, now)
            self.repository.recheck(authorization, now, dispatch=True, child=child_task_id)
            if mark:
                self.repository.mark_dispatched(tenant_id, authorization_id, now)

    @_command
    def precheck_before_dispatch(self, *, tenant_id: str, authorization_id: str, now: str,
                                 child_task_id: dict[str, Any] | None = None) -> None:
        """每次送出前重查，GROUP 必須指定實際送出的子項。"""
        self._dispatch(tenant_id, authorization_id, now, child_task_id, mark=False)

    @_command
    def mark_dispatched(self, *, tenant_id: str, authorization_id: str, now: str,
                        child_task_id: dict[str, Any] | None = None) -> None:
        """在撤回共用的交易鎖內重查並記錄 dispatch，已送出的動作需另查核結果。"""
        self._dispatch(tenant_id, authorization_id, now, child_task_id, mark=True)

    @_command
    def is_approval_effective(self, *, tenant_id: str, approval_id: str, at: str) -> bool:
        return self.repository.is_approval_effective(tenant_id, approval_id, at)

    # -- ApprovalRevocation (SD §2/§6, ADR 0003) -----------------------------------

    @_command
    def revoke_approval(
        self,
        *,
        tenant_id: str,
        approval_id: str,
        revoked_by: dict[str, Any],
        reason: str,
        effective_at: str,
        created_at: str,
        id: str | None = None,
    ) -> dict[str, Any]:
        approval = self.repository.get_approval(tenant_id, approval_id)
        if approval is None:
            raise cross_tenant_rejected("approval not found in this tenant")
        if revoked_by["actor_kind"] not in ("EMPLOYEE", "SYSTEM"):
            raise revocation_not_permitted(f"actor_kind {revoked_by['actor_kind']!r} may not revoke an approval")

        revocation: dict[str, Any] = {
            "tenant_id": tenant_id,
            "id": id or self._new_id(),
            "approval_id": {"tenant_id": tenant_id, "id": approval_id},
            "revoked_by": revoked_by,
            "reason": reason,
            "effective_at": effective_at,
            "created_at": created_at,
        }
        schema_validation.validate("ApprovalRevocation", revocation)
        stored, created = self.repository.put_revocation_if_absent(tenant_id, approval_id, revocation)

        affected: list[dict[str, Any]] = []
        if created:
            for authorization in self.repository.find_authorizations_referencing_approval(tenant_id, approval_id):
                auth_id = authorization["id"]
                with self.repository.lock_for(tenant_id, auth_id):
                    if self.repository.is_dispatched(tenant_id, auth_id):
                        # SD §6: already sent externally; revoke only blocks *new* dispatch
                        # attempts from here on (enforced by precheck_before_dispatch), the
                        # action already in flight proceeds to reconciliation (ENG-05 scope).
                        affected.append({"authorization_id": auth_id, "outcome": "DISPATCHED_PROCEEDS_TO_RECONCILIATION"})
                    else:
                        affected.append({"authorization_id": auth_id, "outcome": "NOT_YET_DISPATCHED_BLOCKED"})
        return {"revocation": stored, "resent": not created, "affected_authorizations": affected}

    # -- Standing rules (AUTHORITY_GRANT lifecycle, preview, pause/resume) --------

    def _project_standing_rule(self, record: dict[str, Any], now: str) -> dict[str, Any]:
        approval = record["approval"]
        decision = record["decision"]
        payload = record["payload"]
        revocation = record["revocation"]
        controls = record["control_history"]
        authorizations = record["authorizations"]
        approver_permitted = bool(record["approver_permitted"])

        expires_at = standing_rule_effective_expiry(approval, payload)
        status = standing_rule_status(
            expires_at=expires_at,
            revoked=revocation is not None,
            control_history=controls,
            now=now,
        )
        effective, _reason = evaluate_standing_rule_effective(
            status,
            approver_permitted=approver_permitted,
            approved_at=approval.get("approved_at"),
            now=now,
        )
        limit_item = payload["manifest_items"][0]
        max_uses = payload["max_uses"]
        used_count = len(authorizations)
        control_sequence = max((c["sequence"] for c in controls), default=0)
        return {
            "approval_id": approval["id"],
            "decision_id": decision["id"],
            "reviewed_revision": approval["reviewed_revision"],
            "tenant_id": approval["tenant_id"],
            "status": status,
            "control_sequence": control_sequence,
            "effective": effective,
            "approver_authority_valid": approver_permitted,
            "principal_kind": payload["principal_kind"],
            "target_type": payload["target_type"],
            "target_id": payload["target_id"],
            "target_revision": payload["target_revision"],
            "resource_scope": payload.get("resource_scope", "RESOURCE_REVISION"),
            "resource_ref": limit_item.get("resource_ref"),
            "resource_revision": limit_item.get("resource_revision"),
            "channel": limit_item.get("channel"),
            "account": limit_item.get("account"),
            "operation": payload["operation"],
            "purpose": payload["purpose"],
            "data_purpose": payload["data_purpose"],
            "amount_limit": limit_item.get("amount"),
            "max_uses": max_uses,
            "used_count": used_count,
            "remaining_uses": max(0, max_uses - used_count),
            "approved_at": approval["approved_at"],
            "expires_at": expires_at,
            "policy_version": approval.get("policy_version") or payload["service_or_policy_version"],
            "approved_by": approval["approved_by"],
            "verified_actor_ref": approval["verified_actor_ref"],
            "payload_hash": approval["payload_hash"],
            "revocation": revocation,
            "scheduled_revocation": record.get("scheduled_revocation"),
            "control_history": controls,
            "referenced_cases": [
                {
                    "case_id": auth["case_id"],
                    "work_id": auth["work_id"],
                    "authorization_id": auth["authorization_id"],
                    "root_business_key": auth["root_business_key"],
                    "issued_at": auth["issued_at"],
                    "dispatched": auth["dispatched"],
                }
                for auth in authorizations
            ],
        }

    def _classify_affected_authorizations(
        self, tenant_id: str, approval_id: str
    ) -> list[dict[str, Any]]:
        affected: list[dict[str, Any]] = []
        for authorization in self.repository.find_authorizations_referencing_approval(tenant_id, approval_id):
            auth_id = authorization["id"]
            with self.repository.lock_for(tenant_id, auth_id):
                if self.repository.is_dispatched(tenant_id, auth_id):
                    affected.append({
                        "authorization_id": auth_id,
                        "outcome": "DISPATCHED_PROCEEDS_TO_RECONCILIATION",
                    })
                else:
                    affected.append({
                        "authorization_id": auth_id,
                        "outcome": "NOT_YET_DISPATCHED_BLOCKED",
                    })
        return affected

    @_command
    def list_standing_rules(
        self,
        *,
        tenant_id: str,
        actor: dict[str, Any],
        now: str | None = None,
        verified_actor_ref: str | None = None,
        status: str | None = None,
        operation: str | None = None,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in STANDING_RULE_STATUSES:
            raise ValueError(f"status must be one of {STANDING_RULE_STATUSES}")
        records = self.repository.list_standing_rule_records(tenant_id, now)
        out = [self._project_standing_rule(rec, now) for rec in records]
        if status is not None:
            out = [r for r in out if r["status"] == status]
        if operation is not None:
            out = [r for r in out if r["operation"] == operation]
        return out

    @_command
    def get_standing_rule(
        self,
        *,
        tenant_id: str,
        approval_id: str,
        actor: dict[str, Any],
        now: str | None = None,
        verified_actor_ref: str | None = None,
    ) -> dict[str, Any]:
        record = self.repository.get_standing_rule_record(tenant_id, approval_id, now)
        if record is None:
            raise cross_tenant_rejected("standing rule not found in this tenant")
        return self._project_standing_rule(record, now)

    def _validate_candidate_standing_rule_payload(
        self, tenant_id: str, payload: dict[str, Any] | None, now: str
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("candidate_payload is required for CREATE preview")
        if payload.get("tenant_id") != tenant_id:
            raise cross_tenant_rejected("candidate_payload.tenant_id does not match the requesting tenant")
        if isinstance(payload.get("work_id"), dict):
            _require_same_tenant(tenant_id, payload.get("work_id"), "work_id")
        if isinstance(payload.get("target_id"), dict):
            _require_same_tenant(tenant_id, payload.get("target_id"), "target_id")
        if isinstance(payload.get("required_consent_refs"), list):
            for ref in payload["required_consent_refs"]:
                if isinstance(ref, dict):
                    _require_same_tenant(tenant_id, ref, "required_consent_refs")
        if isinstance(payload.get("manifest_items"), list):
            for item in payload["manifest_items"]:
                if isinstance(item, dict) and isinstance(item.get("resource_ref"), dict):
                    _require_same_tenant(tenant_id, item["resource_ref"], "manifest_items.resource_ref")
        validate_canonical_payload(payload)
        approval_option_id = payload.get("approval_option_id")
        options = (
            [{"option_id": approval_option_id, "description": "preview"}]
            if isinstance(approval_option_id, str) and approval_option_id.strip()
            else []
        )
        synthetic_decision = {
            "tenant_id": tenant_id,
            "id": str(uuid.uuid4()),
            "work_id": payload["work_id"],
            "decision_type": "AUTHORITY_GRANT",
            "revision": 1,
            "status": "PENDING",
            "options": options,
            "payload_hash": canonical_json.payload_hash(payload),
            "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
            "display_payload": payload,
            "target_revision": payload["target_revision"],
            "expires_at": payload["expires_at"],
            "requested_role": "EMPLOYEE",
            "created_at": now,
        }
        validate_display(synthetic_decision)
        schema_validation.validate("DecisionRequest", synthetic_decision)
        schema_validation.validate("ManifestItem", payload["manifest_items"][0])
        return payload

    def _coverage_status(
        self, entries: list[tuple[str, int]]
    ) -> tuple[str, str | None, bool, bool]:
        """Return (status, effective_rule_id, can_issue_new_actions, existing_authorizations_can_continue)."""
        if not entries:
            return "NO_ACTIVE_RULE", None, False, False
        if len(entries) == 1:
            rule_id, remaining_uses = entries[0]
            if remaining_uses > 0:
                return "SINGLE_EFFECTIVE_RULE", rule_id, True, True
            return "SINGLE_RULE_EXHAUSTED", None, False, True
        return "BLOCKED_BY_AMBIGUITY", None, False, False

    @_command
    def preview_standing_rule_impact(
        self,
        *,
        tenant_id: str,
        action: str,
        actor: dict[str, Any],
        now: str | None = None,
        approval_id: str | None = None,
        candidate_payload: dict[str, Any] | None = None,
        expected_policy_version: str | None = None,
        verified_actor_ref: str | None = None,
    ) -> dict[str, Any]:
        if action not in ("CREATE", "PAUSE", "RESUME", "REVOKE"):
            raise ValueError("action must be one of ('CREATE', 'PAUSE', 'RESUME', 'REVOKE')")

        target_record = None
        target_projected = None
        if action == "CREATE":
            target_payload = self._validate_candidate_standing_rule_payload(tenant_id, candidate_payload, now)
            target_id = None
        else:
            if not approval_id:
                raise ValueError(f"approval_id is required for {action} preview")
            target_record = self.repository.get_standing_rule_record(tenant_id, approval_id, now)
            if target_record is None:
                raise cross_tenant_rejected("standing rule not found in this tenant")
            target_payload = target_record["payload"]
            target_projected = self._project_standing_rule(target_record, now)
            target_id = approval_id

        all_records = self.repository.list_standing_rule_records(tenant_id, now)
        others: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for rec in all_records:
            proj = self._project_standing_rule(rec, now)
            if target_id is not None and proj["approval_id"] == target_id:
                continue
            others.append((rec, proj))

        overlapping_rules = [
            proj for rec, proj in others
            if proj["status"] not in ("REVOKED", "EXPIRED")
            and (
                standing_rules_conflict(target_payload, rec["payload"])
                or standing_rules_overlap(target_payload, rec["payload"])
            )
        ]
        conflicting_peers = [
            (rec, proj) for rec, proj in others
            if proj["effective"] and standing_rules_conflict(target_payload, rec["payload"])
        ]
        conflicting_rules = [proj for _rec, proj in conflicting_peers]

        blockers: list[str] = []
        if action == "CREATE":
            if is_at_or_before(target_payload["expires_at"], now):
                blockers.append("EXPIRED")
        elif action == "PAUSE":
            if target_projected["status"] == "REVOKED":
                blockers.append("REVOKED")
            elif target_projected["status"] == "EXPIRED":
                blockers.append("EXPIRED")
            elif target_projected["status"] == "PAUSED":
                blockers.append("ALREADY_PAUSED")
        elif action == "RESUME":
            if target_projected["status"] == "REVOKED":
                blockers.append("REVOKED")
            elif target_projected["status"] == "EXPIRED":
                blockers.append("EXPIRED")
            elif target_projected["status"] != "PAUSED":
                blockers.append("NOT_PAUSED")
            if not target_projected["approver_authority_valid"]:
                blockers.append("APPROVER_AUTHORITY_REVOKED")
            if (
                expected_policy_version is not None
                and expected_policy_version != target_projected["policy_version"]
            ):
                blockers.append("POLICY_VERSION_MISMATCH")
        elif action == "REVOKE":
            if target_projected["status"] == "REVOKED":
                blockers.append("ALREADY_REVOKED")
            elif target_projected["scheduled_revocation"] is not None:
                blockers.append("REVOCATION_ALREADY_SCHEDULED")

        can_apply = not blockers

        # Simulate find_covering_grant ambiguity rule (len(candidates) == 1) and remaining_uses
        peer_entries = [(proj["approval_id"], proj["remaining_uses"]) for _rec, proj in conflicting_peers]
        before_entries = list(peer_entries)
        if target_projected is not None and target_projected["effective"]:
            before_entries.append((target_projected["approval_id"], target_projected["remaining_uses"]))

        if not can_apply:
            after_entries = list(before_entries)
        elif action == "CREATE":
            after_entries = list(peer_entries) + [("CANDIDATE", target_payload["max_uses"])]
        elif action == "RESUME":
            after_entries = list(peer_entries) + [(target_id, target_projected["remaining_uses"])]
        else:
            after_entries = list(peer_entries)

        before_ids = [rid for rid, _rem in before_entries]
        after_ids = [rid for rid, _rem in after_entries]
        (
            before_status,
            before_effective_id,
            before_can_issue,
            before_existing_can_continue,
        ) = self._coverage_status(before_entries)
        (
            after_status,
            after_effective_id,
            after_can_issue,
            after_existing_can_continue,
        ) = self._coverage_status(after_entries)
        candidate_becomes_effective = (
            action == "CREATE" and can_apply and after_status == "SINGLE_EFFECTIVE_RULE"
        )
        if after_effective_id == "CANDIDATE":
            after_effective_id = None

        not_yet_dispatched: list[dict[str, Any]] = []
        dispatched: list[dict[str, Any]] = []

        def _append_preview_auth(auth: dict[str, Any], undispatched_outcome: str) -> None:
            entry = dict(auth)
            if auth["dispatched"]:
                entry["outcome"] = "DISPATCHED_PROCEEDS_TO_RECONCILIATION"
                dispatched.append(entry)
            elif auth.get("expiry") and is_at_or_before(auth["expiry"], now):
                entry["outcome"] = "AUTHORIZATION_EXPIRED"
                not_yet_dispatched.append(entry)
            else:
                entry["outcome"] = undispatched_outcome
                not_yet_dispatched.append(entry)

        if action in ("PAUSE", "REVOKE") and target_record is not None:
            scheduled_pending = (
                action == "REVOKE"
                and not can_apply
                and "REVOCATION_ALREADY_SCHEDULED" in blockers
                and target_projected["status"] == "ACTIVE"
            )
            target_outcome = (
                "SCHEDULED_REVOCATION_PENDING"
                if scheduled_pending
                else "NOT_YET_DISPATCHED_BLOCKED"
            )
            for auth in target_record["authorizations"]:
                _append_preview_auth(auth, target_outcome)
            if can_apply and target_id in before_ids and before_status == "BLOCKED_BY_AMBIGUITY":
                peer_undispatched_outcome = (
                    "NOT_YET_DISPATCHED_UNBLOCKED"
                    if after_existing_can_continue
                    else "REMAINS_BLOCKED_BY_CONFLICT"
                )
                for rec, _proj in conflicting_peers:
                    for auth in rec["authorizations"]:
                        _append_preview_auth(auth, peer_undispatched_outcome)
        elif action == "RESUME" and target_record is not None:
            target_undispatched_outcome = (
                "ELIGIBLE_ON_RESUME"
                if can_apply and after_existing_can_continue
                else ("REMAINS_BLOCKED_BY_CONFLICT" if can_apply else "REMAINS_BLOCKED")
            )
            for auth in target_record["authorizations"]:
                _append_preview_auth(auth, target_undispatched_outcome)
            if can_apply and after_status == "BLOCKED_BY_AMBIGUITY":
                for rec, _proj in conflicting_peers:
                    for auth in rec["authorizations"]:
                        _append_preview_auth(auth, "NOT_YET_DISPATCHED_BLOCKED_BY_CONFLICT")
        elif action == "CREATE" and can_apply and after_status == "BLOCKED_BY_AMBIGUITY":
            for rec, _proj in conflicting_peers:
                for auth in rec["authorizations"]:
                    _append_preview_auth(auth, "NOT_YET_DISPATCHED_BLOCKED_BY_CONFLICT")

        return {
            "persisted": False,
            "action": action,
            "approval_id": target_id,
            "can_apply": can_apply,
            "blockers": blockers,
            "scheduled_revocation": (
                target_projected["scheduled_revocation"] if target_projected is not None else None
            ),
            "overlapping_rules": overlapping_rules,
            "conflicting_rules": conflicting_rules,
            "not_yet_dispatched_authorizations": not_yet_dispatched,
            "dispatched_authorizations": dispatched,
            "auto_coverage": {
                "before_status": before_status,
                "before_effective_rule_id": before_effective_id,
                "before_can_issue_new_actions": before_can_issue,
                "before_existing_authorizations_can_continue": before_existing_can_continue,
                "active_rule_ids_before": before_ids,
                "after_status": after_status,
                "after_effective_rule_id": after_effective_id,
                "after_can_issue_new_actions": after_can_issue,
                "after_existing_authorizations_can_continue": after_existing_can_continue,
                "candidate_becomes_effective": candidate_becomes_effective,
                "active_rule_ids_after": after_ids,
            },
        }

    @_command
    def pause_standing_rule(
        self,
        *,
        tenant_id: str,
        approval_id: str,
        paused_by: dict[str, Any],
        reason: str,
        expected_sequence: int,
        idempotency_key: str,
        now: str | None = None,
        verified_actor_ref: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason is required")
        if type(expected_sequence) is not int or expected_sequence < 0:
            raise ValueError("expected_sequence must be a non-negative integer")
        if paused_by.get("actor_kind") not in ("EMPLOYEE", "SYSTEM"):
            raise actor_role_mismatch(f"actor_kind {paused_by.get('actor_kind')!r} may not pause a standing rule")

        request_hash = canonical_json.payload_hash(
            {
                "approval_id": approval_id,
                "expected_sequence": expected_sequence,
                "reason": reason,
                "verified_actor_ref": verified_actor_ref,
            }
        )
        idem = self.repository.get_idempotency(
            tenant_id, paused_by["actor_id"], "pause_standing_rule", idempotency_key
        )
        if idem is not None:
            if idem["request_hash"] != request_hash:
                raise idempotency_conflict("Idempotency-Key reused with different content for pause_standing_rule")
            return {**idem["result_ref"], "resent": True}

        record = self.repository.get_standing_rule_record(tenant_id, approval_id, now)
        if record is None:
            raise cross_tenant_rejected("standing rule not found in this tenant")
        projected = self._project_standing_rule(record, now)
        if projected["status"] == "REVOKED":
            raise authorization_revoked(f"standing rule {approval_id} has been revoked")
        if projected["status"] == "EXPIRED":
            raise authorization_stale(f"standing rule {approval_id} has expired")
        if projected["control_sequence"] != expected_sequence:
            raise version_conflict(
                f"standing rule {approval_id} is at control_sequence {projected['control_sequence']}, "
                f"not {expected_sequence}"
            )
        if projected["status"] == "PAUSED":
            raise version_conflict(f"standing rule {approval_id} is already paused")

        control: dict[str, Any] = {
            "approval_id": approval_id,
            "action": "PAUSE",
            "sequence": projected["control_sequence"] + 1,
            "actor": paused_by,
            "verified_actor_ref": verified_actor_ref,
            "reason": reason,
            "effective_at": now,
            "recorded_at": now,
        }
        stored_control = self.repository.append_standing_rule_control(tenant_id, approval_id, control)
        affected = self._classify_affected_authorizations(tenant_id, approval_id)
        result = {
            "control": stored_control,
            "status": "PAUSED",
            "affected_authorizations": affected,
        }
        self.repository.put_idempotency(
            tenant_id, paused_by["actor_id"], "pause_standing_rule", idempotency_key,
            request_hash, result,
        )
        return {**result, "resent": False}

    @_command
    def resume_standing_rule(
        self,
        *,
        tenant_id: str,
        approval_id: str,
        resumed_by: dict[str, Any],
        reason: str,
        expected_sequence: int,
        expected_policy_version: str,
        idempotency_key: str,
        now: str | None = None,
        verified_actor_ref: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason is required")
        if not isinstance(expected_policy_version, str) or not expected_policy_version.strip():
            raise ValueError("expected_policy_version is required")
        if type(expected_sequence) is not int or expected_sequence < 0:
            raise ValueError("expected_sequence must be a non-negative integer")
        if resumed_by.get("actor_kind") != "EMPLOYEE":
            raise actor_role_mismatch(f"actor_kind {resumed_by.get('actor_kind')!r} may not resume a standing rule")

        request_hash = canonical_json.payload_hash(
            {
                "approval_id": approval_id,
                "expected_sequence": expected_sequence,
                "expected_policy_version": expected_policy_version,
                "reason": reason,
                "verified_actor_ref": verified_actor_ref,
            }
        )
        idem = self.repository.get_idempotency(
            tenant_id, resumed_by["actor_id"], "resume_standing_rule", idempotency_key
        )
        if idem is not None:
            if idem["request_hash"] != request_hash:
                raise idempotency_conflict("Idempotency-Key reused with different content for resume_standing_rule")
            return {**idem["result_ref"], "resent": True}

        record = self.repository.get_standing_rule_record(tenant_id, approval_id, now)
        if record is None:
            raise cross_tenant_rejected("standing rule not found in this tenant")
        if not self.repository.check_approver_retained(tenant_id, record["approval"], record["decision"]["id"]):
            raise actor_role_mismatch("original approver authority is no longer retained")

        projected = self._project_standing_rule(record, now)
        if projected["status"] == "REVOKED":
            raise authorization_revoked(f"standing rule {approval_id} has been revoked and cannot be resumed")
        if projected["status"] == "EXPIRED":
            raise authorization_stale(f"standing rule {approval_id} has expired and cannot be resumed")
        if (
            expected_policy_version != projected["policy_version"]
            or expected_policy_version != record["payload"]["service_or_policy_version"]
        ):
            raise authorization_stale(
                f"expected_policy_version {expected_policy_version!r} does not match "
                f"rule policy_version {projected['policy_version']!r}"
            )
        if projected["control_sequence"] != expected_sequence:
            raise version_conflict(
                f"standing rule {approval_id} is at control_sequence {projected['control_sequence']}, "
                f"not {expected_sequence}"
            )
        if projected["status"] != "PAUSED":
            raise version_conflict(f"standing rule {approval_id} is not paused (status={projected['status']})")

        control: dict[str, Any] = {
            "approval_id": approval_id,
            "action": "RESUME",
            "sequence": projected["control_sequence"] + 1,
            "actor": resumed_by,
            "verified_actor_ref": verified_actor_ref,
            "reason": reason,
            "policy_version": expected_policy_version,
            "effective_at": now,
            "recorded_at": now,
        }
        stored_control = self.repository.append_standing_rule_control(tenant_id, approval_id, control)
        result = {
            "control": stored_control,
            "status": "ACTIVE",
        }
        self.repository.put_idempotency(
            tenant_id, resumed_by["actor_id"], "resume_standing_rule", idempotency_key,
            request_hash, result,
        )
        return {**result, "resent": False}
