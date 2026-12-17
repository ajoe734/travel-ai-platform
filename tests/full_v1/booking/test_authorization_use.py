"""FV1-BOOKING-DEV-5 介面重現。只替換儲存、時鐘與外部來源。"""
from datetime import datetime, timezone
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from services.authorization.errors import AuthorizationError
from services.authorization.policy import Authority
from services.authorization.repository import PostgresAuthorizationRepository, ref
from services.authorization.service import AuthorizationService
from tests.full_v1.booking.test_quote_revision import TENANT, approve, make_pending_booking


def probe_root_binding():
    """獨立執行基線失敗案例，模擬 repository 無法證明 PostgreSQL 欄值。"""
    with pytest.MonkeyPatch.context() as changes, patch.object(
        AuthorizationService, "consume_authorization_use",
        autospec=True, side_effect=AuthorizationService.consume_authorization_use,
    ) as consume:
        _, _, _, _, task, record = approve(make_pending_booking(changes), changes)
        assert task["operation"] == "booking.create"
        assert record["approved_by"]["actor_kind"] == "CUSTOMER"
        assert consume.call_count == 1, f"consume_authorization_use 次數為 {consume.call_count}"


def test_customer_decision_cannot_be_reused_as_merchant_approval(monkeypatch):
    _, conn, _, _, pending = make_pending_booking(monkeypatch)
    conn.execute.reset_mock()
    repo = PostgresAuthorizationRepository(conn, tenant_id=TENANT, authority=Mock(spec=Authority))
    with pytest.raises(AuthorizationError) as rejected:
        repo.put_decision(dict(pending, work_id=ref(TENANT, pending["work_id"])))
    assert rejected.value.code == "AUTHORIZATION_SCOPE_MISMATCH"
    conn.execute.assert_not_called()


def test_customer_consent_alone_cannot_issue_booking_authorization(monkeypatch):
    _, conn, _, _, task, record = approve(make_pending_booking(monkeypatch), monkeypatch)
    repo = PostgresAuthorizationRepository(conn, tenant_id=TENANT, authority=Mock(spec=Authority))
    now = record["approved_at"]
    conn.execute.return_value.fetchone.return_value = (datetime.fromisoformat(now).astimezone(timezone.utc),)
    with pytest.raises(AuthorizationError) as rejected:
        AuthorizationService(repo).issue_execution_authorization(
            tenant_id=TENANT, work_id=ref(TENANT, task["work_id"]),
            root_business_key=task["business_key"], capabilities=[task["operation"]],
            manifest=record["scope_manifest"], consent_refs=[ref(TENANT, uuid4())],
            issued_at=now, now=now,
        )
    assert rejected.value.code == "POLICY_APPROVAL_REQUIRED"


@pytest.mark.parametrize("stage", ["read", "claim"])
@pytest.mark.parametrize("field,value", [
    ("business_key", "booking.create:another-quote"),
    ("parent_task_id", "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaad"),
    ("kind", "GROUP"),
])
def test_dispatch_rejects_wrong_booking_root(monkeypatch, stage, field, value):
    from services.fulfillment.errors import WorkPhaseMismatchError
    from tests.full_v1.booking.quote_revision_cases import SENT_AT

    svc, conn, connector, execution, task, _ = approve(make_pending_booking(monkeypatch), monkeypatch)
    if stage == "read":
        task[field] = value
    claimed = dict(task, status="EXECUTING", lease_fence_token=1)
    claimed[field] = value
    execution.claim_new_task_for_dispatch.return_value = claimed
    with pytest.raises(WorkPhaseMismatchError, match="booking root"):
        svc.dispatch_booking(
            conn, tenant_id=TENANT, task_id=task["id"], holder="worker", now=SENT_AT,
            simulate_crash_after_external=True,
        )
    if stage == "read":
        execution.claim_new_task_for_dispatch.assert_not_called()
    execution.record_attempt.assert_not_called()
    connector.create_booking.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "owner", "quote", "principal", "case"])
