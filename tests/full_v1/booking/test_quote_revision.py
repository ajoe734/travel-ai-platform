"""FV1-BOOKING 報價修訂、批准投影與未送意圖。儲存 I/O 由測試替換。"""
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta
from unittest.mock import MagicMock, Mock, call

import pytest

from tests.full_v1.booking.test_quote_availability import account, catalog_for
from connectors.idempotency import request_hash
from connectors.mocks.experience_reservation import ExperienceReservationMock
from services.authorization import canonical_json
from services.authorization.temporal import parse_timestamp
from services.fulfillment import service
from services.fulfillment.errors import TaskAlreadyDispatchedError, WorkPhaseMismatchError
from tests.full_v1.booking.quote_revision_cases import (
    ACCEPTED_AT, CASES, EXPIRES_AT, ORIGINAL, SENT_AT,
)

TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ACTOR = {"actor_kind": "CUSTOMER", "actor_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaab"}
BY_NAME = {case.name: case for case in CASES}


def authorization_storage(monkeypatch, execution):
    from uuid import uuid4
    from services.authorization.service import AuthorizationService

    repo = MagicMock()
    grant = dict(id=str(uuid4()), capabilities=["booking.create"], expiry=EXPIRES_AT)
    repo.find_covering_grant.return_value = repo.get_grant.return_value = grant
    repo.record_consent.return_value = dict(id=str(uuid4()))
    repo.validate_issue.return_value = None
    repo.get_authorization_use.return_value = None

    def issue(authorization):
        repo.get_authorization.return_value = authorization

    def bind(tenant, key, use):
        repo.get_authorization_use.return_value = use
        repo.get_idempotency.return_value = dict(result_ref=dict(id=key), request_hash=use["request_hash"])
        row = dict(execution.create_execution_task.call_args.kwargs, status="NEW", revision=1,
                   authorization_use_id=use["id"], manifest_item_id="booking", owner_revision=0)
        row["id"] = row.pop("task_id")
        execution.get_execution_task.return_value = row
        return use, True

    repo.put_authorization.side_effect = issue
    repo.put_authorization_use_if_absent.side_effect = bind
    monkeypatch.setattr(service, "booking_authorization", lambda *args: AuthorizationService(repo))
    execution.auth_repo = repo


def make_pending_booking(monkeypatch):
    conn = MagicMock()
    def query(sql, *args):
        if "FROM conversation_event" in sql:
            return receipts
        return owner if "FROM case_record" in sql else records

    receipts = MagicMock()
    receipts.fetchall.return_value = []  # 非渠道任務沒有主線受理事件
    conn.execute.side_effect = query
    owner = MagicMock()
    owner.fetchone.return_value = (1,)  # 案件的現行需求版本
    records = conn.execute.return_value
    records.fetchone.return_value = None  # 無撤回紀錄
    source = ExperienceReservationMock({ORIGINAL.session_id: ORIGINAL.availability}, account=account(TENANT))
    # 能力描述讀取不做 I/O。保留原方法，呼叫追蹤只記錄供應商 I/O。
    connector = Mock(wraps=source, account=source.account, describe_capability=source.describe_capability,
                     ensure_capability=source.ensure_capability)
    catalog = catalog_for(TENANT, source, ORIGINAL.session_id)
    svc = service.FulfillmentService(connector, catalog=catalog, worker_connection_factory=lambda: conn)
    work, execution = Mock(), Mock()
    authorization_storage(monkeypatch, execution)
    monkeypatch.setattr(service, "work_repository", work)
    monkeypatch.setattr(service, "execution_repository", execution)
    monkeypatch.setattr(service, "fulfillment_repository", Mock())
    decision = Mock()
    repo = service.approval_repository
    monkeypatch.setattr(repo, "create_decision_request", decision)
    work.create_work.return_value = {"revision": 1}
    svc.accept_order(
        conn, tenant_id=TENANT, case_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaac",
        product_id=ORIGINAL.session_id, party_size=ORIGINAL.party_size,
        principal=ACTOR,
        decision_expires_at=EXPIRES_AT, now="2026-12-01T00:00:00Z", expected_demand_revision=1,
    )
    pending = dict(decision.call_args.kwargs, status="PENDING")
    read_decision = Mock(return_value=pending)
    monkeypatch.setattr(repo, "get_decision_request", read_decision)

    def store_approval(connection, **values):
        assert connection is conn
        assert read_decision.return_value["status"] == "PENDING"
        assert values["tenant_id"] == pending["tenant_id"]
        assert values["decision_id"] == pending["decision_id"]
        assert values["reviewed_revision"] == pending["revision"]
        read_decision.return_value = dict(
            pending, status="APPROVED", selected_option_id=values["selected_option_id"],
        )

    approval = Mock(side_effect=store_approval)
    monkeypatch.setattr(repo, "approve_decision", approval)
    work.get_work.return_value = {
        "status": "WAITING_DECISION", "revision": 2, "principal": ACTOR,
        "case_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaac",
    }
    return svc, conn, connector, execution, pending


