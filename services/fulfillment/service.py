"""ENG-05 第一條接單耐久流程: Case -> Work -> quote -> consent -> mock
reservation -> reconciliation -> completion evidence.

Implements backlog.md#eng-05 on top of already-durable persistence.  Command
methods use the caller's tenant-scoped transaction; dispatch/reconciliation
Activities instead use a configured fresh worker connection for each short
transaction, so connector I/O never runs inside the caller transaction.
``FulfillmentService`` itself holds no process-local workflow state: a fresh
instance pointed at the same database and given the same ``task_id``/``work_id``
continues from the durable task/attempt rows (backlog ENG-05 acceptance:
"Worker 重啟後可延續").

Booking requires verified customer evidence and merchant authorization.

Attempt/lease bookkeeping, business_key dedupe and Work status transitions
are all real: this is the actual durable executor
services/workbench/service.py's docstring named as ENG-05 scope (lease/fence,
multi-worker contention, outbox-free direct DB transactions in place of its
collapsed NEW->EXECUTING placeholder tick).
"""
from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Callable, Iterator

from connectors.base import Connector
from connectors.idempotency import request_hash as _hash_snapshot
from connectors.types import Failed, OperationResult, Pending, Succeeded, Unknown
from . import booking_conditions_met, booking_provider, database_time, payment, verified_supply_ids

from db.repository import approval_repository, db as repository_db, execution_repository, fulfillment_repository, outbox_inbox_repository, work_repository
from db.repository.errors import VersionConflict
from services.authorization import canonical_json
from services.authorization.policy import target_hash
from services.authorization.repository import ref
from services.authorization.temporal import is_at_or_before, parse_timestamp

from .booking_authority import (authorize_booking, bind_booking_owner, booking_authorization,
                                booking_demand_is_current, check_booking_resources, lock_booking_owner,
                                mark_booking_dispatched)
from .quote_availability import QuoteCatalog, Unavailable
from .errors import (
    DecisionOptionUnknownError,
    TaskAlreadyDispatchedError,
    TaskLeaseContendedError,
    TaskNotFoundError,
    WorkPhaseMismatchError,
)

VERIFIER_VERSION = "fulfillment-booking-verifier-v1"
SYSTEM_ACTOR = {"actor_kind": "SYSTEM", "actor_id": "00000000-0000-4000-8000-000000000099"}


class _RequoteRequired(WorkPhaseMismatchError):
    """報價、期限或旅客需求已改版，不能再喚醒原意圖。"""


def booking_account(connector, tenant_id):
    """收件與驗證均依實際連接器帳號，未識別環境不允許派送或查核。"""
    account = getattr(connector, "account", None)
    account_id = getattr(account, "account_id", None)
    if (getattr(account, "tenant_id", None) != tenant_id or not _is_uuid(account_id)
            or getattr(account, "store_id", tenant_id) != tenant_id):
        raise WorkPhaseMismatchError("booking connector account mismatch")
    raw = getattr(account, "environment", None)
    environment = {"test": "MOCK", "mock": "MOCK", "sandbox": "SANDBOX", "production": "PRODUCTION"}
    if not isinstance(raw, str) or raw.lower() not in environment:
        raise WorkPhaseMismatchError("unknown booking connector environment")
    return account_id, environment[raw.lower()]


def _booking_snapshot(payload, decision_id):
    """從已展示內容重建確認標的。確認原件只可補入 required_consent_refs。"""
    tenant = payload["tenant_id"]
    quote = payload["quote"]
    inventory = quote["inventory_source"]
    target = ref(tenant, payload["quote_id"])
    item = {
        "item_id": "booking", "operation": payload["operation"], "purpose": payload["purpose"],
        "resource_ref": target, "resource_revision": payload["target_revision"],
        "channel": inventory["source"]["id"], "account": inventory["account"]["id"],
        "expires_at": payload["expires_at"],
        "amount": {"amount_minor_units": payload["total_amount_minor_units"],
                   "currency": payload["currency"], "currency_scale_ref": quote["currency_scale_ref"]},
    }
    return {
        **{key: value for key, value in payload.items() if key != "confirmation_target_hash"},
        "work_id": ref(tenant, payload["work_id"]), "target_id": target,
        "root_business_key": f"booking.create:{payload['quote_id']}",
        "approval_option_id": "approve", "decision_id": str(decision_id),
        "session_id": inventory["external_ref"], "quote_hash": _hash_snapshot(quote),
        "manifest_items": [item],
    }


def _require_single_session_write(quote):
    # create_booking 只寫入主場次。可查到共同容量不代表可原子占用。
    terms = quote.get("terms")
    if not isinstance(terms, dict) or terms.get("shared") != []:
        raise WorkPhaseMismatchError("booking.create cannot guarantee atomic shared resource reservation")


def _booking_scope_matches(manifest):
    return manifest == [{"item_id": "booking", "operation": "booking.create"}]


def _is_booking_root(task: dict[str, Any]) -> bool:
    snapshot = task["request_snapshot"]
    return (
        task["kind"] == "ACTION" and task.get("parent_task_id") is None
        and task["operation"] == "booking.create"
        and isinstance(snapshot, dict) and bool(snapshot.get("quote_id"))
        and task["business_key"] == f"booking.create:{snapshot['quote_id']}"
    )


def _require_booking_root(task: dict[str, Any]) -> None:
    if not _is_booking_root(task):
        raise WorkPhaseMismatchError("invalid booking root or business key")


def _require_same_booking(checked, task):
    binding = ("tenant_id", "id", "work_id", "kind", "parent_task_id", "operation",
               "business_key", "request_hash", "authorization_use_id", "manifest_item_id",
               "owner_revision", "postcondition_version")
    if (any(task.get(key) != checked.get(key) for key in binding)
            or _hash_snapshot(task["postcondition"]) != _hash_snapshot(checked["postcondition"])
            or canonical_json.payload_hash(task["request_snapshot"]) != checked["request_hash"]):
        raise WorkPhaseMismatchError("booking root changed during claim")


def _is_uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _new_id() -> str:
    return str(uuid.uuid4())


def _add_seconds(timestamp: str, seconds: float) -> str:
    return (parse_timestamp(timestamp) + timedelta(seconds=seconds)).isoformat()


def _require_work(conn, *, tenant_id: str, work_id: str) -> dict[str, Any]:
    work = work_repository.get_work(conn, tenant_id=tenant_id, work_id=work_id)
    if work is None:
        raise TaskNotFoundError(f"no work {work_id}")
    return work


def _notification_time(conn) -> str:
    return database_time(conn).isoformat()


def _notification_task(conn, tenant_id, work_id, order_id, channel, *, allow_create=True):
    if not isinstance(order_id, (str, uuid.UUID)):
        raise ValueError("invalid notification order UUID")
    order = uuid.UUID(str(order_id))
    if str(order_id).lower() != str(order):
        raise ValueError("expected hyphenated order UUID")

    # Lock before looking for aliases, including when there is no task yet.
    bound = conn.execute("""
        SELECT c.work_id FROM work_context c
        JOIN order_record o ON (o.tenant_id, o.id) = (c.target_tenant_id, c.target_id)
        WHERE c.tenant_id = %s AND c.work_id = %s AND c.ref_kind = 'ORDER' AND o.id = %s
        FOR UPDATE OF o, c
    """, (tenant_id, work_id, order)).fetchone()
    if not bound:
        raise WorkPhaseMismatchError("order is not bound to this work")

    # Match either side independently so a damaged snapshot or key cannot
    # hide an earlier dispatch. Keep the channel suffix case-sensitive.
    suffix = f":{channel}"
    matches = conn.execute("""
        SELECT id FROM execution_task
        WHERE tenant_id = %s AND operation = 'notification.send' AND (
            (request_snapshot->>'channel' = %s AND
             translate(replace(lower(request_snapshot->>'order_id'), 'urn:uuid:', ''), '{}-', '') = %s)
            OR (right(business_key, length(%s)) = %s AND
                translate(replace(lower(left(business_key, -length(%s))), 'urn:uuid:', ''), '{}-', '') = %s)
        ) FOR UPDATE
    """, (tenant_id, channel, order.hex, suffix, suffix, suffix, f"notification.send:{order.hex}")).fetchall()
    if not matches:
        if not allow_create:
            raise WorkPhaseMismatchError("formal notification required")
        snapshot = {"order_id": str(order), "channel": channel}
        return execution_repository.create_execution_task(
            conn, tenant_id=tenant_id, task_id=_new_id(), work_id=work_id, kind="ACTION",
            operation="notification.send", business_key=f"notification.send:{order}:{channel}",
            request_hash=_hash_snapshot(snapshot), request_snapshot=snapshot,
            postcondition_version="notification-v1", postcondition={"delivered_or_accepted": True},
        )
    if len(matches) != 1:
        raise TaskLeaseContendedError("multiple notification tasks require reconciliation")

    task = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=matches[0][0])
    if task is None:
        raise TaskLeaseContendedError("notification identity requires reconciliation")
    snapshot = task["request_snapshot"]
    raw = snapshot.get("order_id") if isinstance(snapshot, dict) else None
    try:
        same_order = isinstance(raw, str) and uuid.UUID(raw) == order
    except ValueError:
        same_order = False
    if (not same_order or task["work_id"] != str(bound[0]) or task["kind"] != "ACTION"
            or snapshot != {"order_id": raw, "channel": channel}
            or task["business_key"] != f"notification.send:{raw}:{channel}"
            or task["request_hash"] != _hash_snapshot(snapshot)
            or task["postcondition_version"] != "notification-v1"
            or task["postcondition"] != {"delivered_or_accepted": True}):
        raise TaskLeaseContendedError("notification identity requires reconciliation")
    _check_notification_history(conn, task)
    return task