def test_dispatch_requires_current_booking_resources(monkeypatch, fault):
    from services.fulfillment.errors import WorkPhaseMismatchError
    from tests.full_v1.booking.quote_revision_cases import SENT_AT

    svc, conn, connector, execution, task, record = approve(make_pending_booking(monkeypatch), monkeypatch)
    quote = record["approved_payload"]["quote"]
    if fault == "quote":
        quote = dict(quote, currency="USD")
    conn.execute.return_value.fetchall.return_value = [] if fault == "missing" else [
        (1 if fault == "owner" else 0, quote, task["request_snapshot"]["quote_hash"],
         {} if fault == "principal" else record["approved_by"],
         uuid4() if fault == "case" else record["approved_payload"]["case_id"])
    ]
    execution.claim_new_task_for_dispatch.return_value = dict(task, status="EXECUTING", lease_fence_token=1)
    with pytest.raises(WorkPhaseMismatchError, match="booking resources|booking subject"):
        svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker",
                             now=SENT_AT, simulate_crash_after_external=True)
    execution.record_attempt.assert_not_called()
    connector.create_booking.assert_not_called()


@pytest.mark.parametrize("option", ["approve", "decline"])
def test_other_customer_cannot_resolve_booking(monkeypatch, option):
    from services.fulfillment import service
    from services.fulfillment.errors import WorkPhaseMismatchError
    from tests.full_v1.booking.quote_revision_cases import ACCEPTED_AT

    svc, conn, connector, execution, decision = make_pending_booking(monkeypatch)
    reject = Mock()
    monkeypatch.setattr(service.approval_repository, "reject_decision", reject)
    with pytest.raises(WorkPhaseMismatchError, match="booking subject"):
        svc.approve_consent(
            conn, tenant_id=TENANT, work_id=decision["work_id"], decision_id=decision["decision_id"],
            expected_revision=1, selected_option_id=option,
            approved_by={"actor_kind": "CUSTOMER", "actor_id": str(uuid4())},
            verified_actor_ref="another-customer", approved_at=ACCEPTED_AT, now=ACCEPTED_AT,
            scope_manifest=[{"item_id": "booking", "operation": "booking.create"}],
        )
    reject.assert_not_called()
    service.approval_repository.approve_decision.assert_not_called()
    execution.create_execution_task.assert_not_called()
    connector.create_booking.assert_not_called()


def test_dispatch_rejects_replaced_customer(monkeypatch):
    from services.fulfillment.errors import WorkPhaseMismatchError
    from tests.full_v1.booking.quote_revision_cases import SENT_AT

    svc, conn, connector, execution, task, record = approve(make_pending_booking(monkeypatch), monkeypatch)
    record["approved_by"] = dict(record["approved_by"], actor_id=str(uuid4()))
    execution.claim_new_task_for_dispatch.return_value = dict(task, status="EXECUTING", lease_fence_token=1)
    with pytest.raises(WorkPhaseMismatchError, match="booking subject"):
        svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker",
                             now=SENT_AT, simulate_crash_after_external=True)
    execution.record_attempt.assert_not_called()
    connector.create_booking.assert_not_called()


@pytest.mark.parametrize("fault", ["extra_parameter", "version", "condition", "claim_version", "claim_condition", "claim_numeric", "scope"])
def test_dispatch_rejects_unapproved_booking_content(monkeypatch, fault):
    from services.authorization.canonical_json import payload_hash
    from services.fulfillment.errors import WorkPhaseMismatchError
    from tests.full_v1.booking.quote_revision_cases import SENT_AT

    svc, conn, connector, execution, task, record = approve(make_pending_booking(monkeypatch), monkeypatch)
    claimed = dict(task, status="EXECUTING", lease_fence_token=1)
    changed = claimed if fault.startswith("claim_") else task
    if fault == "extra_parameter":
        changed["request_snapshot"] = dict(task["request_snapshot"], extra="USD")
        changed["request_hash"] = payload_hash(changed["request_snapshot"])
        claimed.update(request_snapshot=changed["request_snapshot"], request_hash=changed["request_hash"])
    elif fault == "scope":
        record["scope_manifest"][0]["account"] = "another-account"
    elif fault == "claim_numeric":
        changed["postcondition"] = {"booking_confirmed_with_evidence": 1}
    elif fault.endswith("version"):
        changed["postcondition_version"] = "booking-v2"
    else:
        changed["postcondition"] = {"booking_confirmed_with_evidence": False}
    execution.claim_new_task_for_dispatch.return_value = claimed
    with pytest.raises(WorkPhaseMismatchError, match="booking"):
        svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker",
                             now=SENT_AT, simulate_crash_after_external=True)
    if not fault.startswith("claim_"):
        execution.claim_new_task_for_dispatch.assert_not_called()
    execution.record_attempt.assert_not_called()
    connector.create_booking.assert_not_called()


