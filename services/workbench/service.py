"""統一工作台服務：建立於 PostgreSQL 耐久儲存、FV1-AUTH 授權與 ExecutionWorker 之上。

保留外部工作台契約（specs/workbench/api-contract.md），同時以同一條耐久執行路徑
（lease/fence、inbox/outbox、接手/交還重讀、分項彙整、完成證據）取代原記憶體暫存與
舊版簡化 tick。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from connectors.base import Connector
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock

from services.authorization import canonical_json
from services.authorization.errors import unverified_approval_rejected
from services.execution import policy
from services.execution.worker import ExecutionWorker
from specs.full_v1.shared.thread_scope import _time

from . import schema_validation
from .errors import (
    AuthorizationStaleError,
    CrossTenantReferenceRejectedError,
    DecisionNotPendingError,
    DecisionOptionUnknownError,
    InvalidServiceRevisionFieldError,
    MissingRequiredInputError,
    VersionConflictError,
    WorkNotFoundError,
    WorkPhaseMismatchError,
)
from .repository import PostgresWorkbenchRepository, can_stop, parse_managed_publication_item_id


def _parse_timestamp(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _utc_iso(value: str) -> str:
    return _parse_timestamp(value).astimezone(timezone.utc).isoformat()


SYSTEM_ACTOR = {"actor_kind": "SYSTEM", "actor_id": "00000000-0000-4000-8000-000000000000"}

_CHANNEL_DISPLAY_STATE = {
    "NEW": "not_started",
    "VALIDATING": "not_started",
    "READY": "not_started",
    "EXECUTING": "pending",
    "WAITING": "pending",
    "UNKNOWN": "pending",
    "VERIFYING": "pending",
    "DONE": "live",
    "FAILED": "rejected",
    "CANCELLED": "cancelled",
}


def _new_id() -> str:
    return str(uuid.uuid4())


def _ref(tenant_id: str, id_: str) -> dict[str, str]:
    return {"tenant_id": tenant_id, "id": id_}


def _missing_fields(draft: dict | None) -> list[str]:
    if not draft:
        return ["asset_ref", "rights_confirmed"]
    if not draft.get("asset_ref") and not draft.get("asset_waived"):
        return ["asset_ref", "rights_confirmed"]
    if draft.get("asset_ref") and not draft.get("rights_confirmed"):
        return ["rights_confirmed"]
    return []


_PUBLICATION_DECISIONS = {
    "SERVICE_REVISION": "SERVICE_REVISION_APPROVAL",
    "IMPROVEMENT": "IMPROVEMENT_COMMERCIAL_DECISION",
}


_CHANNEL_STATE_PRIORITY = {
    "rejected": 4,
    "pending": 3,
    "not_started": 2,
    "cancelled": 1,
    "live": 0,
}


def _publication_channel(work: dict, task: dict) -> str | None:
    snapshot = task.get("request_snapshot") or {}
    # 既有政策只涵蓋單一渠道時，根任務本身即 ACTION，來源仍是完整授權清單。
    items = snapshot.get("manifest_items") or []
    if work["work_type"] == "IMPROVEMENT":
        if len(items) == 1 and isinstance(items[0], dict):
            channel = items[0].get("channel")
        else:
            channel = snapshot.get("channel")
        return channel if isinstance(channel, str) and channel.strip() else None
    return snapshot["channel"]


def _managed_improvement(decision: dict) -> bool:
    payload = decision.get("display_payload") or {}
    tenant_id = decision.get("tenant_id")
    target_id = payload.get("target_id")
    items = payload.get("manifest_items")
    if not (
        payload.get("target_type") == "SERVICE"
        and isinstance(target_id, dict)
        and target_id.get("tenant_id") == tenant_id
        and isinstance(target_id.get("id"), str)
        and target_id["id"].strip()
        and payload.get("operation") == "publication.update"
        and payload.get("purpose") == "CONTENT_UPDATE"
        and payload.get("approval_option_id") == "approve"
        and payload.get("required_consent_refs") == []
        and [x.get("option_id") for x in decision.get("options") or ()] == ["approve", "defer"]
        and isinstance(items, list)
        and bool(items)
    ):
        return False
    item_ids: list[str] = []
    seen_targets: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, dict):
            return False
        item_id = item.get("item_id")
        channel = item.get("channel")
        account = item.get("account")
        res_ref = item.get("resource_ref")
        res_rev = item.get("resource_revision")
        if not (
            isinstance(item_id, str) and item_id.strip()
            and isinstance(channel, str) and channel.strip()
            and isinstance(account, str) and account.strip()
            and item.get("operation") == "publication.update"
            and item.get("purpose") == "CONTENT_UPDATE"
            and isinstance(res_ref, dict)
            and res_ref.get("tenant_id") == tenant_id
            and isinstance(res_ref.get("id"), str) and res_ref["id"].strip()
            and type(res_rev) is int and res_rev >= 1
        ):
            return False
        try:
            parse_managed_publication_item_id(item_id, channel=channel, account=account)
        except ValueError:
            return False
        if (channel, account) in seen_targets:
            return False
        seen_targets.add((channel, account))
        item_ids.append(item_id)
    return item_ids == sorted(set(item_ids))


class WorkbenchService:
    def __init__(
        self,
        repository: PostgresWorkbenchRepository | Any,
        connector: Connector | None = None,
        *,
        connector_resolver: Callable[[str, dict[str, Any]], Any | None] | None = None,
        store_session: Callable | None = None,
        store: Any | None = None,
        threads: Any | None = None,
    ) -> None:
        if repository is None:
            raise TypeError(
                "WorkbenchService requires an explicit repository (PostgresWorkbenchRepository in production)"
            )
        self._repo = repository
        self._connector = connector or OtaDelayedPublicationMock()
        self._connector_resolver = connector_resolver
        self._store_session = store_session if store_session is not None else (store.session if store is not None else None)
        self._store = store
        self._threads = threads

    # -- Propose a new service revision -------------------------------------
    def get_available_cases(self, tenant_id: str, actor: dict) -> list[dict]:
        if actor.get("actor_kind") != "EMPLOYEE" or not actor.get("actor_id"):
            raise PermissionError
        return self._repo.list_proposal_cases(tenant_id, actor)

    def propose_service_revision(
        self,
        tenant_id: str,
        case_id: dict,
        actor: dict,
        now: str,
        due_at: str,
        merchant_text: str,
        fields: dict,
        *, reply_binding: dict | None = None,
    ) -> dict:
        if case_id.get("tenant_id") != tenant_id:
            raise CrossTenantReferenceRejectedError(
                "case_id belongs to a different tenant than the caller (SD-W-03 cross-tenant reference rejection)"
            )
        if fields.get("content") != merchant_text:
            raise InvalidServiceRevisionFieldError(
                "fields['content'] must equal the merchant's own text verbatim; a service must never substitute a "
                "canned example or a rewritten summary (backlog ENG-06 acceptance: 模型解析出的內容可核對且不被固定範例覆蓋)"
            )
        if any(key in fields for key in ("asset_ref", "asset_waived", "rights_confirmed")):
            raise InvalidServiceRevisionFieldError(
                "asset_ref/asset_waived/rights_confirmed are supplied later via submit_missing_input, not at proposal time"
            )
        if actor.get("actor_kind") != "EMPLOYEE" or not actor.get("actor_id"):
            raise PermissionError
        try:
            deadline = _time(due_at).astimezone(timezone.utc)
        except (TypeError, ValueError, OverflowError) as exc:
            raise InvalidServiceRevisionFieldError("due_at 必須是附時區的日期時間") from exc
        if deadline <= _parse_timestamp(now):
            raise InvalidServiceRevisionFieldError("補件期限須晚於目前時間")
        self._validate_bounds(fields)
        work_id = _new_id()
        now_iso = _utc_iso(now)
        completion_conditions = [
            {
                "condition_id": f"channel_{channel.lower()}_live",
                "description": f"{channel} 讀回已核准版本並確認生效",
                "satisfied": False,
            }
            for channel in fields["channels"]
        ]
        waiting_input = {
            "missing_fields": ["asset_ref", "rights_confirmed"],
            "requested_from": actor,
            "due_at": deadline.isoformat(),
        }
        work = self._repo.create_proposal_work(
            tenant_id=tenant_id,
            work_id=work_id,
            case_id=case_id["id"],
            work_type="SERVICE_REVISION",
            objective=f"核准並發布服務改版：{fields['name']}",
            completion_contract_version="service-revision-completion-v1",
            completion_conditions=completion_conditions,
            principal=actor,
            waiting_input=waiting_input,
            draft=dict(fields),
            **({"reply_binding": reply_binding} if reply_binding is not None else {}),
            now=now_iso,
        )
        schema_validation.validate_work(work)
        return work

    # -- Provide missing material -------------------------------------------
    def submit_missing_input(
        self,
        tenant_id: str,
        work_id: str,
        now: str,
        asset_ref: str | None = None,
        asset_waived: bool = False,
        rights_confirmed: bool = False,
    ) -> dict:
        work = self._require_work(tenant_id, work_id)
        if work["status"] != "WAITING_INPUT":
            raise WorkPhaseMismatchError(f"Work is {work['status']}, not WAITING_INPUT")
        if not isinstance(asset_waived, bool) or not isinstance(rights_confirmed, bool):
            raise InvalidServiceRevisionFieldError("asset_waived and rights_confirmed must be booleans")
        if asset_ref is not None and asset_waived:
            raise InvalidServiceRevisionFieldError("asset_ref and asset_waived must not both be provided in the same call")
        if asset_ref is not None and (not isinstance(asset_ref, str) or not asset_ref.strip()):
            raise InvalidServiceRevisionFieldError("asset_ref must be a non-blank string")
        draft = self._repo.get_draft(tenant_id, work_id)
        if draft is None:
            raise WorkNotFoundError(f"no pending proposal draft for work {work_id}")
        if asset_ref is not None:
            draft["asset_ref"] = asset_ref
            draft.pop("asset_waived", None)
            draft["rights_confirmed"] = rights_confirmed
        elif asset_waived:
            draft["asset_waived"] = True
            draft.pop("asset_ref", None)
            draft["rights_confirmed"] = False
        elif rights_confirmed and draft.get("asset_ref"):
            draft["rights_confirmed"] = True
        else:
            raise InvalidServiceRevisionFieldError("provide or waive an asset, or confirm rights for an existing asset")

        still_missing = _missing_fields(draft)
        waiting_input = dict(work["waiting_input"])
        if still_missing:
            waiting_input["missing_fields"] = still_missing

        updated = self._repo.update_proposal_input(
            tenant_id=tenant_id,
            work_id=work_id,
            expected_revision=work["revision"],
            waiting_input=waiting_input,
            draft=draft,
            now=_utc_iso(now),
        )
        schema_validation.validate_work(updated)
        return updated

    # -- Turn a complete proposal into a decision card ----------------------
    def request_decision_with_nonce(
        self,
        tenant_id: str,
        work_id: str,
        now: str,
        expires_at: str,
        *,
        actor: dict | None = None,
        binding: dict | None = None,
        context=None,
    ) -> tuple[dict, dict, str | None]:
        if actor is not None and (actor.get("actor_kind") != "EMPLOYEE" or not actor.get("actor_id")):
            raise PermissionError
        try:
            expiry = _time(expires_at)
        except (TypeError, ValueError, OverflowError) as exc:
            raise InvalidServiceRevisionFieldError("expires_at 必須是附時區的日期時間") from exc
        if expiry <= _parse_timestamp(now):
            raise DecisionNotPendingError("確認期限已過")
        if binding is not None:
            if actor is None:
                raise PermissionError
            work = self._require_work(tenant_id, work_id)
            ref = (work.get("waiting_decision") or {}).get("decision_ref")
            decision_id = binding.get("decision_id")
            if (not isinstance(decision_id, str) or not decision_id
                    or work["tenant_id"] != tenant_id or work["id"] != work_id
                    or work["status"] != "WAITING_DECISION" or work["work_type"] not in _PUBLICATION_DECISIONS
                    or ref != _ref(tenant_id, decision_id)):
                raise AuthorizationStaleError("工作已不再等待這份決定")
            decision = self._pending_publication_decision(
                tenant_id, ref["id"], now, binding.get("if_match_revision"), binding.get("if_match_payload_hash")
            )
            self._check_review(work, decision, context, actor, now=now)
            if (decision["work_id"] != _ref(tenant_id, work_id)
                    or _parse_timestamp(decision["expires_at"]) != expiry):
                raise AuthorizationStaleError("工作或期限已變更")
            nonce = self._repo.reissue_decision_nonce(tenant_id, work, decision, actor)
            return work, decision, nonce
        return self._request_decision_impl(
            tenant_id, work_id, now, expires_at, issue_auth_nonce=True, actor=actor
        )

    def request_decision(self, tenant_id: str, work_id: str, now: str, expires_at: str) -> tuple[dict, dict]:
        work, decision, _ = self._request_decision_impl(
            tenant_id, work_id, now, expires_at, issue_auth_nonce=False
        )
        return work, decision

    def _request_decision_impl(
        self,
        tenant_id: str,
        work_id: str,
        now: str,
        expires_at: str,
        *,
        issue_auth_nonce: bool,
        actor: dict | None = None,
    ) -> tuple[dict, dict, str | None]:
        work = self._require_work(tenant_id, work_id)
        if work["work_type"] != "SERVICE_REVISION" or work["status"] != "WAITING_INPUT":
            raise WorkPhaseMismatchError(f"Work is {work['status']}, not WAITING_INPUT")
        draft = self._repo.get_draft(tenant_id, work_id)
        if draft is None:
            raise WorkNotFoundError(f"no pending proposal draft for work {work_id}")
        missing = _missing_fields(draft)
        if missing:
            raise MissingRequiredInputError(f"still missing: {missing}")
        schema_validation.validate_service_revision(draft)

        now_iso = _utc_iso(now)
        expires_iso = _utc_iso(expires_at)
        case = self._repo.get_case(tenant_id, work["case_id"]["id"])
        owner_revision = case["owner_revision"] if case is not None else 0
        account_id = getattr(self._connector, "_account_id", "mock-ota-account")
        root_business_key = f"publication.batch:{work_id}"

        manifest_items = sorted(
            [
                {
                    "item_id": f"publish:{channel.lower()}",
                    "operation": "publication.update",
                    "resource_ref": _ref(tenant_id, work_id),
                    "resource_revision": 1,
                    "channel": channel,
                    "account": account_id,
                    "purpose": "SERVICE_REVISION_PUBLICATION",
                    "expires_at": expires_iso,
                    "amount": dict(draft["price"]),
                }
                for channel in draft["channels"]
            ],
            key=lambda item: item["item_id"],
        )
        display_payload = dict(draft)
        display_payload.update({
            "schema_version": "1.0",
            "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
            "tenant_id": tenant_id,
            "purpose": "SERVICE_REVISION_PUBLICATION",
            "target_type": "SERVICE_VERSION",
            "target_id": _ref(tenant_id, work_id),
            "target_revision": work["revision"],
            "work_id": _ref(tenant_id, work_id),
            "work_revision": work["revision"] + 2,
            "owner_revision": owner_revision,
            "root_business_key": root_business_key,
            "operation": "publication.update",
            "service_or_policy_version": "service-revision-publication-v1",
            "expires_at": expires_iso,
            "data_purpose": "publish merchant service revision to approved channels",
            "manifest_items": manifest_items,
            "customer_impact": f"發布服務改版「{draft['name']}」至 {'、'.join(draft['channels'])}",
            "required_consent_refs": [],
            "approval_option_id": "approve",
        })

        decision = {
            "tenant_id": tenant_id,
            "id": _new_id(),
            "work_id": _ref(tenant_id, work_id),
            "decision_type": "SERVICE_REVISION_APPROVAL",
            "revision": 1,
            "status": "PENDING",
            "options": [
                {"option_id": "approve", "description": f"核准並發布至 {'、'.join(draft['channels'])}"},
                {"option_id": "defer", "description": "先不核准，維持原服務"},
            ],
            "display_payload": display_payload,
            "payload_hash": canonical_json.payload_hash(display_payload),
            "canonicalization_version": canonical_json.CANONICALIZATION_VERSION,
            "target_revision": work["revision"],
            "expires_at": expires_iso,
            "requested_role": "EMPLOYEE",
            "created_at": now_iso,
        }
        schema_validation.validate_decision_request(decision)
        updated_work, created_decision, nonce_id = self._repo.create_decision_card(
            tenant_id=tenant_id,
            work_id=work_id,
            expected_work_revision=work["revision"],
            decision=decision,
            now=now_iso,
            issue_auth_nonce=issue_auth_nonce,
            actor=actor,
        )
        schema_validation.validate_work(updated_work)
        schema_validation.validate_decision_request(created_decision)
        return updated_work, created_decision, nonce_id

    def _can_review_improvement(self, work: dict, context, *, now: str | None = None) -> bool:
        store_session = self._store_session or getattr(self._store, "session", None)
        if (context is None or not store_session or context.subject_kind != "MERCHANT_USER"
                or context.tenant_id != work["tenant_id"] or not context.session_id
                or "journeys:offline" in context.capabilities
                or (context.actor or {}).get("actor_kind") != "EMPLOYEE"
                or not (context.actor or {}).get("actor_id")
                or not {"workbench:read", "workbench:write"} <= context.capabilities):
            return False
        if context.expires_at is not None and now is not None:
            try:
                if _time(context.expires_at) <= _parse_timestamp(now):
                    return False
            except (AttributeError, TypeError, ValueError):
                return False
        try:
            with store_session(context) as (session, scope), session.command(scope) as command:
                if (command.role != "MANAGER"
                        or command.actor != context.actor["actor_id"]
                        or getattr(command, "tenant", context.tenant_id) != work["tenant_id"]):
                    return False
                conn = getattr(command, "conn", None)
                if context.expires_at is not None:
                    if conn is None and now is None:
                        return False
                    if conn is not None:
                        try:
                            if _time(context.expires_at) <= conn.execute("SELECT clock_timestamp()").fetchone()[0]:
                                return False
                        except (AttributeError, TypeError, ValueError):
                            return False
                return True
        except PermissionError:
            return False

    def _check_review(self, work: dict, decision: dict, context, actor: dict | None, *, now: str | None = None) -> None:
        if (decision["decision_type"] != _PUBLICATION_DECISIONS.get(work["work_type"])
                or decision["work_id"] != _ref(work["tenant_id"], work["id"])):
            raise AuthorizationStaleError("決定不適用此工作")
        if work["work_type"] == "IMPROVEMENT" and (
                not self._can_review_improvement(work, context, now=now) or actor != context.actor):
            raise PermissionError

    def _pending_publication_decision(self, tenant_id, decision_id, now, revision, digest):
        decision = self._repo.get_decision(tenant_id, decision_id)
        if decision is None:
            raise WorkNotFoundError(f"no decision {decision_id}")
        if decision["status"] != "PENDING" or _parse_timestamp(now) >= _parse_timestamp(decision["expires_at"]):
            raise DecisionNotPendingError("這份決定已過期或處理完畢")
        payload = decision.get("display_payload") or {}
        kind = decision["decision_type"]
        if kind == "IMPROVEMENT_COMMERCIAL_DECISION":
            if not _managed_improvement(decision):
                raise AuthorizationStaleError("此改善決定不屬於受管的服務內容更新")
        elif kind != "SERVICE_REVISION_APPROVAL" or payload.get("target_id") != decision["work_id"]:
            raise AuthorizationStaleError("此決定不適用工作台發布")
        if (type(revision) is not int or revision != decision["revision"] or digest != decision["payload_hash"]
                or decision["tenant_id"] != tenant_id or decision["id"] != decision_id
                or decision["requested_role"] != "EMPLOYEE"
                or decision["work_id"].get("tenant_id") != tenant_id or payload.get("work_id") != decision["work_id"]
                or payload.get("tenant_id") != tenant_id
                or payload.get("target_revision") != decision["target_revision"]
                or not payload.get("expires_at")
                or _parse_timestamp(payload["expires_at"]) != _parse_timestamp(decision["expires_at"])
                or canonical_json.payload_hash(payload) != digest):
            raise AuthorizationStaleError("決定內容或版本已變更，請重新核對")
        return decision

    # -- Merchant decides ---------------------------------------------------
    def submit_decision(
        self,
        tenant_id: str,
        decision_id: str,
        now: str,
        selected_option_id: str,
        if_match_revision: int,
        if_match_payload_hash: str,
        *,
        approved_by: dict[str, Any] | None = None,
        verified_actor_ref: str | None = None,
        nonce_id: str | None = None,
        idempotency_key: str | None = None,
        context=None,
    ) -> dict:
        if (approved_by is not None or nonce_id is not None) and (
                not nonce_id or not approved_by
                or approved_by.get("actor_kind") != "EMPLOYEE" or not approved_by.get("actor_id")):
            raise unverified_approval_rejected("請由已登入的商家員工重新核對決定")
        decision = self._pending_publication_decision(
            tenant_id, decision_id, now, if_match_revision, if_match_payload_hash
        )
        option_ids = {option["option_id"] for option in decision["options"]}
        if selected_option_id not in option_ids:
            raise DecisionOptionUnknownError(selected_option_id)

        work = self._require_work(tenant_id, decision["work_id"]["id"])
        if (work["status"] != "WAITING_DECISION" or work["work_type"] not in _PUBLICATION_DECISIONS
                or (work.get("waiting_decision") or {}).get("decision_ref") != _ref(tenant_id, decision_id)):
            raise WorkPhaseMismatchError(f"Work is {work['status']}, not WAITING_DECISION")
        self._check_review(work, decision, context, approved_by, now=now)
        if work["work_type"] == "IMPROVEMENT" and (
                not nonce_id or not idempotency_key
                or (selected_option_id == "approve" and not verified_actor_ref)):
            raise unverified_approval_rejected("改善核准須經本人確認並指定原操作識別")

        now_iso = _utc_iso(now)
        if selected_option_id == "approve":
            display_payload = decision["display_payload"]
            group_task_id = _new_id()
            owner_revision = display_payload.get("owner_revision", 0)
            root_business_key = display_payload.get("root_business_key") or f"publication.batch:{work['id']}"
            group_task = {
                "tenant_id": tenant_id,
                "id": group_task_id,
                "work_id": _ref(tenant_id, work["id"]),
                "kind": "GROUP",
                "operation": "publication.update",
                "business_key": root_business_key,
                "request_hash": canonical_json.payload_hash(display_payload),
                "request_snapshot": dict(display_payload),
                "status": "EXECUTING",
                "revision": 1,
                "owner_revision": owner_revision,
                "postcondition_version": "service-revision-publication-v1",
                "postcondition": {"all_channels_done": True},
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            schema_validation.validate_execution_task(group_task)

            is_improvement = work["work_type"] == "IMPROVEMENT"
            child_tasks = []
            for item in display_payload["manifest_items"]:
                channel = item["channel"]
                child_postcondition: dict[str, Any] = {
                    "channel_live_with_evidence": True,
                    "channel": channel,
                }
                if is_improvement:
                    child_postcondition["item_id"] = item["item_id"]
                    child_business_key = f"{root_business_key}:{item['item_id']}"
                else:
                    child_business_key = f"publication.update:{work['id']}:{channel.lower()}"
                if item.get("listing_id") is not None:
                    child_postcondition["listing_id"] = item["listing_id"]
                child = {
                    "tenant_id": tenant_id,
                    "id": _new_id(),
                    "work_id": _ref(tenant_id, work["id"]),
                    "kind": "ACTION",
                    "parent_task_id": _ref(tenant_id, group_task_id),
                    "operation": item["operation"],
                    "business_key": child_business_key,
                    "request_hash": canonical_json.payload_hash(item),
                    "request_snapshot": dict(item),
                    "status": "NEW",
                    "revision": 1,
                    "owner_revision": owner_revision,
                    "postcondition_version": "service-revision-publication-v1",
                    "postcondition": child_postcondition,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                }
                if is_improvement and item.get("expires_at"):
                    child["deadline"] = _utc_iso(item["expires_at"])
                schema_validation.validate_execution_task(child)
                child_tasks.append(child)

            updated_work = self._repo.approve_decision_and_start_execution(
                tenant_id=tenant_id,
                work_id=work["id"],
                expected_work_revision=work["revision"],
                decision=decision,
                selected_option_id=selected_option_id,
                group_task=group_task,
                child_tasks=child_tasks,
                now=now_iso,
                approved_by=approved_by,
                verified_actor_ref=verified_actor_ref,
                nonce_id=nonce_id,
                idempotency_key=idempotency_key,
            )
            schema_validation.validate_work(updated_work)
            return updated_work

        reject_reason = (
            "merchant deferred the proposed improvement"
            if work["work_type"] == "IMPROVEMENT"
            else "merchant did not approve the proposed service revision"
        )
        updated_work = self._repo.reject_decision_and_cancel(
            tenant_id=tenant_id,
            work_id=work["id"],
            expected_work_revision=work["revision"],
            decision_id=decision_id,
            reviewed_revision=decision["revision"],
            selected_option_id=selected_option_id,
            now=now_iso,
            rejected_by=approved_by,
            nonce_id=nonce_id,
            reason=reject_reason,
            idempotency_key=idempotency_key,
        )
        schema_validation.validate_work(updated_work)
        return updated_work

    # -- Unified durable worker execution -----------------------------------
    def run_worker_tick(
        self,
        tenant_id: str,
        work_id: str,
        now: str,
        *,
        holder: str = "workbench-worker",
        lease_seconds: float = 30.0,
    ) -> dict:
        worker = ExecutionWorker(
            self._repo.as_execution_storage(),
            self._connector,
            lease_seconds=lease_seconds,
            connector_resolver=self._connector_resolver,
        )
        work = worker.tick_work(tenant_id, work_id, holder=holder, now=_utc_iso(now))
        return self._repo.get_work(tenant_id, work_id) or work

    def stop_work(self, tenant_id: str, work_id: str, *, reason: str, now: str, actor=None) -> dict:
        self._require_work(tenant_id, work_id)
        if not isinstance(reason, str) or not reason.strip():
            raise MissingRequiredInputError("需要停止工作的原因")
        return self._repo.stop_work(tenant_id, work_id, reason=reason, now=_utc_iso(now), actor=actor)

    def _schedule_access(self, ctx, context, work_id):
        """工作追蹤才可見原週期。線上員工另取得人工回報權才能寫入。"""
        from db.repository import conversation_repository

        threads = self._threads if self._threads is not None else getattr(self._store, "threads", None)
        if (not threads or not context.session_id or "journeys:offline" in context.capabilities
                or context.actor["actor_kind"] != "EMPLOYEE" or ctx.role not in ("MANAGER", "OPERATOR")
                or conversation_repository.scope(ctx.conn) != (ctx.tenant, threads.environment)):
            return None, False
        if context.expires_at is not None:
            try:
                if _time(context.expires_at) <= ctx.conn.execute("SELECT clock_timestamp()").fetchone()[0]:
                    return None, False
            except (AttributeError, TypeError, ValueError):
                return None, False
        try:
            if threads.authorize(ctx.conn, context, work_id, "work.trace") is not True:
                return None, False
        except PermissionError:
            return None, False
        reporting = getattr(self._store, "reporting", {}) or {}
        report = reporting.get(ctx.tenant)
        zone = report.timezone if report else "UTC"
        try:
            allowed = ("workbench:write" in context.capabilities
                       and threads.authorize(ctx.conn, context, work_id, "publication.report_manual") is True)
        except PermissionError:
            allowed = False
        return zone, allowed

    @staticmethod
    def _publication_manual_handoff(ctx, task, row, control_state, state, now):
        """沿用 services/publication/schedule.py 既有 detail()，不修改 publication 模組。"""
        from services.publication import schedule
        from services.publication.channel_handoff import READ_ONLY

        plan = task["request_snapshot"]
        unsent = state == "SCHEDULED" and task["status"] in ("NEW", "READY")
        done = state == "DONE" and task["status"] == "DONE"
        if (row["status"] != "BLOCKED" or row.get("failure_reason") != READ_ONLY or plan["mode"] != "UPDATE"
                or control_state != "ACTIVE" or not (unsent or done) or task["lease_holder"]
                or not _parse_timestamp(plan["due_at"]) <= now < _parse_timestamp(plan["expires_at"])):
            return None
        current = ctx.conn.execute(
            """SELECT c.current_owner FROM work w JOIN case_record c
               ON (c.tenant_id,c.id)=(w.tenant_id,w.case_id)
               WHERE w.tenant_id=%s AND w.id=%s AND c.owner_revision=%s AND c.status='OPEN'
                 AND w.status NOT IN ('CANCELLED','FAILED','COMPLETED') FOR SHARE OF w,c""",
            (ctx.tenant, task["work_id"], task["owner_revision"]),
        ).fetchone()
        if not current or (current[0].get("actor_kind") not in ("AI_AGENT", "SYSTEM")
                           and current[0] != {"actor_kind": "EMPLOYEE", "actor_id": ctx.actor}):
            return None
        view = schedule.detail(ctx, task["id"])
        status = view["state"]
        if status in ("SOURCE_REQUIRED", "RESTRICTED"):
            return {"state": status}
        if (status not in ("MANUAL_REQUIRED", "AWAITING_VERIFICATION", "VERIFIED", "DIFFERENT")
                or not view.get("target") or view.get("source") != plan["external_ref"]
                or (status == "MANUAL_REQUIRED" and (not unsent or not view.get("copy")))):
            return None
        version = canonical_json.payload_hash(
            [ctx.tenant, ctx.actor, task["work_id"], task["id"], task["request_hash"],
             task["owner_revision"], task["revision"]]
        )
        return {**{key: view[key] for key in ("state", "source", "verification", "target_version", "target",
                 "service_id", "connector_account_id", "environment", "report", "readback")},
                "version": version, "expires_at": plan["expires_at"]}

    @classmethod
    def _publication_rule(cls, ctx, task, row, control_state, due, now, tz_name, reconcile):
        """原工作只讀已批准週期與最近一次核對。渠道內容、錯誤原文和識別憑證留在原服務。"""
        from db.repository import work_repository as works
        from services.publication import schedule
        from services.publication.channel_handoff import READ_ONLY
        from services.publication.plan import next_action

        plan = task["request_snapshot"]
        source = None
        try:
            schedule.PublicationService(ctx)._check_dispatch(ctx.conn, ctx.tenant, row, now.isoformat())
            raw_source = plan.get("source") or {}
            source_id = raw_source.get("source_id") or raw_source.get("id")
            revision = raw_source.get("revision")
            if isinstance(source_id, str) and source_id and type(revision) is int and revision > 0:
                source = {"id": source_id, "revision": revision}
        except schedule.PublicationError:
            pass
        action = next_action(
            row, plan["mode"], control_state, max(now, due), due,
            _parse_timestamp(plan["expires_at"]), task["status"] == "READY",
        )
        if action == "HANDOFF":
            action = "CHECK" if row.get("failure_reason") == READ_ONLY else "DISPATCH"
        if action == "WAIT" or (action != "RECONCILE" and (not source or reconcile)):
            action = None
        events = works.list_work_events(
            ctx.conn, tenant_id=ctx.tenant, work_id=task["work_id"], event_type="publication.result"
        )
        last = None
        for result in reversed(events):
            if result["correlation_id"] != task["id"]:
                continue
            payload = result["payload"]
            if payload.get("action") not in ("CHECK", "DISPATCH", "RECONCILE"):
                break
            outcome = payload.get("check") or payload.get("status")
            if payload.get("guard_rejected") or not payload.get("attempt"):
                outcome = "BLOCKED"
            if outcome in ("LIVE", "MATCH", "DIFFERENT", "UNVERIFIED", "BLOCKED", "PENDING", "UNKNOWN", "FAILED"):
                occ = result["occurred_at"]
                last = dict(
                    action=payload["action"],
                    outcome=outcome,
                    at=occ.isoformat() if isinstance(occ, datetime) else str(occ),
                )
            break
        return dict(
            mode=plan["mode"], interval_seconds=plan["interval_seconds"], timezone=tz_name,
            notify=plan["notify"], expires_at=plan["expires_at"], source=source,
            target_version=row["desired_version"], next_action=action,
            next_at=due.isoformat() if action else None, last_result=last,
        )

    @classmethod
    def _publication_workbench_state(cls, ctx, work_id, task_id, *, writable, can_report=False, tz_name=None):
        """在 workbench 層投影既有 publication/schedule.py 狀態，不改動 PR #568 範圍。"""
        from db.repository import work_repository as works
        from services.publication import schedule

        try:
            task, row, previous, state, due, now = schedule.load(ctx, task_id)
        except (KeyError, ValueError, TypeError) as exc:
            raise schedule.PublicationError("SCHEDULE_CONFLICT") from exc
        if task["work_id"] != work_id or task["kind"] != "ACTION" or task["id"] != task_id:
            raise schedule.PublicationError("SCHEDULE_CONFLICT")
        controls = works.list_work_events(
            ctx.conn, tenant_id=ctx.tenant, work_id=work_id, event_type="publication.control"
        )
        last = next((e for e in reversed(controls) if e["correlation_id"] == task_id), None)
        if not last or previous not in ("ACTIVE", "PAUSED", "STOPPED"):
            raise schedule.PublicationError("SCHEDULE_CONFLICT")
        expired = now >= _parse_timestamp(task["request_snapshot"]["expires_at"])
        actions = []
        if writable and ctx.role == "MANAGER" and previous != "STOPPED":
            if not expired:
                actions.append("PAUSED" if previous == "ACTIVE" else "ACTIVE")
            actions.append("STOPPED")
        result = dict(
            control=previous, sequence=last["sequence"], schedule_state=state, due_at=due.isoformat(),
            reconcile=row["status"] in ("DISPATCHING", "UNKNOWN", "PENDING") or task["status"] in policy.SENT_OPEN,
            available_actions=actions,
        )
        if tz_name:
            result["rule"] = cls._publication_rule(ctx, task, row, previous, due, now, tz_name, result["reconcile"])
        if writable and can_report and not result["reconcile"]:
            manual = cls._publication_manual_handoff(ctx, task, row, previous, state, now)
            if manual:
                result["manual"] = manual
                if manual["state"] == "MANUAL_REQUIRED":
                    actions.append("REPORT_MANUAL")
        return result

    def control_schedule(
        self,
        context,
        work_id,
        task_id,
        command,
        expected_control,
        expected_sequence,
        *,
        evidence_ref=None,
        if_match_version=None,
    ):
        from services.publication import schedule

        reporting = command == "REPORT_MANUAL"
        roles = ("MANAGER", "OPERATOR") if reporting else ("MANAGER",)
        if (context.subject_kind != "MERCHANT_USER" or context.actor["actor_kind"] != "EMPLOYEE"
                or not {"workbench:read", "workbench:write"} <= context.capabilities
                or self._repo.work_control_role(context.tenant_id, context.actor) not in roles):
            raise PermissionError
        store_session = self._store_session or getattr(self._store, "session", None)
        if not store_session:
            raise MissingRequiredInputError("未組裝排程服務")
        with store_session(context) as (session, scope), session.command(scope) as ctx:
            ctx.require(*roles)
            if ctx.tenant != context.tenant_id or ctx.actor != context.actor["actor_id"]:
                raise PermissionError
            zone, can_report = self._schedule_access(ctx, context, work_id)
            if reporting and not can_report:
                raise PermissionError
            try:
                current = self._publication_workbench_state(
                    ctx, work_id, task_id, writable=True, can_report=reporting
                )
                if (current["control"] != expected_control or current["sequence"] != expected_sequence
                        or command not in current["available_actions"]):
                    raise VersionConflictError("排程已改變，請重新讀取")
                if reporting:
                    zone, can_report = self._schedule_access(ctx, context, work_id)
                    if not can_report:
                        raise PermissionError
                    if current["manual"]["version"] != if_match_version:
                        raise VersionConflictError("原渠道內容已變更，請重新讀取")
                    schedule.report_manual(ctx, task_id, evidence_ref)
                else:
                    schedule.control(ctx, task_id, command)
                return dict(
                    task_id=task_id,
                    schedule=self._publication_workbench_state(
                        ctx, work_id, task_id, writable=True, can_report=can_report, tz_name=zone
                    ),
                )
            except schedule.PublicationError as exc:
                raise VersionConflictError("找不到可操作的發布排程，請重新讀取") from exc

    def take_over(
        self,
        tenant_id: str,
        *,
        case_id: str,
        work_id: str,
        new_owner: dict[str, Any],
        reason: str,
        now: str,
        at_takeover_snapshot: dict[str, Any] | None = None,
        expected_thread: dict[str, Any] | None = None,
        expected_attempt: dict[str, Any] | None = None,
        expected_epoch: int | None = None,
    ) -> dict:
        self._require_work(tenant_id, work_id)
        return self._repo.take_over(
            tenant_id,
            case_id=case_id,
            work_id=work_id,
            new_owner=new_owner,
            reason=reason,
            now=_utc_iso(now),
            at_takeover_snapshot=at_takeover_snapshot,
            expected_thread=expected_thread,
            expected_attempt=expected_attempt,
            expected_epoch=expected_epoch,
        )

    def assert_ai_reply_allowed(self, tenant_id: str, *, case_id: str, request_owner_revision: int) -> bool:
        return self._repo.assert_ai_reply_allowed(
            tenant_id, case_id=case_id, request_owner_revision=request_owner_revision
        )

    def return_to_ai(
        self,
        tenant_id: str,
        *,
        case_id: str,
        work_id: str,
        ai_owner: dict[str, Any],
        source_reader: Callable[[], dict[str, Any]],
        ai_proposal: dict[str, Any],
        now: str,
        expected_thread: dict[str, Any] | None = None,
        expected_attempt: dict[str, Any] | None = None,
        expected_epoch: int | None = None,
    ) -> dict:
        self._require_work(tenant_id, work_id)
        return self._repo.return_to_ai(
            tenant_id,
            case_id=case_id,
            work_id=work_id,
            ai_owner=ai_owner,
            source_reader=source_reader,
            ai_proposal=ai_proposal,
            now=_utc_iso(now),
            expected_thread=expected_thread,
            expected_attempt=expected_attempt,
            expected_epoch=expected_epoch,
        )

    def process_inbound_event(self, **kwargs) -> dict:
        return self._repo.process_inbound_event(**kwargs)

    def check_overdue_deadlines(
        self, tenant_id: str, *, now: str, owner: dict[str, Any], escalation_due_at: str | None = None
    ) -> list[dict[str, Any]]:
        return self._repo.check_overdue_deadlines(
            tenant_id, now=_utc_iso(now), owner=owner,
            escalation_due_at=_utc_iso(escalation_due_at) if escalation_due_at else None,
        )

    # -- Test/demo-only helper, never a production merchant endpoint --------
    def simulate_channel_review_result(self, tenant_id: str, work_id: str, channel: str, outcome: str) -> None:
        business_key = f"publication.update:{work_id}:{channel.lower()}"
        self._connector.advance_review(tenant_id, business_key, outcome)

    # -- Merchant-safe reads ------------------------------------------------
    def _work_summary(self, tenant_id: str, work: dict, *, context=None) -> dict:
        if work["tenant_id"] != tenant_id or work["case_id"]["tenant_id"] != tenant_id:
            raise WorkNotFoundError("找不到工作")
        entry = {
            "work_id": work["id"],
            "work_type": work["work_type"],
            "case_id": work["case_id"]["id"],
            "objective": work["objective"],
            "status": work["status"],
        }
        for key in ("revision", "updated_at"):
            if key in work:
                entry[key] = work[key]
        if work["status"] == "WAITING_DECISION" and work["work_type"] in _PUBLICATION_DECISIONS:
            if work["work_type"] == "IMPROVEMENT" and not self._can_review_improvement(work, context):
                return entry
            ref = (work.get("waiting_decision") or {}).get("decision_ref")
            if not ref:
                return entry
            if ref["tenant_id"] != tenant_id:
                raise WorkNotFoundError("找不到工作")
            decision = self._repo.get_decision(tenant_id, ref["id"])
            if (decision and decision["tenant_id"] == tenant_id and decision["id"] == ref["id"]
                    and decision["work_id"] == _ref(tenant_id, work["id"]) and decision["status"] == "PENDING"
                    and decision["decision_type"] == _PUBLICATION_DECISIONS[work["work_type"]]):
                if work["work_type"] == "IMPROVEMENT":
                    if not _managed_improvement(decision):
                        return entry
                    entry["can_review_improvement"] = True
                entry["decision_card"] = {
                    "decision_id": decision["id"],
                    "decision_type": decision["decision_type"],
                    "status": decision["status"],
                    "revision": decision["revision"],
                    "payload_hash": decision["payload_hash"],
                    "options": decision["options"],
                    "display_payload": decision["display_payload"],
                    "expires_at": decision["expires_at"],
                }
        return entry

    def _controls(self, work, tasks, context):
        tenant, work_id = work["tenant_id"], work["id"]
        stopped = bool(self._repo.list_work_events(tenant, work_id, event_type="work.stop_requested"))
        pending = list(policy.plan_stop(tasks).reconcile)
        publications = {
            task["id"]: dict(
                task_id=task["id"],
                channel=_publication_channel(work, task),
                status=task["status"],
                operation=task["operation"],
            )
            for task in tasks
            if task["kind"] == "ACTION" and task["operation"] in {"publication.update", "publication.read"}
        }
        scheduled = [
            task["id"] for task in tasks
            if task["id"] in publications and "publication_id" in task["request_snapshot"]
        ]
        actions = []
        if context is not None:
            if (context.tenant_id != tenant or context.subject_kind != "MERCHANT_USER"
                    or "workbench:read" not in context.capabilities):
                raise PermissionError
            writable = "workbench:write" in context.capabilities
            role = self._repo.work_control_role(tenant, context.actor)
            if (writable and not stopped and work["status"] not in {"COMPLETED", "FAILED", "CANCELLED"}
                    and can_stop(role, context.actor, work["principal"], bool(scheduled))):
                actions.append("stop")
            store_session = self._store_session or getattr(self._store, "session", None)
            if scheduled and store_session and role in {"OPERATOR", "MANAGER"}:
                from services.publication import schedule

                with store_session(context) as (session, scope), session.command(scope) as ctx:
                    if ctx.tenant != tenant or ctx.actor != context.actor["actor_id"]:
                        raise PermissionError
                    zone, can_report = self._schedule_access(ctx, context, work_id)
                    for task_id in scheduled:
                        try:
                            state = self._publication_workbench_state(
                                ctx, work_id, task_id, writable=writable, can_report=can_report, tz_name=zone
                            )
                        except schedule.PublicationError:
                            # 原任務仍可追蹤，缺少核准發布單或正式排程時不提供控制。
                            continue
                        publications[task_id]["schedule"] = state
                        if state["reconcile"] and task_id not in pending:
                            pending.append(task_id)
        return dict(
            publication_tasks=list(publications.values()),
            available_actions=actions,
            stop_requested=stopped,
            reconcile=pending,
        )

    def get_work_status(self, tenant_id: str, work_id: str, *, context=None, read_trace: Callable | None = None) -> dict:
        work = self._repo.get_work_row(tenant_id, work_id)
        if not work or work["tenant_id"] != tenant_id or work["case_id"]["tenant_id"] != tenant_id or work["id"] != work_id:
            raise WorkNotFoundError("查無工作")
        if read_trace is not None and work["work_type"] != "SERVICE_REVISION":
            # 受管案件先驗 work.trace。拒絕時不讀任務、事件、排程、執行嘗試或證據。
            view = read_trace(context, work_id)
            if view["work_id"] != work_id or view.get("tenant_id", tenant_id) != tenant_id:
                raise PermissionError
            tasks = self._repo.list_tasks_for_work(tenant_id, work_id)
            result = dict(view, status=view["work_status"], **self._controls(work, tasks, context))
            if work["work_type"] == "IMPROVEMENT" and work["status"] == "WAITING_DECISION":
                summary = self._work_summary(tenant_id, work, context=context)
                if summary.get("can_review_improvement"):
                    result.update(
                        can_review_improvement=True,
                        decision_card=summary["decision_card"],
                        waiting_decision=work.get("waiting_decision"),
                    )
            return result
        tasks = self._repo.list_tasks_for_work(tenant_id, work_id)
        channels: dict[str, str] = {}
        for task in tasks:
            if task["kind"] != "ACTION" or task["operation"] != "publication.update":
                continue
            channel = _publication_channel(work, task)
            if channel is None:
                continue
            state = _CHANNEL_DISPLAY_STATE[task["status"]]
            prev = channels.get(channel)
            if prev is None or _CHANNEL_STATE_PRIORITY[state] > _CHANNEL_STATE_PRIORITY[prev]:
                channels[channel] = state
        waiting_input = work.get("waiting_input")
        if work["work_type"] == "SERVICE_REVISION" and work["status"] == "WAITING_INPUT" and waiting_input is not None:
            draft = self._repo.get_draft(tenant_id, work_id)
            if draft is not None:
                waiting_input = {**waiting_input, "missing_fields": _missing_fields(draft)}
                if waiting_input["missing_fields"] == ["rights_confirmed"]:
                    waiting_input["asset_ref"] = draft["asset_ref"]
        return {
            **self._work_summary(tenant_id, work, context=context),
            **self._controls(work, tasks, context),
            "completion_conditions": [item["description"] for item in work.get("completion_conditions", [])
                                      if item.get("description")],
            "channels": channels,
            "waiting_input": waiting_input,
            "waiting_decision": work.get("waiting_decision"),
            "waiting_external": work.get("waiting_external"),
            "partial_summary": work.get("partial_summary"),
            "failure": work.get("failure"),
            "cancellation": work.get("cancellation"),
            "completion_record": work.get("completion_record"),
            # 人工回報只在授權分項揭露，不能作為整件工作完成證據。
            "completion_evidence": [
                e for e in self._repo.list_evidence_for_work(tenant_id, work_id)
                if e["evidence_type"] != "CHANNEL_PUBLICATION_MANUAL_REPORT"
            ],
            "attempts": self._repo.list_attempts_for_work(tenant_id, work_id),
            "escalations": self._repo.list_escalations_for_work(tenant_id, work_id),
        }

    def get_home_view(self, tenant_id: str, *, permitted: Callable[[dict], bool] | None = None, context=None) -> list[dict]:
        items = []
        for work in self._repo.list_works(tenant_id):
            if permitted and not permitted({"work_id": work["id"], "work_type": work["work_type"]}):
                continue
            entry = self._work_summary(tenant_id, work, context=context)
            if work["status"] == "WAITING_INPUT":
                if (work.get("waiting_input") or {}).get("due_at"):
                    entry["input_due_at"] = work["waiting_input"]["due_at"]
                if work["work_type"] == "SERVICE_REVISION":
                    entry["missing_fields"] = _missing_fields(self._repo.get_draft(tenant_id, work["id"]))
                elif (work.get("waiting_input") or {}).get("missing_fields"):
                    entry["missing_fields"] = work["waiting_input"]["missing_fields"]
            elif work["status"] != "WAITING_DECISION":
                entry["work_status"] = self.get_work_status(tenant_id, work["id"])
            items.append(entry)
        return items

    # -- internals ----------------------------------------------------------
    def _require_work(self, tenant_id: str, work_id: str) -> dict:
        work = self._repo.get_work(tenant_id, work_id)
        if work is None:
            raise WorkNotFoundError("查無工作")
        return work

    def _validate_bounds(self, fields: dict) -> None:
        probe = dict(fields)
        probe.pop("asset_ref", None)
        probe["asset_waived"] = True
        probe["rights_confirmed"] = True
        try:
            schema_validation.validate_service_revision(probe)
        except Exception as exc:
            raise InvalidServiceRevisionFieldError(str(getattr(exc, "message", exc))) from exc
        price = fields.get("price") or {}
        try:
            positive_price = int(price.get("amount_minor_units", "0")) >= 1
        except ValueError:
            positive_price = False
        if not positive_price:
            raise InvalidServiceRevisionFieldError("price.amount_minor_units must be at least 1 minor unit")