def approve(pending_booking, monkeypatch):
    svc, conn, connector, execution, pending = pending_booking
    repo = service.approval_repository
    approval = repo.approve_decision
    work = service.work_repository
    svc.approve_consent(
        conn, tenant_id=TENANT, work_id=pending["work_id"], decision_id=pending["decision_id"],
        expected_revision=1, selected_option_id="approve", approved_by=ACTOR,
        verified_actor_ref="synthetic-text-confirmation",
        scope_manifest=[{"item_id": "booking", "operation": "booking.create"}],
        approved_at=ACCEPTED_AT, now=ACCEPTED_AT,
    )
    approval.assert_called_once()
    # 模擬兩份獨立儲存的 JSON，改寫批准內容不能連帶改寫展示內容。
    record = deepcopy(approval.call_args.kwargs)
    monkeypatch.setattr(repo, "get_approval_record", Mock(return_value=record))
    task = execution.get_execution_task.return_value
    conn.execute.return_value.fetchall.return_value = [
        (0, deepcopy(record["approved_payload"]["quote"]), task["request_snapshot"]["quote_hash"],
         ACTOR, record["approved_payload"]["case_id"])
    ]
    execution.get_execution_task.return_value = task
    work.get_work.return_value = {"status": "RUNNING", "revision": 3}
    assert record["payload_hash"] == canonical_json.payload_hash(record["approved_payload"])
    assert task["request_hash"] == canonical_json.payload_hash(task["request_snapshot"])
    assert task["business_key"] == "booking.create:" + record["approved_payload"]["quote_id"]
    connector.reset_mock()
    return svc, conn, connector, execution, task, record


@pytest.fixture
def booking(monkeypatch):
    return approve(make_pending_booking(monkeypatch), monkeypatch)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_revision_inputs_and_expected_trace(case):
    original, current = asdict(ORIGINAL), asdict(case.current)
    changed = {key for key in original if original[key] != current[key]}
    assert changed == {
        "date": {"session_id"}, "party": {"party_size"}, "amount": {"unit_price_minor_units"},
        "document_price": {"price_source"}, "unknown_inventory": {"availability"},
        "revised_unsent": {"session_id", "unit_price_minor_units"},
        "revised_unknown": {"session_id", "unit_price_minor_units"},
    }.get(case.name, set())
    assert parse_timestamp(ACCEPTED_AT) < parse_timestamp(SENT_AT) < parse_timestamp(case.now)
    if case.name in ("before_expiry", "at_expiry", "after_expiry"):
        offset = {"before_expiry": -1, "at_expiry": 0, "after_expiry": 1}[case.name]
        assert parse_timestamp(case.now) - parse_timestamp(EXPIRES_AT) == timedelta(microseconds=offset)
    assert case.withdraw_unsent == (case.name in {
        "date", "party", "amount", "at_expiry", "after_expiry", "revised_unsent",
    })
    if case.name in ("document_price", "unknown_inventory"):
        assert case.sale_confirmed is False
    if case.name == "unknown_inventory":
        assert case.current.availability is None
    if case.name == "document_price":
        assert case.current.price_source == "DOCUMENT"
    if case.sent_unknown:
        assert case.current == BY_NAME["revised_unsent"].current
        assert case.expected_calls == ("create_booking", "lookup_booking")
        assert not case.can_dispatch
    elif changed:
        assert not case.can_dispatch and not case.expected_calls
    else:
        assert case.can_dispatch == (parse_timestamp(case.now) < parse_timestamp(EXPIRES_AT))
        assert case.expected_calls == (("create_booking",) if case.can_dispatch else ())


@pytest.mark.parametrize("name", ["unchanged", "before_expiry", "at_expiry", "after_expiry",
                                  "date", "party", "amount"])