def test_booking_request_pinned_before_confirmation(monkeypatch):
    from services.authorization import canonical_json, schema_validation
    from services.authorization.policy import target_hash

    pending = make_pending_booking(monkeypatch)
    display = pending[-1]["display_payload"]
    _, _, _, _, task, approval = approve(pending, monkeypatch)
    snapshot = task["request_snapshot"]
    assert task["request_hash"] == canonical_json.payload_hash(snapshot)
    assert snapshot["root_business_key"] == task["business_key"]
    assert snapshot["work_id"] == ref(TENANT, task["work_id"])
    assert snapshot["target_id"] == ref(TENANT, display["quote_id"])
    assert snapshot["approval_id"] == display["approval_id"] == approval["approval_id"]
    assert snapshot["work_revision"] == 3
    assert snapshot["quote"] == display["quote"]
    assert target_hash(snapshot) == display["confirmation_target_hash"]
    item, = snapshot["manifest_items"]
    assert approval["scope_manifest"] == snapshot["manifest_items"] == display["manifest_items"]
    schema_validation.validate("ManifestItem", item)
    assert item["resource_ref"] == snapshot["target_id"]
    assert item["account"] == display["quote"]["inventory_source"]["account"]["id"]
    assert item["amount"] == dict(amount_minor_units=display["total_amount_minor_units"],
                                  currency=display["currency"],
                                  currency_scale_ref=display["quote"]["currency_scale_ref"])


def test_takeover_before_consent_prevents_task(monkeypatch):
    from services.fulfillment.errors import WorkPhaseMismatchError

    booking = make_pending_booking(monkeypatch)
    _, conn, connector, execution, _ = booking
    conn.execute.side_effect = None
    conn.execute.return_value.fetchone.return_value = None
    with pytest.raises(WorkPhaseMismatchError, match="owner revision"):
        approve(booking, monkeypatch)
    execution.create_execution_task.assert_not_called()
    connector.create_booking.assert_not_called()


def test_root_binding():
    probe_root_binding()


def test_missing_merchant_policy_cannot_create_root(monkeypatch):
    pending = make_pending_booking(monkeypatch)
    execution = pending[3]
    execution.auth_repo.find_covering_grant.return_value = None
    with pytest.raises(AuthorizationError) as rejected:
        approve(pending, monkeypatch)
    assert rejected.value.code == "POLICY_APPROVAL_REQUIRED"
    execution.create_execution_task.assert_not_called()


@pytest.mark.parametrize("fault", ["missing", "foreign", "stale", "revoked", "expired", "customer_revoked", None])
def test_dispatch_requires_bound_use_and_active_grant(monkeypatch, fault):
    from services.fulfillment.errors import WorkPhaseMismatchError
    from tests.full_v1.booking.quote_revision_cases import SENT_AT

    svc, conn, connector, execution, task, _ = approve(make_pending_booking(monkeypatch), monkeypatch)
    repo = execution.auth_repo
    use = repo.get_authorization_use.return_value
    if fault == "missing":
        task["authorization_use_id"] = None
    elif fault == "foreign":
        use["root_task_id"]["tenant_id"] = str(uuid4())
    elif fault == "stale":
        use["request_hash"] = "0" * 64
    elif fault == "revoked":
        repo.get_grant.return_value = None
    elif fault == "expired":
        repo.get_grant.return_value["expiry"] = SENT_AT
    elif fault == "customer_revoked":
        repo.is_approval_effective.return_value = False
    execution.claim_new_task_for_dispatch.return_value = dict(task, status="EXECUTING", lease_fence_token=1)
    expected = (AuthorizationError, WorkPhaseMismatchError) if fault else RuntimeError
    with pytest.raises(expected):
        svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker",
                             now=SENT_AT, simulate_crash_after_external=True)
    assert repo.mark_dispatched.call_count == execution.record_attempt.call_count == int(not fault)
    assert connector.create_booking.call_count == int(not fault)


def test_unconfigured_authority_stops_before_customer_approval(monkeypatch):
    from services.fulfillment import service
    from services.fulfillment.booking_authority import booking_authorization
    from services.fulfillment.errors import WorkPhaseMismatchError

    pending = make_pending_booking(monkeypatch)
    monkeypatch.setattr(service, "booking_authorization", booking_authorization)
    with pytest.raises(WorkPhaseMismatchError, match="authority unavailable"):
        approve(pending, monkeypatch)
    service.approval_repository.approve_decision.assert_not_called()
    pending[3].create_execution_task.assert_not_called()
