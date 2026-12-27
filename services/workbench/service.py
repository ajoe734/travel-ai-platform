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
from services.execution.worker import ExecutionWorker

from . import schema_validation
from .errors import (
    AuthorizationStaleError,
    CrossTenantReferenceRejectedError,
    DecisionNotPendingError,
    DecisionOptionUnknownError,
    InvalidServiceRevisionFieldError,
    MissingRequiredInputError,
    WorkNotFoundError,
    WorkPhaseMismatchError,
)
from .repository import PostgresWorkbenchRepository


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


class WorkbenchService:
    def __init__(
        self,
        repository: PostgresWorkbenchRepository | Any,
        connector: Connector | None = None,
    ) -> None:
        if repository is None:
            raise TypeError(
                "WorkbenchService requires an explicit repository (PostgresWorkbenchRepository in production)"
            )
        self._repo = repository
        self._connector = connector or OtaDelayedPublicationMock()

    # -- Propose a new service revision -------------------------------------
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
        self._validate_bounds(fields)
        work_id = _new_id()
        now_iso = _utc_iso(now)
        due_iso = _utc_iso(due_at)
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
            "due_at": due_iso,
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
    ) -> tuple[dict, dict, str | None]:
        return self._request_decision_impl(
            tenant_id, work_id, now, expires_at, issue_auth_nonce=True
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
    ) -> tuple[dict, dict, str | None]:
        work = self._require_work(tenant_id, work_id)
        if work["status"] != "WAITING_INPUT":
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
        )
        schema_validation.validate_work(updated_work)
        schema_validation.validate_decision_request(created_decision)
        return updated_work, created_decision, nonce_id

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
    ) -> dict:
        decision = self._repo.get_decision(tenant_id, decision_id)
        if decision is None:
            raise WorkNotFoundError(f"no decision {decision_id}")
        if decision["status"] != "PENDING":
            raise DecisionNotPendingError(f"decision is {decision['status']}")
        if _parse_timestamp(now) >= _parse_timestamp(decision["expires_at"]):
            raise DecisionNotPendingError(f"decision expired at {decision['expires_at']}")
        if decision["revision"] != if_match_revision or decision["payload_hash"] != if_match_payload_hash:
            raise AuthorizationStaleError(
                "decision content changed since it was shown to the merchant; re-fetch the current card before deciding again"
            )
        option_ids = {option["option_id"] for option in decision["options"]}
        if selected_option_id not in option_ids:
            raise DecisionOptionUnknownError(selected_option_id)

        work = self._require_work(tenant_id, decision["work_id"]["id"])
        if work["status"] != "WAITING_DECISION":
            raise WorkPhaseMismatchError(f"Work is {work['status']}, not WAITING_DECISION")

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

            child_tasks = []
            for item in display_payload["manifest_items"]:
                channel = item["channel"]
                child_postcondition: dict[str, Any] = {
                    "channel_live_with_evidence": True,
                    "channel": channel,
                }
                if item.get("listing_id") is not None:
                    child_postcondition["listing_id"] = item["listing_id"]
                child = {
                    "tenant_id": tenant_id,
                    "id": _new_id(),
                    "work_id": _ref(tenant_id, work["id"]),
                    "kind": "ACTION",
                    "parent_task_id": _ref(tenant_id, group_task_id),
                    "operation": item["operation"],
                    "business_key": f"publication.update:{work['id']}:{channel.lower()}",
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

        updated_work = self._repo.reject_decision_and_cancel(
            tenant_id=tenant_id,
            work_id=work["id"],
            expected_work_revision=work["revision"],
            decision_id=decision_id,
            reviewed_revision=decision["revision"],
            selected_option_id=selected_option_id,
            now=now_iso,
            rejected_by=approved_by,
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
        )
        work = worker.tick_work(tenant_id, work_id, holder=holder, now=_utc_iso(now))
        return self._repo.get_work(tenant_id, work_id) or work

    def stop_work(self, tenant_id: str, work_id: str, *, reason: str, now: str) -> dict:
        self._require_work(tenant_id, work_id)
        return self._repo.stop_work(tenant_id, work_id, reason=reason, now=_utc_iso(now))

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
    def get_work_status(self, tenant_id: str, work_id: str) -> dict:
        work = self._require_work(tenant_id, work_id)
        tasks = self._repo.list_tasks_for_work(tenant_id, work_id)
        channels = {
            task["request_snapshot"]["channel"]: _CHANNEL_DISPLAY_STATE[task["status"]]
            for task in tasks
            if task["kind"] == "ACTION" and task["operation"] == "publication.update"
        }
        waiting_input = work.get("waiting_input")
        if work["status"] == "WAITING_INPUT" and waiting_input is not None:
            draft = self._repo.get_draft(tenant_id, work_id)
            if draft is not None:
                waiting_input = {**waiting_input, "missing_fields": _missing_fields(draft)}
        return {
            "work_id": work_id,
            "status": work["status"],
            "channels": channels,
            "waiting_input": waiting_input,
            "waiting_decision": work.get("waiting_decision"),
            "waiting_external": work.get("waiting_external"),
            "partial_summary": work.get("partial_summary"),
            "failure": work.get("failure"),
            "cancellation": work.get("cancellation"),
            "completion_record": work.get("completion_record"),
            "completion_evidence": self._repo.list_evidence_for_work(tenant_id, work_id),
            "attempts": self._repo.list_attempts_for_work(tenant_id, work_id),
            "escalations": work.get("escalations", []),
        }

    def get_home_view(self, tenant_id: str) -> list[dict]:
        items = []
        for work in self._repo.list_works(tenant_id):
            entry = {"work_id": work["id"], "status": work["status"], "objective": work["objective"]}
            if work["status"] == "WAITING_INPUT":
                entry["missing_fields"] = _missing_fields(self._repo.get_draft(tenant_id, work["id"]))
            elif work["status"] == "WAITING_DECISION":
                decision = self._repo.get_decision(tenant_id, work["waiting_decision"]["decision_ref"]["id"])
                entry["decision_card"] = {
                    "decision_id": decision["id"],
                    "revision": decision["revision"],
                    "payload_hash": decision["payload_hash"],
                    "options": decision["options"],
                    "display_payload": decision["display_payload"],
                    "expires_at": decision["expires_at"],
                }
            else:
                entry["work_status"] = self.get_work_status(tenant_id, work["id"])
            items.append(entry)
        return items

    # -- internals ----------------------------------------------------------
    def _require_work(self, tenant_id: str, work_id: str) -> dict:
        work = self._repo.get_work(tenant_id, work_id)
        if work is None:
            raise WorkNotFoundError(f"no work {work_id} for this tenant")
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