def test_dispatch_approval(booking, name):
    svc, conn, connector, execution, task, record = booking
    case = BY_NAME[name]
    args = dict(tenant_id=TENANT, task_id=task["id"], holder="worker", now=case.now)
    if name in ("date", "party"):
        snapshot = task["request_snapshot"]
        snapshot.update(session_id=case.current.session_id, party_size=case.current.party_size)
        task["request_hash"] = canonical_json.payload_hash(snapshot)
    if name == "amount":
        # 改寫已接受總額會破壞原雜湊。
        record["approved_payload"]["total_amount_minor_units"] = str(
            int(case.current.unit_price_minor_units) * case.current.party_size
        )
    if case.can_dispatch:
        execution.claim_new_task_for_dispatch.return_value = dict(
            task, status="EXECUTING", lease_fence_token=1
        )
        # 用既有故障注入點停在 mock 建單後，不推論完成證據已寫入。
        with pytest.raises(RuntimeError, match="simulated process crash after connector success"):
            svc.dispatch_booking(conn, **args, simulate_crash_after_external=True)
        connector.create_booking.assert_called_once_with(
            TENANT, task["business_key"], ORIGINAL.session_id, ORIGINAL.party_size, case.now
        )
    else:
        reason = {"date": "no longer binds", "party": "no longer binds",
                  "amount": "integrity"}.get(name, "expired")
        with pytest.raises(WorkPhaseMismatchError, match=reason):
            svc.dispatch_booking(conn, **args)
        execution.claim_new_task_for_dispatch.assert_not_called()
        execution.record_attempt.assert_not_called()
    assert tuple(c[0] for c in connector.method_calls) == case.expected_calls


def test_cancel_before_dispatch(booking):
    svc, conn, connector, execution, task, _ = booking
    case = BY_NAME["revised_unsent"]
    execution.update_task_status.return_value = dict(task, status="CANCELLED", revision=2)
    cancelled = svc.cancel_booking(
        conn, tenant_id=TENANT, work_id=task["work_id"], task_id=task["id"],
        reason=f"旅客改期至 {case.current.session_id}，須重新接受報價", now=case.now,
    )
    update = execution.update_task_status.call_args.kwargs
    assert (update["task_id"], update["new_status"]) == (task["id"], "CANCELLED")
    execution.get_execution_task.return_value = cancelled["task"]
    result = svc.dispatch_booking(
        conn, tenant_id=TENANT, task_id=task["id"], holder="worker", now=case.now,
    )
    assert result["outcome"] == "CANCELLED_BEFORE_DISPATCH"
    execution.claim_new_task_for_dispatch.assert_not_called()
    execution.record_attempt.assert_not_called()
    assert tuple(c[0] for c in connector.method_calls) == case.expected_calls == ()


def test_unknown_cannot_be_unsent_or_replayed(booking):
    svc, conn, connector, execution, task, _ = booking
    case = BY_NAME["revised_unknown"]
    args = dict(tenant_id=TENANT, task_id=task["id"], holder="worker")
    key, digest = task["business_key"], task["request_hash"]
    running = dict(task, status="EXECUTING", revision=2, lease_fence_token=1)
    unknown = dict(running, status="UNKNOWN", revision=3)
    execution.claim_new_task_for_dispatch.return_value = running
    execution.get_execution_task.side_effect = [task, running]
    execution.update_task_status.return_value = unknown
    sent = svc.dispatch_booking(conn, **args, now=SENT_AT, simulate_timeout=True)
    assert sent["outcome"] == "UNKNOWN"
    assert execution.update_task_status.call_args.kwargs["new_status"] == "UNKNOWN"

    execution.get_execution_task.side_effect = None
    execution.get_execution_task.return_value = sent["task"]
    # 重啟後即使尚未注入來源，也只能按原鍵查核。
    svc = service.FulfillmentService(connector, worker_connection_factory=lambda: conn)
    with pytest.raises(TaskAlreadyDispatchedError):
        svc.cancel_booking(
            conn, tenant_id=TENANT, task_id=task["id"], work_id=task["work_id"],
            reason=f"旅客改期至 {case.current.session_id}", now=case.now,
        )
    with pytest.raises(WorkPhaseMismatchError, match="UNKNOWN"):
        svc.dispatch_booking(conn, **args, now=case.now)

    # 第一次讀回暫時查無紀錄，仍不能推定失敗或再送。
    leased = dict(unknown, lease_fence_token=2)
    execution.acquire_lease.return_value = leased
    execution.get_execution_task.side_effect = [unknown, leased]
    connector.lookup_booking.side_effect = KeyError(key)
    result = svc.reconcile_booking(conn, **args, now=case.now)
    assert result["outcome"] == "STILL_UNKNOWN"
    assert [c.kwargs["new_status"] for c in execution.update_task_status.call_args_list] == [
        "UNKNOWN", "UNKNOWN",
    ]
    assert [(c.kwargs["attempt_kind"], c.kwargs["task_id"], c.kwargs["request_hash"])
            for c in execution.record_attempt.call_args_list] == [
        ("DISPATCH", task["id"], digest), ("RECONCILE", task["id"], digest),
    ]
    assert tuple(c[0] for c in connector.method_calls) == case.expected_calls
    assert connector.method_calls == [
        call.create_booking(TENANT, key, ORIGINAL.session_id, ORIGINAL.party_size, SENT_AT),
        call.lookup_booking(TENANT, key),
    ]