def _check_notification_history(conn, task):
    rows = conn.execute("""
        SELECT a.attempt_kind, a.request_hash, o.transport_result, o.outcome, o.evidence_ref, o.external_ref
        FROM execution_attempt a LEFT JOIN execution_attempt_observation o
          ON (o.tenant_id, o.attempt_id) = (a.tenant_id, a.id)
        WHERE a.tenant_id = %s AND a.task_id = %s ORDER BY a.attempt_no, o.sequence
    """, (task["tenant_id"], task["id"])).fetchall()
    confirmations = conn.execute("""
        SELECT work_id::text, payload_ref, external_ref FROM completion_evidence
        WHERE tenant_id = %s AND task_id = %s AND evidence_type = 'NOTIFICATION_DELIVERY_CONFIRMATION'
    """, (task["tenant_id"], task["id"])).fetchall()
    failure = ("DISPATCH", task["request_hash"], "RESPONSE_RECEIVED", "FAILED", None, None)
    if task["status"] == "NEW" and not rows and not confirmations:
        return
    if task["status"] == "FAILED" and not confirmations and rows and all(row == failure for row in rows):
        return
    if task["status"] == "DONE" and rows:
        kind, digest, transport, outcome, evidence, external = rows[-1]
        if digest == task["request_hash"] and transport == "RESPONSE_RECEIVED" and outcome == "SUCCEEDED":
            if (kind == "DISPATCH" and evidence == f"notifier:{task['business_key']}"
                    and all(row == failure for row in rows[:-1])):
                return
            if (kind == "RECONCILE" and evidence and external
                    and confirmations == [(task["work_id"], evidence, external)]):
                return
    raise TaskLeaseContendedError(f"notification task {task['id']} requires reconciliation")


