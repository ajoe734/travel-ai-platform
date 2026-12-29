"""Durable improvement workflow: policy-covered Work vs out-of-scope DecisionRequest."""
from __future__ import annotations

from copy import deepcopy
from typing import Any, Callable
import uuid

from db.repository import (
    approval_repository,
    execution_repository,
    insight_repository as repo,
    work_repository,
)
from services.authorization import canonical_json
from services.authorization.temporal import is_at_or_before
from . import observation_window as ow
from .planning import validate_cash_savings_claim
from .review import build_effect_review


def _err(code: str) -> Exception:
    from .service import InsightError
    return InsightError(code)


def _require_text(value: Any, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _err(code)
    return value


def _validate_manifest_items(
    *,
    tenant_id: str,
    operation: str,
    purpose: str,
    expires_at: str,
    manifest_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not isinstance(manifest_items, list) or not manifest_items:
        raise _err("IMPROVEMENT_MANIFEST_REQUIRED")
    item_ids: list[str] = []
    for item in manifest_items:
        if not isinstance(item, dict):
            raise _err("IMPROVEMENT_MANIFEST_INVALID")
        item_id = _require_text(item.get("item_id"), "IMPROVEMENT_MANIFEST_INVALID")
        item_ids.append(item_id)
        ref = item.get("resource_ref")
        if not isinstance(ref, dict) or ref.get("tenant_id") != tenant_id or not ref.get("id"):
            raise _err("IMPROVEMENT_MANIFEST_SCOPE_MISMATCH")
        if item.get("operation") != operation or item.get("purpose") != purpose:
            raise _err("IMPROVEMENT_MANIFEST_SCOPE_MISMATCH")
        if item.get("expires_at") != expires_at:
            raise _err("IMPROVEMENT_MANIFEST_SCOPE_MISMATCH")
        rev = item.get("resource_revision")
        if type(rev) is not int or rev < 1:
            raise _err("IMPROVEMENT_MANIFEST_INVALID")
    if item_ids != sorted(set(item_ids)):
        raise _err("IMPROVEMENT_MANIFEST_ORDER_INVALID")
    return deepcopy(manifest_items)


def _build_completion_conditions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build schema-compliant per-item completion conditions in deterministic manifest order."""
    return [
        {
            "condition_id": f"item:{item['item_id']}",
            "description": f"分項 {item['item_id']} 具有已驗證的執行證據",
            "satisfied": False,
        }
        for item in items
    ]


def _validate_decision_options(options: list[dict[str, str]] | None) -> list[dict[str, str]]:
    if options is None:
        return [
            {"option_id": "approve_improvement", "description": "Approve the prepared improvement change"},
            {"option_id": "defer_improvement", "description": "Defer this change pending further evidence"},
        ]
    if not isinstance(options, list) or not options:
        raise _err("DECISION_OPTIONS_INVALID")
    cleaned: list[dict[str, str]] = []
    seen: set[str] = set()
    for opt in options:
        if not isinstance(opt, dict) or set(opt.keys()) != {"option_id", "description"}:
            raise _err("DECISION_OPTIONS_INVALID")
        opt_id = _require_text(opt.get("option_id"), "DECISION_OPTIONS_INVALID")
        desc = _require_text(opt.get("description"), "DECISION_OPTIONS_INVALID")
        if opt_id in seen:
            raise _err("DECISION_OPTIONS_INVALID")
        seen.add(opt_id)
        cleaned.append({"option_id": opt_id, "description": desc})
    return cleaned


def _validate_followup_facts(answer_facts: list[dict[str, Any]], hypotheses: list[dict[str, Any]]) -> None:
    if not isinstance(answer_facts, list) or not answer_facts:
        raise _err("OBSERVED_FACT_SOURCE_REQUIRED")
    for fact in answer_facts:
        if not isinstance(fact, dict) or not isinstance(fact.get("source_ref"), str) or not fact["source_ref"].strip():
            raise _err("OBSERVED_FACT_SOURCE_REQUIRED")
    if not isinstance(hypotheses, list) or any(
        not isinstance(h, dict) or "source_ref" in h for h in hypotheses
    ):
        raise _err("HYPOTHESIS_MUST_NOT_MASQUERADE_AS_FACT")


class StoreImprovementAuthority:
    """Trusted server-side ``Authority`` bridge for improvement workflows.

    Permission checks and customer confirmations are delegated to explicit
    caller-supplied trusted callbacks; absent callbacks fail closed.
    """

    def __init__(
        self,
        *,
        permits_fn: Callable[[str, dict[str, Any], str, str | None, str | None], bool] | None = None,
        confirmation_fn: Callable[[str, str], dict[str, Any] | None] | None = None,
    ) -> None:
        self._permits_fn = permits_fn
        self._confirmation_fn = confirmation_fn
        self._payloads: dict[tuple[str, str, str], dict[str, Any]] = {}

    def register_payload(self, tenant_id: str, work_id: str, root_business_key: str, payload: dict[str, Any]) -> None:
        self._payloads[(tenant_id, work_id, root_business_key)] = deepcopy(payload)

    def permits(
        self,
        tenant: str,
        actor: dict[str, Any],
        action: str,
        verified_ref: str | None,
        resource_id: str | None,
    ) -> bool:
        if self._permits_fn is None:
            return False
        return bool(self._permits_fn(tenant, actor, action, verified_ref, resource_id))

    def current(self, tenant: str, work_id: str, root_business_key: str) -> dict[str, Any] | None:
        payload = self._payloads.get((tenant, work_id, root_business_key))
        return deepcopy(payload) if payload is not None else None

    def confirmation(self, tenant: str, evidence_ref: str) -> dict[str, Any] | None:
        if self._confirmation_fn is None:
            return None
        return self._confirmation_fn(tenant, evidence_ref)


def _rebuild_idempotent_result(conn: Any, tenant_id: str, stored: dict[str, Any]) -> dict[str, Any]:
    ref = stored["resource_ref"]
    state = repo.read_proposal_execution_state(conn, tenant_id=tenant_id, proposal_id=ref["proposal_id"])
    if state is None:
        raise _err("IMPROVEMENT_STATE_MISSING")
    snap = stored["response_snapshot"]
    auth_id = snap.get("authorization_id")
    auth = next((a for a in state["authorizations"] if a["id"] == auth_id), None) if auth_id else None
    decision_id = snap.get("decision_id")
    decision = next((d for d in state["decisions"] if d["id"] == decision_id), None) if decision_id else None
    return {
        "mode": snap["mode"],
        "replayed": True,
        "work": state["work"],
        "proposal": state["proposal"],
        "authorization": auth,
        "authorization_use": None,
        "execution_tasks": state["tasks"],
        "decision": decision,
        "confirmation_nonce": None,
        "decision_reason": snap.get("decision_reason"),
        "missing_material": snap.get("missing_material", []),
        "observation_plan": snap.get("observation_plan"),
    }


def launch_improvement_work(
    conn: Any,
    *,
    tenant_id: str,
    case_id: str,
    business_key: str,
    objective: str,
    insight_id: str | None,
    evidence_refs: list[dict[str, Any]],
    hypothesis_refs: list[dict[str, Any]],
    content_diff: dict[str, Any],
    cost_impact: dict[str, Any],
    shared_resource_impact: dict[str, Any],
    required_material: list[dict[str, Any]],
    principal: dict[str, Any],
    operation: str,
    purpose: str,
    data_purpose: str,
    target_type: str,
    target_id: dict[str, Any],
    target_revision: int,
    service_or_policy_version: str,
    manifest_items: list[dict[str, Any]],
    expires_at: str,
    now: str,
    customer_impact: str,
    commercial_commitment_change: bool = False,
    publication_batch: bool = False,
    authorization_service: Any = None,
    authority: Any = None,
    decision_options: list[dict[str, str]] | None = None,
    decision_type: str = "IMPROVEMENT_COMMERCIAL_DECISION",
    observation_window: dict[str, Any] | None = None,
    plan_steps: list[dict[str, Any]] | None = None,
    missing_material_channels: list[str] | None = None,
    deadline: str | None = None,
    required_consent_refs: list[dict[str, Any]] | None = None,
    subject: dict[str, Any] | None = None,
    service: Any = None,
) -> dict[str, Any]:
    """Create a durable improvement Work and route to policy execution or commercial decision."""
    from .service import InsightService, _asset_matches_requirement, _required_key

    # Fail-closed validation before any database write.
    _require_text(tenant_id, "IMPROVEMENT_SCOPE_REQUIRED")
    _require_text(case_id, "IMPROVEMENT_CASE_REQUIRED")
    _require_text(business_key, "IMPROVEMENT_BUSINESS_KEY_REQUIRED")
    _require_text(objective, "IMPROVEMENT_OBJECTIVE_REQUIRED")
    _require_text(operation, "IMPROVEMENT_OPERATION_REQUIRED")
    _require_text(purpose, "IMPROVEMENT_PURPOSE_REQUIRED")
    _require_text(data_purpose, "IMPROVEMENT_DATA_PURPOSE_REQUIRED")
    _require_text(target_type, "IMPROVEMENT_TARGET_REQUIRED")
    _require_text(service_or_policy_version, "IMPROVEMENT_POLICY_VERSION_REQUIRED")
    _require_text(customer_impact, "IMPROVEMENT_CUSTOMER_IMPACT_REQUIRED")
    if type(publication_batch) is not bool or (publication_batch and operation != "publication.update"):
        raise _err("IMPROVEMENT_MANIFEST_SCOPE_MISMATCH")
    if type(commercial_commitment_change) is not bool:
        raise _err("COMMERCIAL_COMMITMENT_FLAG_INVALID")
    if type(target_revision) is not int or target_revision < 1:
        raise _err("IMPROVEMENT_TARGET_REQUIRED")
    if not isinstance(target_id, dict) or target_id.get("tenant_id") != tenant_id or not target_id.get("id"):
        raise _err("IMPROVEMENT_TARGET_SCOPE_MISMATCH")
    if not isinstance(principal, dict) or not principal.get("actor_kind"):
        raise _err("IMPROVEMENT_PRINCIPAL_REQUIRED")
    if is_at_or_before(expires_at, now):
        raise _err("IMPROVEMENT_EXPIRED")
    if not evidence_refs and not hypothesis_refs:
        raise _err("PROPOSAL_EVIDENCE_OR_HYPOTHESIS_REQUIRED")
    try:
        repo.validate_proposal_evidence_refs_syntax(
            tenant_id=tenant_id, case_id=case_id, evidence_refs=evidence_refs,
        )
    except ValueError as exc:
        raise _err(str(exc)) from exc
    if not cost_impact or not shared_resource_impact:
        raise _err("COST_AND_SHARED_RESOURCE_IMPACT_REQUIRED")
    try:
        validate_cash_savings_claim(cost_impact)
    except ValueError as exc:
        raise _err(str(exc)) from exc
    for item in required_material:
        _required_key(item)
    items = _validate_manifest_items(
        tenant_id=tenant_id,
        operation=operation,
        purpose=purpose,
        expires_at=expires_at,
        manifest_items=manifest_items,
    )
    if publication_batch:
        from services.workbench.repository import parse_managed_publication_item_id

        seen_targets: set[tuple[str, str]] = set()
        for item in items:
            channel = item.get("channel")
            account = item.get("account")
            if (
                not isinstance(channel, str) or not channel.strip()
                or not isinstance(account, str) or not account.strip()
            ):
                raise _err("IMPROVEMENT_MANIFEST_SCOPE_MISMATCH")
            try:
                parse_managed_publication_item_id(item["item_id"], channel=channel, account=account)
            except (KeyError, ValueError, TypeError, AttributeError) as exc:
                raise _err("IMPROVEMENT_MANIFEST_SCOPE_MISMATCH") from exc
            if (channel, account) in seen_targets or len(f"{business_key}:{item['item_id']}") > 200:
                raise _err("IMPROVEMENT_MANIFEST_SCOPE_MISMATCH")
            seen_targets.add((channel, account))
    options = _validate_decision_options(decision_options)
    approval_option_id = options[0]["option_id"]
    consent_refs = list(required_consent_refs or [])
    if any(not isinstance(r, dict) or r.get("tenant_id") != tenant_id for r in consent_refs):
        raise _err("IMPROVEMENT_CONSENT_SCOPE_MISMATCH")
    normalized_window: dict[str, Any] | None = None
    if observation_window is not None:
        normalized_window = ow.window(
            observation_window["start"],
            observation_window["end"],
            observation_window["timezone"],
            observation_window.get("minimum_sample", 1),
            observation_window["source_keys"],
        )

    request_hash = canonical_json.payload_hash({
        "tenant_id": tenant_id,
        "case_id": case_id,
        "business_key": business_key,
        "objective": objective,
        "insight_id": insight_id,
        "evidence_refs": evidence_refs,
        "hypothesis_refs": hypothesis_refs,
        "content_diff": content_diff,
        "cost_impact": cost_impact,
        "shared_resource_impact": shared_resource_impact,
        "required_material": required_material,
        "principal": principal,
        "operation": operation,
        "purpose": purpose,
        "data_purpose": data_purpose,
        "target_type": target_type,
        "target_id": target_id,
        "target_revision": target_revision,
        "service_or_policy_version": service_or_policy_version,
        "manifest_items": items,
        "expires_at": expires_at,
        "customer_impact": customer_impact,
        "commercial_commitment_change": commercial_commitment_change,
        **({"publication_batch": True} if publication_batch else {}),
        "decision_type": decision_type,
        "decision_options": options,
        "observation_window": normalized_window,
        "required_consent_refs": consent_refs,
    })

    svc = service or InsightService()
    with conn.transaction():
        previous = repo.lock_launch_idempotency(conn, tenant_id=tenant_id, business_key=business_key)
        if previous is not None:
            if previous["request_hash"] != request_hash:
                raise _err("IMPROVEMENT_IDEMPOTENCY_CONFLICT")
            return _rebuild_idempotent_result(conn, tenant_id, previous)

        case_row = conn.execute(
            "SELECT owner_revision FROM case_record WHERE tenant_id = %s AND id = %s FOR SHARE",
            (tenant_id, case_id),
        ).fetchone()
        if case_row is None:
            raise _err("CASE_NOT_FOUND")
        owner_revision = case_row[0]
        try:
            repo.verify_proposal_evidence_refs(
                conn, tenant_id=tenant_id, case_id=case_id, evidence_refs=evidence_refs,
            )
        except ValueError as exc:
            raise _err(str(exc)) from exc

        work_id = str(uuid.uuid4())
        work = work_repository.create_work(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            case_id=case_id,
            work_type="IMPROVEMENT",
            objective=objective,
            completion_contract_version="improvement-v1",
            completion_conditions=_build_completion_conditions(items),
            principal=principal,
            status="RUNNING",
        )
        work_repository.create_work_plan(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            plan_revision=1,
            steps=plan_steps if plan_steps is not None else [
                {"step": "prepare_proposal", "operation": operation},
                {"step": "authorize_or_request_decision"},
                {"step": "observe_outcome"},
            ],
            planner_version="improvement-v1",
            context_refs=(
                [{"tenant_id": tenant_id, "id": insight_id}] if insight_id else []
            ),
        )
        if insight_id is not None:
            work_repository.create_work_context(
                conn,
                tenant_id=tenant_id,
                context_id=str(uuid.uuid4()),
                work_id=work_id,
                ref_kind="OTHER",
                target_id=insight_id,
                purpose="insight_basis",
            )

        proposal = svc.propose_change(
            conn,
            tenant_id=tenant_id,
            case_id=case_id,
            work_id=work_id,
            insight_id=insight_id,
            evidence_refs=evidence_refs,
            hypothesis_refs=hypothesis_refs,
            content_diff=content_diff,
            cost_impact=cost_impact,
            shared_resource_impact=shared_resource_impact,
            required_material=required_material,
        )
        work_repository.create_work_context(
            conn,
            tenant_id=tenant_id,
            context_id=str(uuid.uuid4()),
            work_id=work_id,
            ref_kind="OTHER",
            target_id=proposal["id"],
            target_revision=proposal["revision"],
            purpose="change_proposal",
        )

        # Complete preparation before deciding whether human judgment is needed.
        if required_material:
            if missing_material_channels is not None:
                missing_material = svc.ask_missing_material(
                    conn,
                    tenant_id=tenant_id,
                    proposal_id=proposal["id"],
                    requested_channels=missing_material_channels,
                    deadline=deadline,
                    now=now,
                )
            else:
                available = repo.find_usable_assets(conn, tenant_id=tenant_id, now=now)
                missing_material = [
                    req for req in required_material
                    if not any(_asset_matches_requirement(asset, req) for asset in available)
                ]
        else:
            missing_material = []

        display_payload: dict[str, Any] = {
            "schema_version": "1.0",
            "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
            "tenant_id": tenant_id,
            "purpose": purpose,
            "target_type": target_type,
            "target_id": target_id,
            "target_revision": target_revision,
            "work_id": {"tenant_id": tenant_id, "id": work_id},
            "work_revision": work["revision"],
            "owner_revision": owner_revision,
            "root_business_key": business_key,
            "operation": operation,
            "service_or_policy_version": service_or_policy_version,
            "expires_at": expires_at,
            "data_purpose": data_purpose,
            "manifest_items": items,
            "customer_impact": customer_impact,
            "required_consent_refs": consent_refs,
            "approval_option_id": approval_option_id,
            "cost_impact": cost_impact,
            "shared_resource_impact": shared_resource_impact,
            "content_diff": content_diff,
        }
        if subject is not None:
            display_payload["subject"] = subject

        register_payload = getattr(authority, "register_payload", None)
        auth = None
        if (
            not commercial_commitment_change
            and not missing_material
            and authorization_service is not None
        ):
            if callable(register_payload):
                register_payload(tenant_id, work_id, business_key, display_payload)
            auth = authorization_service.try_issue_policy_covered_authorization(
                tenant_id=tenant_id,
                work_id={"tenant_id": tenant_id, "id": work_id},
                root_business_key=business_key,
                capabilities=[operation],
                manifest=items,
                issued_at=now,
                now=now,
                expiry=expires_at,
                consent_refs=consent_refs or None,
            )

        auth_use = None
        tasks_created: list[dict[str, Any]] = []
        decision: dict[str, Any] | None = None
        nonce: str | None = None
        decision_reason: str | None = None

        if auth is not None:
            mode = "POLICY_AUTHORIZED"
            root_hash = canonical_json.payload_hash(display_payload)
            if len(items) == 1 and not publication_batch:
                root_task = execution_repository.create_execution_task(
                    conn,
                    tenant_id=tenant_id,
                    task_id=str(uuid.uuid4()),
                    work_id=work_id,
                    kind="ACTION",
                    operation=operation,
                    business_key=business_key,
                    request_hash=root_hash,
                    request_snapshot=display_payload,
                    postcondition_version="improvement-v1",
                    postcondition={"proposal_id": proposal["id"], "item_id": items[0]["item_id"]},
                    deadline=expires_at,
                    owner_revision=owner_revision,
                )
                tasks_created.append(root_task)
            else:
                # 工作台的派送閘道逐項驗證渠道與帳號，即使單一渠道也須持有 GROUP 的授權。
                version = "service-revision-publication-v1" if publication_batch else "improvement-v1"
                root_task = execution_repository.create_execution_task(
                    conn,
                    tenant_id=tenant_id,
                    task_id=str(uuid.uuid4()),
                    work_id=work_id,
                    kind="GROUP",
                    operation=operation,
                    business_key=business_key,
                    request_hash=root_hash,
                    request_snapshot=display_payload,
                    postcondition_version=version,
                    postcondition={"proposal_id": proposal["id"], "item_count": len(items)},
                    deadline=expires_at,
                    owner_revision=owner_revision,
                    status="EXECUTING" if publication_batch else "NEW",
                )
                tasks_created.append(root_task)
                for item in items:
                    child_postcondition: dict[str, Any] = {"proposal_id": proposal["id"], "item_id": item["item_id"]}
                    if publication_batch:
                        child_postcondition["channel_live_with_evidence"] = True
                        child_postcondition["channel"] = item["channel"]
                        if item.get("listing_id") is not None:
                            child_postcondition["listing_id"] = item["listing_id"]
                    child = execution_repository.create_execution_task(
                        conn,
                        tenant_id=tenant_id,
                        task_id=str(uuid.uuid4()),
                        work_id=work_id,
                        kind="ACTION",
                        parent_task_id=root_task["id"],
                        operation=operation,
                        business_key=f"{business_key}:{item['item_id']}",
                        request_hash=canonical_json.payload_hash(item),
                        request_snapshot=item,
                        postcondition_version=version,
                        postcondition=child_postcondition,
                        deadline=expires_at,
                        owner_revision=owner_revision,
                    )
                    tasks_created.append(child)

            auth_use = authorization_service.consume_authorization_use(
                tenant_id=tenant_id,
                authorization_id=auth["id"],
                root_task_id={"tenant_id": tenant_id, "id": root_task["id"]},
                root_business_key=business_key,
                request_hash=root_hash,
                used_at=now,
                now=now,
            )
            # ``consume_authorization_use`` durably binds the root task to the
            # use under the authorization lock.  The task dictionaries above
            # were created before that write, so return a fresh read rather
            # than a stale, apparently-unbound execution task to callers.
            tasks_created = execution_repository.list_tasks_for_work(
                conn, tenant_id=tenant_id, work_id=work_id
            )
            if publication_batch:
                # 尚未提交的新工作。就地綁定已消耗的授權，不得再進行一次狀態轉換而變更批准版本。
                bound = conn.execute(
                    """UPDATE work SET authority_context=jsonb_build_object(
                         'execution_authorization_id',jsonb_build_object('tenant_id',tenant_id,'id',%s::uuid))
                       WHERE tenant_id=%s AND id=%s AND revision=%s AND status='RUNNING'
                         AND authority_context IS NULL RETURNING authority_context""",
                    (auth["id"], tenant_id, work_id, work["revision"]),
                ).fetchone()
                if not bound:
                    raise _err("IMPROVEMENT_STATE_MISSING")
                work["authority_context"] = bound[0]
            # Append event without bumping work.revision so subsequent prechecks match work_revision.
            work_repository.append_work_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="improvement.policy_authorized",
                schema_version="1.0",
                payload={
                    "proposal_id": proposal["id"],
                    "proposal_revision": proposal["revision"],
                    "authorization_id": auth["id"],
                    "authorization_use_id": auth_use["id"],
                    "root_task_id": root_task["id"],
                },
                occurred_at=now,
            )
        else:
            mode = "REQUIRES_DECISION"
            expected_waiting_revision = work["revision"] + 1
            expected_execution_revision = work["revision"] + 2
            # 進入 WAITING_DECISION 及核准後回到 RUNNING 各增加一次版本。
            # 同一批准與執行授權必須核對核准後的版本，不能沿用首次查政策的版本。
            display_payload = dict(display_payload, work_revision=expected_execution_revision)
            if callable(register_payload):
                register_payload(tenant_id, work_id, business_key, display_payload)
            if commercial_commitment_change:
                decision_reason = "COMMERCIAL_COMMITMENT_CHANGE"
            elif missing_material:
                decision_reason = "MISSING_MATERIAL_RIGHTS"
            else:
                decision_reason = "OUTSIDE_STANDING_POLICY"

            if authorization_service is not None:
                decision, nonce = authorization_service.create_decision(
                    tenant_id=tenant_id,
                    work_id={"tenant_id": tenant_id, "id": work_id},
                    decision_type=decision_type,
                    options=options,
                    display_payload=display_payload,
                    target_revision=target_revision,
                    expires_at=expires_at,
                    requested_role="EMPLOYEE",
                    created_at=now,
                    context_refs=[{"tenant_id": tenant_id, "id": insight_id}] if insight_id else None,
                )
            else:
                decision_id = str(uuid.uuid4())
                digest = canonical_json.payload_hash(display_payload)
                approval_repository.create_decision_request(
                    conn,
                    tenant_id=tenant_id,
                    decision_id=decision_id,
                    revision=1,
                    work_id=work_id,
                    decision_type=decision_type,
                    options=options,
                    payload_hash=digest,
                    target_revision=target_revision,
                    expires_at=expires_at,
                    requested_role="EMPLOYEE",
                    display_payload=display_payload,
                )
                decision = approval_repository.get_decision_request(
                    conn, tenant_id=tenant_id, decision_id=decision_id, revision=1,
                )

            if decision is None:
                raise _err("IMPROVEMENT_STATE_MISSING")
            work = work_repository.update_work_status(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                expected_revision=work["revision"],
                new_status="WAITING_DECISION",
                waiting_decision={"decision_ref": {"tenant_id": tenant_id, "id": decision["id"]}},
            )
            if work["revision"] != expected_waiting_revision:
                raise _err("IMPROVEMENT_WORK_REVISION_MISMATCH")
            work_repository.append_work_event(
                conn,
                tenant_id=tenant_id,
                work_id=work_id,
                event_type="improvement.decision_requested",
                schema_version="1.0",
                payload={
                    "proposal_id": proposal["id"],
                    "decision_id": decision["id"],
                    "reason": decision_reason,
                    "decision_revision": decision["revision"],
                    "requested_role": "EMPLOYEE",
                    "expires_at": expires_at,
                    "proposal_revision": proposal["revision"],
                    "missing_material_count": len(missing_material),
                    "cost_impact": cost_impact,
                    "shared_resource_impact": shared_resource_impact,
                },
                occurred_at=now,
            )

        obs_plan = None
        if normalized_window is not None:
            obs_plan = svc.set_observation_window(
                conn,
                tenant_id=tenant_id,
                proposal_id=proposal["id"],
                expected_revision=proposal["revision"],
                start=observation_window["start"],
                end=observation_window["end"],
                timezone=observation_window["timezone"],
                source_keys=observation_window["source_keys"],
                minimum_sample=observation_window.get("minimum_sample", 1),
            )

        snapshot = {
            "mode": mode,
            "authorization_id": auth["id"] if auth else None,
            "decision_id": decision["id"] if decision else None,
            "decision_reason": decision_reason,
            "missing_material": missing_material,
            "observation_plan": obs_plan,
        }
        if publication_batch:
            snapshot["publication_batch"] = True
        repo.record_launch_idempotency(
            conn,
            tenant_id=tenant_id,
            business_key=business_key,
            request_hash=request_hash,
            response_snapshot=snapshot,
            resource_ref={"work_id": work_id, "proposal_id": proposal["id"]},
        )

        return {
            "mode": mode,
            "replayed": False,
            "work": work,
            "proposal": proposal,
            "authorization": auth,
            "authorization_use": auth_use,
            "execution_tasks": tasks_created,
            "decision": decision,
            "confirmation_nonce": nonce,
            "decision_reason": decision_reason,
            "missing_material": missing_material,
            "observation_plan": obs_plan,
        }


def record_followup_question(
    conn: Any,
    *,
    tenant_id: str,
    proposal_id: str,
    expected_revision: int,
    question: str,
    analysis_scope: dict[str, Any],
    source_refs: list[dict[str, Any]] | None = None,
    message_id: str | None = None,
    service: Any = None,
) -> int:
    """Append a scoped merchant follow-up question locked to the proposal revision."""
    from .service import InsightService, _binding

    _require_text(question, "FOLLOWUP_QUESTION_REQUIRED")
    if not isinstance(analysis_scope, dict) or not analysis_scope:
        raise _err("FOLLOWUP_SCOPE_REQUIRED")
    svc = service or InsightService()
    with conn.transaction():
        binding = _binding(conn, tenant_id, proposal_id, expected_revision)
        body = {
            "kind": "improvement_followup_question",
            "proposal_revision": binding["revision"],
            "question": question,
            "analysis_scope": analysis_scope,
        }
        return svc.append_discussion(
            conn,
            tenant_id=tenant_id,
            proposal_id=proposal_id,
            speaker="MERCHANT",
            message_kind="QUESTION",
            body=body,
            source_refs=list(source_refs or []),
            message_id=message_id,
        )


def record_followup_answer(
    conn: Any,
    *,
    tenant_id: str,
    proposal_id: str,
    expected_revision: int,
    answer_facts: list[dict[str, Any]],
    hypotheses: list[dict[str, Any]] | None = None,
    analysis_scope: dict[str, Any],
    source_refs: list[dict[str, Any]] | None = None,
    message_id: str | None = None,
    service: Any = None,
) -> int:
    """Append a sourced follow-up answer keeping facts and hypotheses separate."""
    from .service import InsightService, _binding

    hyp_list = list(hypotheses or [])
    _validate_followup_facts(answer_facts, hyp_list)
    if not isinstance(analysis_scope, dict) or not analysis_scope:
        raise _err("FOLLOWUP_SCOPE_REQUIRED")
    svc = service or InsightService()
    with conn.transaction():
        binding = _binding(conn, tenant_id, proposal_id, expected_revision)
        body = {
            "kind": "improvement_followup_answer",
            "proposal_revision": binding["revision"],
            "analysis_scope": analysis_scope,
            "facts": answer_facts,
            "hypotheses": hyp_list,
            "causality": "not_established",
        }
        return svc.append_discussion(
            conn,
            tenant_id=tenant_id,
            proposal_id=proposal_id,
            speaker="ASSISTANT",
            message_kind="ANSWER",
            body=body,
            source_refs=list(source_refs or []),
            message_id=message_id,
        )


def review_improvement_effect(
    conn: Any,
    *,
    tenant_id: str,
    proposal_id: str,
    revision: int,
    now: str,
    service: Any = None,
) -> dict[str, Any]:
    """Load persisted execution state and observation results for an effect review."""
    from .service import InsightError, InsightService

    state = repo.read_proposal_execution_state(conn, tenant_id=tenant_id, proposal_id=proposal_id)
    if state is None:
        raise InsightError("PROPOSAL_NOT_FOUND")
    current_rev = state["proposal"]["revision"]
    if type(revision) is not int or revision < 1 or revision > current_rev:
        raise InsightError("PROPOSAL_VERSION_CONFLICT")
    svc = service or InsightService()
    try:
        observation_view = svc.get_observation_window(
            conn,
            tenant_id=tenant_id,
            proposal_id=proposal_id,
            revision=revision,
            now=now,
        )
    except InsightError as exc:
        if str(exc) != "OBSERVATION_NOT_SCHEDULED":
            raise
        observation_view = None
    proposal_view = {**state["proposal"], "revision": revision}
    return build_effect_review(
        proposal=proposal_view,
        work=state["work"],
        tasks=state["tasks"],
        evidence=state["evidence"],
        publications=state["publications"],
        publication_binding=state.get("publication_binding") if revision == current_rev else None,
        decisions=state["decisions"],
        authorizations=state["authorizations"],
        observation_view=observation_view,
        source_channels=state.get("source_channels"),
        verified_proposal_evidence_refs=state.get("verified_proposal_evidence_refs"),
        unverified_proposal_evidence_refs=state.get("unverified_proposal_evidence_refs"),
    )