@pytest.mark.parametrize("name", ["date", "party", "amount", "revised_unsent", "unknown_inventory"])
def test_revision_withdraws_previous_intent(booking, name, monkeypatch):
    svc, conn, connector, execution, task, record = booking
    case = BY_NAME[name]
    revised = case.current
    original = deepcopy(record)
    old_quote = deepcopy(service.fulfillment_repository.create_quote_snapshot.call_args.kwargs)
    service.work_repository.get_work.return_value.update(work_type="BOOKING", case_id=old_quote["case_id"])
    execution.update_task_status.return_value = dict(task, status="CANCELLED", revision=2)
    revoke = Mock()
    monkeypatch.setattr(service.approval_repository, "revoke_approval", revoke)
    provider = ExperienceReservationMock({revised.session_id: revised.availability}, account=account(TENANT))
    svc.catalog = catalog_for(TENANT, provider, revised.session_id,
                              amount=int(revised.unit_price_minor_units), revision="v2")
    result = svc.revise_booking(
        conn, tenant_id=TENANT, work_id=task["work_id"], task_id=task["id"],
        product_id=revised.session_id, party_size=revised.party_size, principal=ACTOR,
        decision_expires_at=EXPIRES_AT, now=case.now, expected_demand_revision=1,
    )
    assert revoke.call_args.kwargs["approval_id"] == record["approval_id"]
    assert record == original
    creates = service.fulfillment_repository.create_quote_snapshot.call_args_list
    assert creates[0].kwargs == old_quote
    if revised.availability is None:
        assert result["replacement"] is None and len(creates) == 1
    else:
        assert result["replacement"]["decision_id"] != record["decision_id"]
        assert len(creates) == 2 and creates[1].kwargs["quote_id"] != old_quote["quote_id"]
        assert creates[1].kwargs["content"]["product_id"] == revised.session_id
        assert creates[1].kwargs["total_amount_minor_units"] == str(
            int(revised.unit_price_minor_units) * revised.party_size
        )
    execution.create_execution_task.assert_called_once()
    execution.get_execution_task.return_value = result["cancelled"]["task"]
    outcome = svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker", now=case.now)
    assert outcome["outcome"] == "CANCELLED_BEFORE_DISPATCH"
    connector.create_booking.assert_not_called()


@pytest.mark.parametrize("change", ["amount", "inventory", "account", "version"])
def test_dispatch_rechecks_designated_readings(booking, change):
    svc, conn, connector, execution, task, _ = booking
    if change == "account":
        connector.account = account("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
    else:
        provider = ExperienceReservationMock(
            {ORIGINAL.session_id: None if change == "inventory" else ORIGINAL.availability},
            account=account(TENANT),
        )
        svc.catalog = catalog_for(TENANT, provider, ORIGINAL.session_id,
                                  amount=100001 if change == "amount" else 100000, revision="v2")
    with pytest.raises(WorkPhaseMismatchError):
        svc.dispatch_booking(conn, tenant_id=TENANT, task_id=task["id"], holder="worker", now=SENT_AT)
    execution.claim_new_task_for_dispatch.assert_not_called()
    execution.record_attempt.assert_not_called()
    connector.create_booking.assert_not_called()


def test_unknown_inventory_before_consent_creates_no_intent(booking):
    svc, conn, connector, execution, task, record = booking
    repo = service.approval_repository
    repo.get_decision_request.return_value = dict(repo.create_decision_request.call_args.kwargs, status="PENDING")
    service.work_repository.get_work.return_value = {
        "status": "WAITING_DECISION", "revision": 2, "principal": ACTOR,
        "case_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaac",
    }
    execution.create_execution_task.reset_mock()
    repo.approve_decision.reset_mock()
    provider = ExperienceReservationMock({ORIGINAL.session_id: None}, account=account(TENANT))
    svc.catalog = catalog_for(TENANT, provider, ORIGINAL.session_id)
    with pytest.raises(WorkPhaseMismatchError, match="unavailable"):
        svc.approve_consent(
            conn, tenant_id=TENANT, work_id=task["work_id"], decision_id=record["decision_id"],
            expected_revision=1, selected_option_id="approve", approved_by=ACTOR,
            verified_actor_ref="synthetic-text-confirmation", scope_manifest=record["scope_manifest"],
            approved_at=ACCEPTED_AT, now=ACCEPTED_AT,
        )
    repo.approve_decision.assert_not_called()
    execution.create_execution_task.assert_not_called()
    connector.create_booking.assert_not_called()