class FulfillmentService:
    def __init__(self, connector: Connector, *, catalog: QuoteCatalog | None = None,
                 authority_factory=None, payment_provider=None, delivery=None, worker_actor_id=None, worker_connection_factory: Callable[[], Any] | None = None) -> None:
        self._payment_provider = payment_provider
        self._delivery = delivery
        self._worker_actor_id = worker_actor_id
        self._authority_factory = authority_factory
        self._connector = connector
        self.catalog = catalog if catalog is not None else QuoteCatalog()
        self._worker_connection_factory = worker_connection_factory

    @contextmanager
    def _worker_transaction(self, tenant_id: str) -> Iterator[Any]:
        """A worker-owned short transaction, never the caller's request TX."""
        if self._worker_connection_factory is None:
            raise RuntimeError("worker_connection_factory is required for dispatch/reconcile durability")
        worker_conn = self._worker_connection_factory()
        try:
            if self._worker_actor_id is not None:
                from db.repository.full_v1 import store_transaction
                transaction = store_transaction(worker_conn, tenant_id=tenant_id, actor_id=self._worker_actor_id)
            else:
                transaction = repository_db.tenant_transaction(worker_conn, tenant_id)
            with transaction:
                yield worker_conn
        finally:
            worker_conn.close()

    @staticmethod
    def _task_held_by_fence(conn, *, tenant_id: str, task_id: str, fence_token: int) -> dict[str, Any]:
        task = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
        if task is None or task["lease_fence_token"] != fence_token or task["status"] not in ("EXECUTING", "WAITING", "UNKNOWN"):
            raise TaskLeaseContendedError(f"execution_task {task_id} is no longer held by fence {fence_token}")
        _require_booking_root(task)
        return task

    # -- 1. Accept the order: query supply, form a quote, ask for consent ----

    def accept_order(
        self,
        conn,
        *,
        tenant_id: str,
        case_id: str,
        product_id: str,
        party_size: int,
        principal: dict[str, Any],
        decision_expires_at: str,
        now: str,
        expected_demand_revision: int,
        expected_owner_revision: int = 0,
    ) -> dict[str, Any]:
        """SD §3 DRAFT->RUNNING->WAITING_DECISION: the caller (an existing
        Case) already supplied everything a Work needs to start RUNNING, so
        this call creates it directly RUNNING and walks it straight to
        WAITING_DECISION once the quote exists -- there is no WAITING_INPUT
        phase for this flow (unlike ENG-06's service-revision proposal,
        nothing here is missing at acceptance time)."""
        quote_content = self.catalog.quote(tenant_id, product_id, party_size, now, decision_expires_at)
        decision_expires_at = quote_content["expires_at"]
        currency = quote_content["currency"]
        currency_scale_ref = quote_content["currency_scale_ref"]
        total_amount_minor_units = quote_content["total_amount_minor_units"]

        lock_booking_owner(conn, tenant_id, case_id, expected_owner_revision, expected_demand_revision)
        work_id = _new_id()
        work = work_repository.create_work(
            conn,
            tenant_id=tenant_id,
            work_id=work_id,
            case_id=case_id,
            work_type="BOOKING",
            objective=f"為案件 {case_id} 完成方案 {product_id} 的預訂（{party_size} 人）",
            completion_contract_version="booking-completion-v1",
            completion_conditions=[
                {
                    "condition_id": "booking_confirmed",
                    "description": ("供應商預訂及指定金流收款均有正式證據"
                                    if "payment" in quote_content["terms"] else "供應商預訂已確認並有正式外部證據"),
                    "satisfied": False,
                }
            ],
            principal=principal,
            status="RUNNING",
        )
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=work_id, event_type="work.accepted", schema_version="1.0",
            payload={"case_id": case_id, "quote": quote_content}, occurred_at=now,
        )

        quote_id = _new_id()
        quote = fulfillment_repository.create_quote_snapshot(
            conn, tenant_id=tenant_id, quote_id=quote_id, case_id=case_id, content=quote_content, expires_at=decision_expires_at,
            content_hash=_hash_snapshot(quote_content), total_amount_minor_units=total_amount_minor_units,
            total_currency=currency, total_currency_scale_ref=currency_scale_ref,
        )
        work_repository.create_work_context(
            conn, tenant_id=tenant_id, context_id=_new_id(), work_id=work_id,
            ref_kind="QUOTE", target_id=quote_id, purpose="predbooking quote this Work fulfils",
        )

        order_id = _new_id()
        order = fulfillment_repository.create_order(
            conn, tenant_id=tenant_id, order_id=order_id, case_id=case_id, quote_id=quote_id,
            total_amount_minor_units=total_amount_minor_units, total_currency=currency,
            total_currency_scale_ref=currency_scale_ref,
        )
        work_repository.create_work_context(
            conn, tenant_id=tenant_id, context_id=_new_id(), work_id=work_id,
            ref_kind="ORDER", target_id=order_id, purpose="order this Work's booking task will confirm",
        )

        decision_id = _new_id()
        display_payload = {
            "schema_version": "1.0",
            "canonicalization_version": "travel-canonical-json-v1",
            "tenant_id": tenant_id,
            "purpose": "BOOKING_QUOTE_CONSENT",
            "subject": principal,
            "case_id": str(case_id),
            "target_type": "QUOTE",
            "target_id": quote_id,
            "target_revision": 1,
            "work_id": work_id,
            "operation": "booking.create",
            "service_or_policy_version": "booking-v1",
            "expires_at": decision_expires_at,
            "data_purpose": "fulfil the customer's booking request",
            "approval_id": _new_id(),
            # RUNNING → WAITING_DECISION → RUNNING，每次狀態轉移增加一版。
            "work_revision": work["revision"] + 2,
            "owner_revision": expected_owner_revision,
            "demand_revision": expected_demand_revision,
            "customer_impact": f"預訂方案 {product_id}，{party_size} 人，金額 {total_amount_minor_units} {currency}",
            "required_consent_refs": [],
            "quote": quote_content,
            "party_size": party_size,
            "order_id": order_id,
            "quote_id": quote_id,
            "total_amount_minor_units": total_amount_minor_units,
            "currency": currency,
        }
        target = _booking_snapshot(display_payload, decision_id)
        display_payload["manifest_items"] = target["manifest_items"]
        display_payload["confirmation_target_hash"] = target_hash(target)
        payload_hash = canonical_json.payload_hash(display_payload)
        approval_repository.create_decision_request(
            conn, tenant_id=tenant_id, decision_id=decision_id, revision=1, work_id=work_id,
            decision_type="BOOKING_QUOTE_APPROVAL",
            options=[
                {"option_id": "approve", "description": "核准預訂並向供應商送出"},
                {"option_id": "decline", "description": "不核准，取消此次預訂"},
            ],
            payload_hash=payload_hash, target_revision=1, expires_at=decision_expires_at,
            requested_role="CUSTOMER", display_payload=display_payload,
        )

        work = work_repository.update_work_status(
            conn, tenant_id=tenant_id, work_id=work_id, expected_revision=work["revision"],
            new_status="WAITING_DECISION", waiting_decision={"decision_ref": {"tenant_id": tenant_id, "id": decision_id}},
        )
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=work_id, event_type="work.waiting", schema_version="1.0",
            payload={"reason": "WAITING_DECISION", "decision_id": decision_id}, occurred_at=now,
        )
        return {
            "work": work, "quote": quote, "order": order,
            "decision_id": decision_id, "decision_revision": 1, "payload_hash": payload_hash,
        }

    # -- 2. Resolve consent: approve creates the booking task, decline cancels --

    def approve_consent(
        self,
        conn,
        *,
        tenant_id: str,
        work_id: str,
        decision_id: str,
        expected_revision: int,
        selected_option_id: str,
        approved_by: dict[str, Any],
        verified_actor_ref: str,
        scope_manifest: list[dict[str, Any]],
        approved_at: str,
        now: str,
        booking_deadline_seconds: int = 3600,
        merchant_approval_id: str | None = None,
    ) -> dict[str, Any]:
        approval_repository.lock_authority(conn, tenant_id)
        work = _require_work(conn, tenant_id=tenant_id, work_id=work_id)
        if work["status"] != "WAITING_DECISION":
            raise WorkPhaseMismatchError(f"work {work_id} is {work['status']}, not WAITING_DECISION")

        decision = approval_repository.get_decision_request(conn, tenant_id=tenant_id, decision_id=decision_id)
        if decision is None:
            raise TaskNotFoundError(f"no decision {decision_id}")
        # psycopg returns UUID columns as uuid.UUID while the public command
        # boundary accepts the stable string ID returned by accept_order.
        # Compare the canonical wire representation on both sides: this keeps
        # the Work binding check in place instead of treating a driver type
        # difference as a cross-Work decision.
        if str(decision["work_id"]) != str(work_id):
            raise WorkPhaseMismatchError("decision does not belong to this Work")
        if decision["status"] != "PENDING" or decision["revision"] != expected_revision:
            raise WorkPhaseMismatchError("decision is no longer the requested pending revision")
        if is_at_or_before(str(decision["expires_at"]), approved_at):
            raise WorkPhaseMismatchError("decision has expired")
        if approved_by.get("actor_kind") != decision["requested_role"]:
            raise WorkPhaseMismatchError("approval actor does not hold the requested role")
        payload = decision["display_payload"]
        if decision["payload_hash"] != canonical_json.payload_hash(payload):
            raise WorkPhaseMismatchError("decision payload integrity check failed")
        if (not approved_by.get("actor_id") or approved_by.get("actor_kind") != "CUSTOMER"
                or approved_by != payload.get("subject") or approved_by != work["principal"]
                or payload.get("case_id") != str(work["case_id"])):
            raise WorkPhaseMismatchError("booking subject or case changed")
        option_ids = {option["option_id"] for option in decision["options"]}
        if selected_option_id not in option_ids:
            raise DecisionOptionUnknownError(f"{selected_option_id!r} is not one of {sorted(option_ids)}")

        if selected_option_id == "approve":
            self._require_booking_source(tenant_id, payload)
            self._require_dispatchable_quote(tenant_id, payload, now)
            if not _booking_scope_matches(scope_manifest):
                raise WorkPhaseMismatchError("approval scope_manifest does not exactly bind booking.create")
            approval_id = payload.get("approval_id")
            if not approval_id or payload.get("work_revision") != work["revision"] + 1:
                raise WorkPhaseMismatchError("booking requires a current confirmation target")
            lock_booking_owner(conn, tenant_id, payload["case_id"], payload.get("owner_revision"),
                               payload.get("demand_revision"))
            request_snapshot = _booking_snapshot(payload, decision_id)
            if (target_hash(request_snapshot) != payload.get("confirmation_target_hash")
                    or canonical_json.payload_hash(request_snapshot["manifest_items"])
                    != canonical_json.payload_hash(payload["manifest_items"])):
                raise WorkPhaseMismatchError("booking confirmation target changed")
            auth = booking_authorization(conn, tenant_id, self._authority_factory)
            approval_repository.approve_decision(
                conn, tenant_id=tenant_id, decision_id=decision_id, reviewed_revision=expected_revision,
                selected_option_id=selected_option_id, approval_id=approval_id, approved_by=approved_by,
                verified_actor_ref=verified_actor_ref, approved_payload=decision["display_payload"],
                payload_hash=decision["payload_hash"], scope_manifest=payload["manifest_items"], approved_at=approved_at,
                expires_at=str(decision["expires_at"]),
            )
            work = work_repository.update_work_status(
                conn, tenant_id=tenant_id, work_id=work_id, expected_revision=work["revision"], new_status="RUNNING",
            )
            authorization_id = authorize_booking(
                auth, request_snapshot, verified_actor_ref, now, merchant_approval_id,
            )
            task_id = _new_id()
            business_key = request_snapshot["root_business_key"]
            task = execution_repository.create_execution_task(
                conn, tenant_id=tenant_id, task_id=task_id, work_id=work_id, kind="ACTION",
                operation="booking.create", business_key=business_key, request_hash=canonical_json.payload_hash(request_snapshot),
                request_snapshot=request_snapshot, postcondition_version="booking-v1",
                postcondition={"booking_confirmed_with_evidence": True},
                deadline=_add_seconds(now, booking_deadline_seconds),
            )
            bind_booking_owner(conn, tenant_id, task_id, task, payload["owner_revision"])
            use = auth.consume_authorization_use(
                tenant_id=tenant_id, authorization_id=authorization_id, root_task_id=ref(tenant_id, task_id),
                root_business_key=business_key, request_hash=canonical_json.payload_hash(request_snapshot),
                used_at=now, now=now,
            )
            task = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
            if not task or str(task.get("authorization_use_id")) != use["id"] or task.get("manifest_item_id") != "booking":
                raise WorkPhaseMismatchError("booking authorization use not bound")
            work_repository.append_work_event(
                conn, tenant_id=tenant_id, work_id=work_id, event_type="execution.task_created", schema_version="1.0",
                payload={"task_id": task_id, "operation": "booking.create", "business_key": business_key},
                occurred_at=now,
            )
            return {"work": work, "task": task, "approval_id": approval_id}

        approval_repository.reject_decision(
            conn, tenant_id=tenant_id, decision_id=decision_id, reviewed_revision=expected_revision,
            selected_option_id=selected_option_id,
        )
        work = work_repository.update_work_status(
            conn, tenant_id=tenant_id, work_id=work_id, expected_revision=work["revision"], new_status="CANCELLED",
            cancellation={"reason": "customer did not approve the booking quote"},
        )
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=work_id, event_type="work.cancelled", schema_version="1.0",
            payload={"decision_id": decision_id, "selected_option_id": selected_option_id}, occurred_at=now,
        )
        return {"work": work, "task": None, "approval_id": None}

    # -- 3. Dispatch the booking (first attempt only; NEW -> ...) -------------

    def dispatch_booking(
        self,
        _conn,
        *,
        tenant_id: str,
        task_id: str,
        holder: str,
        now: str,
        lease_seconds: float = 30,
        simulate_timeout: bool = False,
        simulate_crash_after_external: bool = False,
        reconcile_after_seconds: float = 60,
    ) -> dict[str, Any]:
        """Commit intent, call the connector outside a transaction, then
        commit the observation.  An external success followed by a process
        death leaves EXECUTING + its stable business key for reconciliation.
        """
        # TX1: cancellation and dispatch race on this one durable predicate.
        with self._worker_transaction(tenant_id) as worker_conn:
            task = execution_repository.get_execution_task(worker_conn, tenant_id=tenant_id, task_id=task_id)
            if task is None:
                raise TaskNotFoundError(f"no execution_task {task_id}")
            _require_booking_root(task)
            if task["status"] == "CANCELLED":
                # Cancellation won the shared NEW predicate before this
                # worker recorded a dispatch intent.  This is an expected
                # race result, not a phase error, and guarantees no attempt
                # or connector write is appended after cancellation.
                return {"task": task, "outcome": "CANCELLED_BEFORE_DISPATCH"}
            if task["status"] != "NEW":
                raise WorkPhaseMismatchError(f"execution_task {task_id} is {task['status']}, not NEW")
            approval_repository.lock_authority(worker_conn, tenant_id)
            try:
                self._assert_dispatch_approval(worker_conn, tenant_id=tenant_id, task=task, now=now)
            except _RequoteRequired as exc:
                check_booking_resources(worker_conn, tenant_id, task)
                self.cancel_booking(worker_conn, tenant_id=tenant_id, task_id=task_id, work_id=task["work_id"],
                                    reason=str(exc), now=now)
                approval_repository.revoke_approval(
                    worker_conn, tenant_id=tenant_id, approval_id=task["request_snapshot"]["approval_id"],
                    revocation_id=_new_id(), revoked_by=SYSTEM_ACTOR, effective_at=now, reason=str(exc),
                )
                invalidated = exc
            else:
                invalidated = None
                checked = task
                task = execution_repository.claim_new_task_for_dispatch(
                    worker_conn, tenant_id=tenant_id, task_id=task_id, holder=holder, now=now,
                    lease_until=_add_seconds(now, lease_seconds),
                )
                if task is None:
                    current = execution_repository.get_execution_task(worker_conn, tenant_id=tenant_id, task_id=task_id)
                    if current is not None and _is_booking_root(current) and current["status"] == "CANCELLED":
                        return {"task": current, "outcome": "CANCELLED_BEFORE_DISPATCH"}
                    raise TaskLeaseContendedError(f"execution_task {task_id} was claimed or changed by another worker")
                # The conditional UPDATE locks the row. Roll back the claim if
                # its returned operation differs from the one checked above.
                _require_same_booking(checked, task)
                check_booking_resources(worker_conn, tenant_id, task)
                auth = booking_authorization(worker_conn, tenant_id, self._authority_factory)
                mark_booking_dispatched(auth, tenant_id, task, now)
                fence = task["lease_fence_token"]
                attempt_id = _new_id()
                execution_repository.record_attempt(
                    worker_conn, tenant_id=tenant_id, attempt_id=attempt_id, task_id=task_id,
                    attempt_no=execution_repository.next_attempt_no(worker_conn, tenant_id=tenant_id, task_id=task_id),
                    attempt_kind="DISPATCH", fence_token=fence, request_hash=task["request_hash"], started_at=now,
                )
                self._record_booking_acceptance(worker_conn, task, attempt_id)
                snapshot = task["request_snapshot"]

        # 撤回必須先提交，呼叫端收到錯誤後重啟也不能沿用舊授權。
        if invalidated:
            raise invalidated

        # External I/O intentionally has no open database transaction.
        try:
            result = booking_provider.reserve(self._connector, tenant_id, task["business_key"], snapshot, now)
        except (TimeoutError, ConnectionError):
            simulate_timeout = True
        if simulate_timeout:
            with self._worker_transaction(tenant_id) as worker_conn:
                task = self._task_held_by_fence(worker_conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
                execution_repository.append_observation(worker_conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now, transport_result="TIMEOUT", outcome="UNKNOWN")
                task, work = self._mark_unknown(worker_conn, tenant_id=tenant_id, work_id=task["work_id"], task=task, now=now, fence_token=fence, next_check_at=_add_seconds(now, reconcile_after_seconds))
                execution_repository.release_lease(worker_conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
                return {"task": task, "work": work, "outcome": "UNKNOWN"}

        if simulate_crash_after_external:
            raise RuntimeError("simulated process crash after connector success and before TX2")
        # TX2: persist result/evidence after the external side effect.
        with self._worker_transaction(tenant_id) as worker_conn:
            task = self._task_held_by_fence(worker_conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
            outcome = self._apply_dispatch_result(worker_conn, tenant_id=tenant_id, work_id=task["work_id"], task=task, attempt_id=attempt_id, result=result, now=now, fence_token=fence)
            execution_repository.release_lease(worker_conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
            return outcome

    def _record_booking_acceptance(self, conn, task, attempt_id):
        """渠道子類在 TX1 保存提案。非渠道任務沒有 Thread。"""

    def _project_booking_check(self, conn, task, attempt_id, status, evidence=None):
        from services.execution.thread_receipts import project_booking
        project_booking(conn, task, attempt_id, status, evidence)

    # -- 4. Reconcile a WAITING/UNKNOWN task via a read-only lookup -----------

    def reconcile_booking(
        self, _conn, *, tenant_id: str, task_id: str, holder: str, now: str, lease_seconds: float = 30,
    ) -> dict[str, Any]:
        # TX1 records a read-only reconciliation attempt. EXECUTING is
        # included for the crash-after-external-success recovery path.
        with self._worker_transaction(tenant_id) as worker_conn:
            task = execution_repository.get_execution_task(worker_conn, tenant_id=tenant_id, task_id=task_id)
            if task is None:
                raise TaskNotFoundError(f"no execution_task {task_id}")
            _require_booking_root(task)
            if task["status"] in ("DONE", "FAILED", "CANCELLED"):
                return {"task": task, "outcome": "ALREADY_TERMINAL_NO_OP"}
            if task["status"] not in ("EXECUTING", "WAITING", "UNKNOWN"):
                raise WorkPhaseMismatchError(f"execution_task {task_id} is {task['status']}, not EXECUTING/WAITING/UNKNOWN")
            # 已送出的訂位依原批准標的查核，不要求報價或寫入授權仍有效。
            self._assert_booking_binding(worker_conn, tenant_id, task)
            lease = execution_repository.acquire_lease(
                worker_conn, tenant_id=tenant_id, task_id=task_id, holder=holder, now=now,
                lease_until=_add_seconds(now, lease_seconds), allowed_statuses=("EXECUTING", "WAITING", "UNKNOWN"),
            )
            if lease is None:
                raise TaskLeaseContendedError(f"execution_task {task_id} lease is held by another worker")
            _require_same_booking(task, lease)
            self._require_booking_source(tenant_id, lease["request_snapshot"])
            task = lease
            fence = task["lease_fence_token"]
            attempt_id = _new_id()
            execution_repository.record_attempt(worker_conn, tenant_id=tenant_id, attempt_id=attempt_id, task_id=task_id, attempt_no=execution_repository.next_attempt_no(worker_conn, tenant_id=tenant_id, task_id=task_id), attempt_kind="RECONCILE", fence_token=fence, request_hash=task["request_hash"], started_at=now)

        try:
            result: OperationResult = booking_provider.lookup(self._connector, tenant_id, task)
        except (KeyError, TimeoutError, ConnectionError):
            # 查詢失敗不推翻先前已取得的受理證據。
            with self._worker_transaction(tenant_id) as worker_conn:
                task = self._task_held_by_fence(worker_conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
                execution_repository.append_observation(worker_conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now, transport_result="RESPONSE_RECEIVED", outcome="UNKNOWN")
                task, work = self._mark_unknown(worker_conn, tenant_id=tenant_id, work_id=task["work_id"], task=task, now=now, fence_token=fence, next_check_at=_add_seconds(now, lease_seconds), pending=task["status"] == "WAITING")
                self._project_booking_check(worker_conn, task, attempt_id,
                                            "PENDING" if task["status"] == "WAITING" else "UNKNOWN")
                execution_repository.release_lease(worker_conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
                return {"task": task, "work": work, "outcome": "PENDING" if task["status"] == "WAITING" else "STILL_UNKNOWN"}

        with self._worker_transaction(tenant_id) as worker_conn:
            task = self._task_held_by_fence(worker_conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
            outcome = self._apply_dispatch_result(worker_conn, tenant_id=tenant_id, work_id=task["work_id"], task=task, attempt_id=attempt_id, result=result, now=now, fence_token=fence)
            self._project_booking_check(worker_conn, outcome["task"], attempt_id, outcome["outcome"],
                                        outcome.get("evidence"))
            execution_repository.release_lease(worker_conn, tenant_id=tenant_id, task_id=task_id, fence_token=fence)
            return outcome

    # -- 5. Cancel: deterministic outcome against a racing dispatch ----------

    def cancel_booking(
        self, conn, *, tenant_id: str, work_id: str, task_id: str, reason: str, now: str,
    ) -> dict[str, Any]:
        """SD-W-11: cancellation only wins against a task still NEW. The
        actual race arbiter is execution_task's optimistic revision: both
        this call and a racing dispatch_booking perform their own
        ``revision``-guarded UPDATE on the same row; Postgres serializes the
        two UPDATEs and whichever commits first determines which transition
        (CANCELLED vs EXECUTING) actually happens -- the loser's
        VersionConflict here is not an error, it is this race's answer.
        """
        task = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
        if task is None:
            raise TaskNotFoundError(f"no execution_task {task_id}")
        _require_booking_root(task)
        if str(task["work_id"]) != str(work_id):
            raise WorkPhaseMismatchError("execution_task does not belong to this Work")
        work = _require_work(conn, tenant_id=tenant_id, work_id=work_id)
        if task["status"] != "NEW":
            raise TaskAlreadyDispatchedError(
                f"execution_task {task_id} is already {task['status']}; an already-dispatched or terminal action "
                "cannot be un-sent, it proceeds to reconciliation"
            )
        try:
            task = execution_repository.update_task_status(
                conn, tenant_id=tenant_id, task_id=task_id, expected_revision=task["revision"],
                new_status="CANCELLED", next_run_at=None,
            )
        except VersionConflict:
            current = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
            raise TaskAlreadyDispatchedError(
                f"execution_task {task_id} moved to {current['status'] if current else '?'} "
                "before this cancellation committed"
            )
        work = work_repository.update_work_status(
            conn, tenant_id=tenant_id, work_id=work_id, expected_revision=work["revision"], new_status="CANCELLED",
            cancellation={"reason": reason},
        )
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=work_id, event_type="work.cancelled", schema_version="1.0",
            payload={"reason": reason, "task_id": task_id}, occurred_at=now,
        )
        return {"task": task, "work": work}

    # -- 6. Deadline sweep: WAITING/UNKNOWN past deadline -> Escalation -------

    def check_deadlines(
        self, conn, *, tenant_id: str, now: str, owner: dict[str, Any], escalation_due_seconds: float = 3600,
    ) -> list[dict[str, Any]]:
        """SD §5 step 6 / SD-C-12: a task UNKNOWN/WAITING past its deadline
        gets an Escalation, never an automatic FAILED -- amount/authorization
        holds stay reserved until a human/owner resolves it."""
        created = []
        for task in execution_repository.list_tasks_overdue_for_escalation(conn, tenant_id=tenant_id, now=now):
            escalation, is_new = work_repository.create_escalation_if_absent(
                conn, tenant_id=tenant_id, escalation_id=_new_id(), work_id=task["work_id"], task_id=task["id"],
                reason=f"{task['operation']} 已超過查核期限 {task['deadline']}，目前仍為 {task['status']}",
                owner=owner, due_at=_add_seconds(now, escalation_due_seconds),
            )
            if is_new:
                created.append(escalation)
        return created

    # -- 7. Webhook: idempotent, never regresses a terminal task -------------

    def process_booking_webhook(
        self,
        conn,
        *,
        tenant_id: str,
        task_id: str,
        event_id: str,
        source_event_id: str,
        producer: str,
        outcome: str,
        external_ref: str,
        now: str,
    ) -> dict[str, Any]:
        """SD-C-04/SD-W-12: same source_event_id+hash is an idempotent ACK (no
        reapplication); same id with a different hash is quarantined by
        record_inbound_event itself; and a webhook arriving after the task is
        already DONE/FAILED/CANCELLED is acknowledged into the inbox but
        never allowed to change task/Work state."""
        task = execution_repository.get_execution_task(conn, tenant_id=tenant_id, task_id=task_id)
        account_id, environment = booking_account(self._connector, tenant_id)
        if task is not None and _is_booking_root(task):
            self._assert_booking_binding(conn, tenant_id, task)

        raw_payload = {"task_id": task_id, "outcome": outcome, "external_ref": external_ref}
        raw_hash = _hash_snapshot(raw_payload)
        inbox_result = outbox_inbox_repository.record_inbound_event(
            conn, tenant_id=tenant_id, event_id=event_id, connector_account_id=account_id, environment=environment,
            producer=producer, source_event_id=source_event_id, raw_hash=raw_hash, raw_payload=raw_payload,
        )
        if inbox_result.outcome == outbox_inbox_repository.InboxOutcome.CONFLICT:
            return {"inbox_outcome": inbox_result.outcome, "applied": False}
        if inbox_result.outcome == outbox_inbox_repository.InboxOutcome.DUPLICATE:
            # A prior delivery may have recorded the inbox row but lost the
            # lease race.  RECEIVED is deliberately replayable using the
            # original row ID; PROCESSED is the normal duplicate no-op ACK.
            if inbox_result.row is None or inbox_result.row["processing_status"] != "RECEIVED":
                return {"inbox_outcome": inbox_result.outcome, "applied": False}
            inbox_event_id = str(inbox_result.row["id"])
        else:
            inbox_event_id = event_id

        if task is None or not _is_booking_root(task) or task["status"] not in ("WAITING", "UNKNOWN"):
            outbox_inbox_repository.mark_inbox_processed(conn, tenant_id=tenant_id, event_id=inbox_event_id, processed_at=now)
            return {
                "inbox_outcome": inbox_result.outcome, "applied": False,
                "task_status": task["status"] if task else None,
            }

        lease = execution_repository.acquire_lease(
            conn, tenant_id=tenant_id, task_id=task_id, holder=f"webhook:{producer}", now=now,
            lease_until=_add_seconds(now, 30), allowed_statuses=("WAITING", "UNKNOWN"),
        )
        if lease is None:
            # Leave the inbox RECEIVED: a scheduler can safely replay it once
            # the holder finishes, rather than applying under a stale fence.
            return {"inbox_outcome": inbox_result.outcome, "applied": False, "task_status": task["status"]}
        _require_same_booking(task, lease)
        self._require_booking_source(tenant_id, lease["request_snapshot"])
        task = lease

        attempt_id = _new_id()
        execution_repository.record_attempt(
            conn, tenant_id=tenant_id, attempt_id=attempt_id, task_id=task_id,
            attempt_no=execution_repository.next_attempt_no(conn, tenant_id=tenant_id, task_id=task_id),
            attempt_kind="VERIFY", fence_token=task["lease_fence_token"], request_hash=task["request_hash"],
            started_at=now, request_ref=inbox_event_id,
        )
        if outcome == "CONFIRMED":
            if not isinstance(external_ref, str) or not external_ref.strip():
                raise ValueError("missing booking reference")
            execution_repository.append_observation(
                conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now,
                transport_result="RESPONSE_RECEIVED", outcome="SUCCEEDED", external_ref=external_ref,
                evidence_ref=f"webhook:{inbox_event_id}",
            )
            result: dict[str, Any] = self._complete_booking(
                conn, tenant_id=tenant_id, work_id=task["work_id"], task=task, external_ref=external_ref,
                evidence_ref=f"webhook:{inbox_event_id}", now=now, fence_token=task["lease_fence_token"],
            )
            response = {"task": result["task"], "work": result["work"], "outcome": "SUCCEEDED"}
        elif outcome == "REJECTED":
            execution_repository.append_observation(
                conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now,
                transport_result="RESPONSE_RECEIVED", outcome="FAILED",
            )
            task2, work2 = self._fail_booking(
                conn, tenant_id=tenant_id, work_id=task["work_id"], task=task,
                message="webhook reported the supplier rejected the booking", now=now,
                fence_token=task["lease_fence_token"],
            )
            response = {"task": task2, "work": work2, "outcome": "FAILED"}
        else:
            execution_repository.release_lease(conn, tenant_id=tenant_id, task_id=task_id, fence_token=task["lease_fence_token"])
            raise ValueError(f"unknown webhook outcome {outcome!r}")

        self._project_booking_check(conn, response["task"], attempt_id, response["outcome"],
                                    result["evidence"] if outcome == "CONFIRMED" else None)
        outbox_inbox_repository.mark_inbox_processed(conn, tenant_id=tenant_id, event_id=inbox_event_id, processed_at=now)
        execution_repository.release_lease(conn, tenant_id=tenant_id, task_id=task_id, fence_token=task["lease_fence_token"])
        return {"inbox_outcome": inbox_result.outcome, "applied": True, **response}

    # -- 8. Notification: its own task, failure never reopens the booking ----

    def resume_notification_plan(self, conn, *, tenant_id: str, work_id: str):
        """來源恢復後只重建尚未成功的計畫，沒有訂位操作。"""
        from services.delivery.orders import order_context, plan_order
        from services.delivery.service import _finish_booking

        scope = dict(tenant_id=tenant_id, work_id=work_id)
        conn.execute("SELECT id FROM work WHERE tenant_id=%s AND id=%s FOR UPDATE",
                     (tenant_id, work_id))
        events = [e for e in work_repository.list_work_events(conn, **scope)
                  if e["event_type"] in ("notification.plan_pending", "notification.planned")]
        if not events or events[-1]["event_type"] != "notification.plan_pending":
            raise ValueError("no pending notification plan")
        pending = events[-1]["payload"]
        order_id = pending["order_id"]
        work, _ = order_context(conn, tenant_id, work_id, order_id)
        if work["status"] != "VERIFYING" or self._delivery is None:
            raise WorkPhaseMismatchError("cannot resume notification plan")
        order = fulfillment_repository.get_order(conn, tenant_id=tenant_id, order_id=order_id)
        notices = self._delivery.plan(conn, tenant_id=tenant_id, work=work, order=order)
        planned = plan_order(conn, **scope, order_id=order_id, notices=notices)
        now = _notification_time(conn)
        work_repository.append_work_event(conn, **scope, event_type="notification.planned",
            schema_version="1.0", payload={"order_id": order_id, "notifications": planned}, occurred_at=now)
        opened = work_repository.get_open_escalation_for_task(conn, tenant_id=tenant_id, task_id=pending["task_id"])
        if opened and opened["reason"] == "訂單已確認，待核對通知計畫與聯絡方式":
            work_repository.resolve_escalation(conn, tenant_id=tenant_id, escalation_id=opened["id"],
                                               resolution_ref=f"notification.planned:{order_id}")
        _finish_booking(conn, work, now)
        return planned

    def dispatch_due_notifications(self, *, tenant_id: str):
        from services.delivery.service import due_notifications

        with self._worker_transaction(tenant_id) as worker:
            due = due_notifications(worker, tenant_id=tenant_id)
        return [self.send_notification(**scope) for scope in due]

    def send_notification(
        self, conn=None, *, tenant_id: str, work_id: str, notification_id: str | None = None,
        holder: str = "notification-worker", **legacy,
    ) -> dict[str, Any]:
        """據點任務只收識別。舊版未加入組織的合成測試保留原回放介面。"""
        if notification_id is None:
            legacy_store = None if conn is None or self._delivery is not None else conn.execute(
                "SELECT organization_id FROM tenant WHERE id=%s AND environment='TEST'",
                (tenant_id,),
            ).fetchone()
            if not legacy_store:
                raise WorkPhaseMismatchError("formal notification required")
            if legacy_store[0] is not None:
                # 還原演練只讀回歷史 DONE。即使歷史明確失敗，也不開放舊渠道重送。
                task = _notification_task(conn, tenant_id, work_id, legacy["order_id"], legacy["channel"],
                                          allow_create=False)
                if task["status"] != "DONE":
                    raise TaskLeaseContendedError("historical notification requires reconciliation")
                return task
            return self._legacy_test_notification(conn, tenant_id=tenant_id, work_id=work_id,
                                                  holder=holder, **legacy)
        if legacy or self._delivery is None:
            raise ValueError("configured delivery adapter required")
        from services.delivery.service import review, receive

        scope = dict(tenant_id=tenant_id, work_id=work_id, notification_id=notification_id)
        with self._worker_transaction(tenant_id) as worker:
            command = review(worker, **scope, dispatch=self._delivery, holder=holder)
        if "attempt_id" not in command:
            return command
        transport = "PARSE_ERROR"
        try:
            receipt = self._delivery.send(tenant_id=tenant_id, **command)
        except (TimeoutError, ConnectionError) as exc:
            transport = "TIMEOUT" if isinstance(exc, TimeoutError) else "CONNECTION_RESET"
            receipt = None
        with self._worker_transaction(tenant_id) as worker:
            if receipt is None:
                result = review(worker, **scope)
                prior = execution_repository.list_observations_for_attempt(
                    worker, tenant_id=tenant_id, attempt_id=command["attempt_id"])
                execution_repository.append_observation(
                    worker, tenant_id=tenant_id, attempt_id=command["attempt_id"], sequence=len(prior) + 1,
                    observed_at=_notification_time(worker),
                    transport_result=transport, outcome="UNKNOWN",
                )
                return result
            return receive(worker, **scope, attempt_id=command["attempt_id"], **receipt)

    def _legacy_test_notification(self, conn, *, tenant_id, work_id, order_id, channel, now, notifier, holder):
        task = _notification_task(conn, tenant_id, work_id, order_id, channel)
        business_key = task["business_key"]
        if task["status"] == "DONE":
            return task
        if task["status"] not in ("NEW", "FAILED"):
            raise TaskLeaseContendedError(f"notification task {task['id']} is {task['status']}")
        lease = execution_repository.acquire_lease(
            conn, tenant_id=tenant_id, task_id=task["id"], holder=holder, now=now, lease_until=_add_seconds(now, 30),
            allowed_statuses=("NEW", "FAILED"),
        )
        if lease is None:
            raise TaskLeaseContendedError(f"notification task {task['id']} lease is held by another worker")
        fence = lease["lease_fence_token"]
        task = execution_repository.update_task_status(
            conn, tenant_id=tenant_id, task_id=task["id"], expected_revision=task["revision"],
            new_status="EXECUTING", fence_token=fence,
        )

        attempt_id = _new_id()
        execution_repository.record_attempt(
            conn, tenant_id=tenant_id, attempt_id=attempt_id, task_id=task["id"],
            attempt_no=execution_repository.next_attempt_no(conn, tenant_id=tenant_id, task_id=task["id"]),
            attempt_kind="DISPATCH", fence_token=fence, request_hash=task["request_hash"], started_at=now,
        )
        transport = "RESPONSE_RECEIVED"
        try:
            delivered = notifier()
        except (TimeoutError, ConnectionError) as exc:
            transport = "TIMEOUT" if isinstance(exc, TimeoutError) else "CONNECTION_RESET"
            delivered = None
        if delivered is True:
            outcome, status = "SUCCEEDED", "DONE"
        elif delivered is False:
            outcome, status = "FAILED", "FAILED"
        else:
            if transport == "RESPONSE_RECEIVED":
                transport = "PARSE_ERROR"
            outcome, status = "UNKNOWN", "UNKNOWN"

        execution_repository.append_observation(
            conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now,
            transport_result=transport, outcome=outcome,
            evidence_ref=f"notifier:{business_key}" if delivered is True else None,
        )
        task = execution_repository.update_task_status(
            conn, tenant_id=tenant_id, task_id=task["id"], expected_revision=task["revision"],
            new_status=status, fence_token=fence,
        )
        if status != "DONE":
            reason = (f"{channel} 通知結果未知，查核原操作後再決定是否補送" if status == "UNKNOWN"
                      else f"{channel} 通知失敗，只重送通知，不影響已成功的預訂與付款")
            work_repository.create_escalation_if_absent(
                conn, tenant_id=tenant_id, escalation_id=_new_id(), work_id=work_id, task_id=task["id"],
                reason=reason, owner=SYSTEM_ACTOR, due_at=_add_seconds(now, 3600),
            )
        execution_repository.release_lease(conn, tenant_id=tenant_id, task_id=task["id"], fence_token=fence)
        return task

    # -- internals -------------------------------------------------------

    def _assert_dispatch_approval(self, conn, *, tenant_id: str, task: dict[str, Any], now: str) -> None:
        """Recheck the immutable decision/approval projection immediately
        before dispatch.  A UI flag or stale approval cannot authorize I/O.
        """
        approval_id = task["request_snapshot"].get("approval_id")
        if is_at_or_before(task["request_snapshot"]["expires_at"], now):
            self._assert_booking_binding(conn, tenant_id, task)
            raise _RequoteRequired("booking approval is expired, revoked, or unavailable")
        if not _is_uuid(approval_id) or not approval_repository.approval_is_effective(
            conn, tenant_id=tenant_id, approval_id=str(approval_id), now=now
        ):
            raise WorkPhaseMismatchError("booking approval is expired, revoked, or unavailable")
        payload = self._assert_booking_binding(conn, tenant_id, task)
        # 先於報價來源核對。來源暫時不可用時，過期需求的任務仍須取消而不是留待重試。
        if not booking_demand_is_current(conn, tenant_id, payload):
            raise _RequoteRequired("booking demand revision changed, new quote required")
        self._require_dispatchable_quote(tenant_id, payload, now)

    def _assert_booking_binding(self, conn, tenant_id, task):
        snapshot = task["request_snapshot"]
        approval_id = snapshot.get("approval_id")
        if not _is_uuid(approval_id):
            raise WorkPhaseMismatchError("invalid booking approval reference")
        approval = approval_repository.get_approval_record(conn, tenant_id=tenant_id, approval_id=approval_id)
        if approval is None or approval["payload_hash"] != canonical_json.payload_hash(approval["approved_payload"]):
            raise WorkPhaseMismatchError("booking approval payload integrity check failed")
        if canonical_json.payload_hash(approval["scope_manifest"]) != canonical_json.payload_hash(
                approval["approved_payload"].get("manifest_items")):
            raise WorkPhaseMismatchError("booking approval scope no longer matches the task")
        payload = approval["approved_payload"]
        subject = payload.get("subject")
        if (not subject or subject.get("actor_kind") != "CUSTOMER" or not subject.get("actor_id")
                or subject != approval["approved_by"] or subject != snapshot.get("subject")
                or not payload.get("case_id") or payload["case_id"] != snapshot.get("case_id")):
            raise WorkPhaseMismatchError("booking subject or case does not match approval")
        if str(approval["decision_id"]) != str(snapshot.get("decision_id")):
            raise WorkPhaseMismatchError("booking approval decision does not match the task")
        if (str(payload.get("work_id")) != str(task["work_id"])
                or payload.get("operation") != task["operation"]
                or payload.get("service_or_policy_version") != "booking-v1"
                or task["postcondition_version"] != "booking-v1"
                or _hash_snapshot(task["postcondition"]) != _hash_snapshot({"booking_confirmed_with_evidence": True})):
            raise WorkPhaseMismatchError("booking approval payload no longer binds the task request")

        self._require_booking_source(tenant_id, payload)
        if payload.get("approval_id") != approval_id:
            raise WorkPhaseMismatchError("booking approval no longer binds the task request")
        expected = _booking_snapshot(payload, approval["decision_id"])
        refs = snapshot.get("required_consent_refs")
        if (not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], dict)
                or refs[0].get("tenant_id") != tenant_id):
            raise WorkPhaseMismatchError("booking consent missing or foreign")
        expected["required_consent_refs"] = refs
        if (canonical_json.payload_hash(expected["manifest_items"]) != canonical_json.payload_hash(approval["scope_manifest"])
                or target_hash(expected) != payload.get("confirmation_target_hash")
                or task["request_hash"] != canonical_json.payload_hash(expected)
                or task["request_hash"] != canonical_json.payload_hash(snapshot)):
            raise WorkPhaseMismatchError("booking approval no longer binds the task request")

        return payload

    def _require_booking_source(self, tenant_id, payload):
        quote = payload.get("quote")
        if not isinstance(quote, dict) or quote.get("kind") not in ("experience", "lodging", "transport", "ticket", "travel_service"):
            raise WorkPhaseMismatchError("no booking.create dispatch adapter for this quote")
        inventory = quote.get("inventory_source")
        source = inventory.get("account") if isinstance(inventory, dict) else None
        if (payload.get("tenant_id") != tenant_id or not isinstance(source, dict)
                or inventory.get("tenant_id") != tenant_id or source.get("tenant_id") != tenant_id
                or booking_account(self._connector, tenant_id)[0] != source.get("id")):
            raise WorkPhaseMismatchError("booking connector account mismatch")

    def _require_dispatchable_quote(self, tenant_id, payload, now):
        quote = payload["quote"]
        booking_provider.check_writer(self._connector, quote, _require_single_session_write)
        try:
            matches = self.catalog.matches_snapshot(
                tenant_id, quote, payload["party_size"], now, payload["expires_at"],
            )
        except Unavailable as exc:
            raise WorkPhaseMismatchError("quote unavailable or expired") from exc
        if (not matches or payload["total_amount_minor_units"] != quote["total_amount_minor_units"]
                or payload["currency"] != quote["currency"] or payload["tenant_id"] != tenant_id):
            raise _RequoteRequired("quote changed, new consent required")

    def revise_booking(self, conn, *, tenant_id, work_id, task_id, product_id, party_size,
                       principal, decision_expires_at, now, expected_demand_revision):
        """先撤銷同案未送意圖。替代方案不可售時仍提交撤銷，已送則交查核。"""
        work = _require_work(conn, tenant_id=tenant_id, work_id=work_id)
        if work["work_type"] != "BOOKING":
            raise WorkPhaseMismatchError("revision requires a booking Work")
        approval_repository.lock_authority(conn, tenant_id)
        reason = "旅客要求修訂，原報價不再適用"
        cancelled = self.cancel_booking(conn, tenant_id=tenant_id, work_id=work_id,
                                        task_id=task_id, reason=reason, now=now)
        snapshot = cancelled["task"]["request_snapshot"]
        approval_repository.revoke_approval(
            conn, tenant_id=tenant_id, revocation_id=_new_id(), approval_id=snapshot["approval_id"],
            revoked_by=principal, reason=reason, effective_at=now,
        )
        try:
            replacement = self.accept_order(
                conn, tenant_id=tenant_id, case_id=str(work["case_id"]), product_id=product_id,
                party_size=party_size, principal=principal, decision_expires_at=decision_expires_at, now=now,
                expected_owner_revision=cancelled["task"]["owner_revision"],
                expected_demand_revision=expected_demand_revision,
            )
        except Unavailable:
            return {"cancelled": cancelled, "replacement": None}
        return {"cancelled": cancelled, "replacement": replacement}

    def _apply_dispatch_result(
        self, conn, *, tenant_id: str, work_id: str, task: dict[str, Any], attempt_id: str,
        result: OperationResult, now: str, fence_token: int,
    ) -> dict[str, Any]:
        if isinstance(result, (Pending, Unknown)):
            pending = isinstance(result, Pending)
            evidence = (next(iter(result.evidence_refs), None) if pending else result.dispatch_evidence_ref)
            execution_repository.append_observation(
                conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now,
                transport_result="RESPONSE_RECEIVED", outcome=result.status,
                external_ref=result.external_reference, evidence_ref=evidence,
            )
            task, work = self._mark_unknown(
                conn, tenant_id=tenant_id, work_id=work_id, task=task, now=now, fence_token=fence_token,
                next_check_at=(result.next_check_at if pending else None) or _add_seconds(now, 60),
                pending=pending or task["status"] == "WAITING", external_ref=result.external_reference,
                token=result.reconciliation_token,
            )
            return {"task": task, "work": work, "outcome": "PENDING" if task["status"] == "WAITING" else "UNKNOWN"}
        if isinstance(result, Succeeded):
            execution_repository.append_observation(
                conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now,
                transport_result="RESPONSE_RECEIVED", outcome="SUCCEEDED", external_ref=result.external_reference,
                evidence_ref=result.evidence_refs[0],
            )
            out = self._complete_booking(
                conn, tenant_id=tenant_id, work_id=work_id, task=task, external_ref=result.external_reference,
                evidence_ref=result.evidence_refs[0], now=now, fence_token=fence_token,
                source_revision=result.source_revision,
            )
            return {"task": out["task"], "work": out["work"], "evidence": out["evidence"], "outcome": "SUCCEEDED"}
        if isinstance(result, Failed):
            execution_repository.append_observation(
                conn, tenant_id=tenant_id, attempt_id=attempt_id, sequence=1, observed_at=now,
                transport_result="RESPONSE_RECEIVED", outcome="FAILED",
                evidence_ref=result.evidence_refs[0] if result.evidence_refs else None,
            )
            task2, work2 = self._fail_booking(
                conn, tenant_id=tenant_id, work_id=work_id, task=task, message=result.message, now=now,
                fence_token=fence_token,
            )
            return {"task": task2, "work": work2, "outcome": "FAILED"}
        raise TypeError(f"unhandled OperationResult from booking.create/lookup: {result!r}")

    def _payment_context(self, conn, tenant, task_id):
        task = execution_repository.get_execution_task(conn, tenant_id=tenant, task_id=task_id)
        if not task:
            raise TaskNotFoundError("no booking task")
        _require_booking_root(task)
        snapshot = self._assert_booking_binding(conn, tenant, task)
        route = snapshot["quote"]["terms"].get("payment")
        if not route:
            raise WorkPhaseMismatchError("no payment handoff for booking")
        payment.check_account(self._payment_provider, tenant, route)
        order = fulfillment_repository.lock_payment_order(conn, tenant_id=tenant, task=task)
        return task, order, route

    def payment_handoff(self, conn, *, tenant_id, task_id):
        task, order, _ = self._payment_context(conn, tenant_id, task_id)
        if (order["status"] not in ("PENDING", "CONFIRMED") or task["status"] not in ("DONE", "WAITING")
                or order["payment_status"] != "NOT_REQUESTED"
                or order["supplier_booking_status"] not in ("PENDING", "CONFIRMED")):
            raise WorkPhaseMismatchError("payment handoff not available")
        return payment.handoff(task["request_snapshot"])

    def process_payment_return(self, *, tenant_id, task_id, now):
        with self._worker_transaction(tenant_id) as conn:
            task, order, route = self._payment_context(conn, tenant_id, task_id)
            if order["payment_status"] == "CAPTURED":
                return order
        status, result = payment.observe(self._payment_provider, tenant_id, task["request_snapshot"])
        with self._worker_transaction(tenant_id) as conn:
            current, order, route = self._payment_context(conn, tenant_id, task_id)
            _require_same_booking(task, current)
            if order["payment_status"] == "CAPTURED":
                return order
            scope = dict(tenant_id=tenant_id, work_id=current["work_id"])
            environment = {"test": "MOCK", "sandbox": "SANDBOX", "production": "PRODUCTION"}[route["environment"]]
            order = fulfillment_repository.record_payment_lookup(
                conn, tenant_id=tenant_id, order=order, account=route["account_id"], environment=environment,
                status=status, transaction_id=result.external_reference if status == "CAPTURED" else None,
            )
            work_repository.append_work_event(
                conn, **scope, event_type="payment.checked", schema_version="1.0", occurred_at=now,
                payload=dict(order_id=order["id"], status=status, task_id=task_id,
                             external_ref=getattr(result, "external_reference", None),
                             evidence_refs=getattr(result, "evidence_refs", ())),
            )
            payment.track(conn, tenant_id, current, order, now, SYSTEM_ACTOR)
            if status == "CAPTURED":
                work_repository.create_completion_evidence(
                    conn, **scope, evidence_id=_new_id(), task_id=task_id, evidence_type="PAYMENT_CAPTURE",
                    environment=environment, source_account=route["account_id"], external_ref=result.external_reference,
                    observed_at=result.observed_at, verified_at=now, verifier_version=VERIFIER_VERSION,
                    payload_ref=result.evidence_refs[0],
                )
                if current["status"] == "FAILED":
                    self._paid_without_supply(conn, current, now)
                elif order["supplier_booking_status"] == "CONFIRMED" and order["status"] == "CONFIRMED":
                    work = _require_work(conn, **scope)
                    evidence = next(e for e in work_repository.list_completion_evidence(conn, **scope)
                                    if e["task_id"] == task_id and e["evidence_type"] == "SUPPLIER_BOOKING_CONFIRMATION"
                                    and e["external_ref"] == order["supplier_booking_external_ref"] and e["verified_at"])
                    self._verify_booking(conn, **scope, work=work, task=current, evidence=evidence, now=now)
            return order

    def _complete_booking(
        self, conn, *, tenant_id: str, work_id: str, task: dict[str, Any], external_ref: str, evidence_ref: str,
        now: str, fence_token: int, source_revision: str | None = None,
    ) -> dict[str, Any]:
        account_id, environment = booking_account(self._connector, tenant_id)
        task = execution_repository.update_task_status(
            conn, tenant_id=tenant_id, task_id=task["id"], expected_revision=task["revision"], new_status="DONE",
            fence_token=fence_token, next_run_at=None,
        )
        order = fulfillment_repository.update_order_supplier_booking(
            conn, tenant_id=tenant_id, order_id=task["request_snapshot"]["order_id"],
            supplier_booking_status="CONFIRMED", external_ref=external_ref,
            connector_account_id=account_id,
        )
        evidence = work_repository.create_completion_evidence(
            conn, tenant_id=tenant_id, evidence_id=_new_id(), work_id=work_id, task_id=task["id"],
            evidence_type="SUPPLIER_BOOKING_CONFIRMATION", environment=environment, external_ref=external_ref,
            source_account=account_id,
            observed_at=now, verifier_version=VERIFIER_VERSION, source_revision=source_revision,
            verified_at=now, payload_ref=evidence_ref,
        )
        work = _require_work(conn, tenant_id=tenant_id, work_id=work_id)
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=work_id, event_type="execution.verified", schema_version="1.0",
            payload={"task_id": task["id"], "external_ref": external_ref}, occurred_at=now,
        )
        if "payment" in task["request_snapshot"]["quote"]["terms"]:
            payment.track(conn, tenant_id, task, order, now, SYSTEM_ACTOR)
            if order["payment_status"] != "CAPTURED":
                work = work_repository.update_work_status(
                    conn, tenant_id=tenant_id, work_id=work_id, expected_revision=work["revision"],
                    new_status="VERIFYING",
                )
                return {"task": task, "work": work, "evidence": evidence}
        return self._verify_booking(conn, tenant_id=tenant_id, work_id=work_id, task=task,
                                    work=work, evidence=evidence, now=now)

    def _verify_booking(self, conn, *, tenant_id, work_id, task, work, evidence, now):
        conditions = work["completion_conditions"]
        for condition in conditions:
            if condition.get("condition_id") == "booking_confirmed":
                condition["satisfied"] = True
                condition["evidence_ref"] = evidence["id"]
        work = work_repository.update_work_status(
            conn, tenant_id=tenant_id, work_id=work_id, expected_revision=work["revision"], new_status="VERIFYING",
            completion_conditions=conditions,
        )
        if self._delivery is not None:
            from services.delivery.orders import plan_order

            order_id = task["request_snapshot"]["order_id"]
            order = fulfillment_repository.get_order(conn, tenant_id=tenant_id, order_id=order_id)
            try:
                with conn.transaction():
                    notices = self._delivery.plan(conn, tenant_id=tenant_id, work=work, order=order)
                    plan_order(conn, tenant_id=tenant_id, work_id=work_id, order_id=order_id, notices=notices)
            except (ValueError, LookupError, TimeoutError, ConnectionError):
                # 來源缺漏不回滾供應商成功，也不能推定沒有必要通知。
                work_repository.append_work_event(
                    conn, tenant_id=tenant_id, work_id=work_id, event_type="notification.plan_pending",
                    schema_version="1.0", payload={"order_id": order_id, "task_id": task["id"]}, occurred_at=now,
                )
                work_repository.create_escalation_if_absent(
                    conn, tenant_id=tenant_id, escalation_id=_new_id(), work_id=work_id, task_id=task["id"],
                    reason="訂單已確認，待核對通知計畫與聯絡方式", owner=SYSTEM_ACTOR, due_at=_add_seconds(now, 3600),
                )
                return {"task": task, "work": work, "evidence": evidence}
        # 舊版 v1 只有原完成條件。現行訂位契約另含據點通知與供應責任。
        if work["completion_contract_version"] == "booking-completion-v1":
            obligations = work_repository.list_outstanding_obligations(conn, tenant_id=tenant_id, work_id=work_id)
            if any(obligations.values()):
                return {"task": task, "work": work, "evidence": evidence}
        refs = list(dict.fromkeys(c.get("evidence_ref") for c in conditions))
        verified = {evidence["id"]}
        if not verified.issuperset(refs):
            verified |= verified_supply_ids(
                work_repository.list_completion_evidence(conn, tenant_id=tenant_id, work_id=work_id))
        if not booking_conditions_met(conditions, verified):
            return {"task": task, "work": work, "evidence": evidence}
        work = work_repository.update_work_status(
            conn, tenant_id=tenant_id, work_id=work_id, expected_revision=work["revision"], new_status="COMPLETED",
            completion_record={
                "evidence_refs": [{"tenant_id": tenant_id, "id": i} for i in refs],
                "verifier_version": VERIFIER_VERSION, "completed_at": now,
                "completion_contract_version": work["completion_contract_version"],
            },
        )
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=work_id, event_type="work.completed", schema_version="1.0",
            payload={"evidence_id": evidence["id"]}, occurred_at=now,
        )
        return {"task": task, "work": work, "evidence": evidence}

    def _paid_without_supply(self, conn, task, now):
        scope = dict(tenant_id=task["tenant_id"], work_id=task["work_id"])
        work = _require_work(conn, **scope)
        return work_repository.update_work_status(
            conn, **scope, expected_revision=work["revision"], new_status="PARTIAL",
            partial_summary=dict(completed_items=["payment.capture"], as_of=now,
                                 incomplete_items=[dict(item="booking.create", reason=payment.REASON)]),
        )

    def _fail_booking(
        self, conn, *, tenant_id: str, work_id: str, task: dict[str, Any], message: str, now: str, fence_token: int,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        task = execution_repository.update_task_status(
            conn, tenant_id=tenant_id, task_id=task["id"], expected_revision=task["revision"], new_status="FAILED",
            fence_token=fence_token, next_run_at=None,
        )
        if "payment" in task["request_snapshot"]["quote"]["terms"]:
            order = fulfillment_repository.mark_supplier_rejected(
                conn, tenant_id=tenant_id, order_id=task["request_snapshot"]["order_id"],
                account=booking_account(self._connector, tenant_id)[0],
            )
            if order["payment_status"] == "CAPTURED":
                payment.track(conn, tenant_id, task, order, now, SYSTEM_ACTOR)
                return task, self._paid_without_supply(conn, task, now)
        work = _require_work(conn, tenant_id=tenant_id, work_id=work_id)
        work = work_repository.update_work_status(
            conn, tenant_id=tenant_id, work_id=work_id, expected_revision=work["revision"], new_status="FAILED",
            failure={"reason": message, "irreversible_effects_resolved": True},
        )
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=work_id, event_type="work.failed", schema_version="1.0",
            payload={"task_id": task["id"], "reason": message}, occurred_at=now,
        )
        return task, work

    def _mark_unknown(
        self, conn, *, tenant_id: str, work_id: str, task: dict[str, Any], now: str, fence_token: int,
        next_check_at: str, pending=False, external_ref=None, token=None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        task = execution_repository.update_task_status(
            conn, tenant_id=tenant_id, task_id=task["id"], expected_revision=task["revision"], new_status="WAITING" if pending else "UNKNOWN",
            fence_token=fence_token, next_run_at=next_check_at,
        )
        fulfillment_repository.update_order_supplier_booking(
            conn, tenant_id=tenant_id, order_id=task["request_snapshot"]["order_id"],
            supplier_booking_status="PENDING" if pending else "UNKNOWN", external_ref=external_ref,
            connector_account_id=booking_account(self._connector, tenant_id)[0],
        )
        work = _require_work(conn, tenant_id=tenant_id, work_id=work_id)
        work = work_repository.update_work_status(
            conn, tenant_id=tenant_id, work_id=work_id, expected_revision=work["revision"], new_status="WAITING_EXTERNAL",
            waiting_external={
                "task_refs": [{"tenant_id": tenant_id, "id": task["id"]}],
                "waiting_reason": "KNOWN_PENDING" if pending else "RESULT_UNKNOWN",
                "responsible": SYSTEM_ACTOR,
            },
        )
        work_repository.append_work_event(
            conn, tenant_id=tenant_id, work_id=work_id, event_type="execution.pending" if pending else "execution.result_unknown", schema_version="1.0",
            payload={"task_id": task["id"], "reconciliation_token": token}, occurred_at=now,
        )
        return task, work
