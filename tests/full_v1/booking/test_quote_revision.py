"""FV1-BOOKING-DEV 離線回歸。只替換儲存與 connector I/O。

ENG-05 沒有最新報價／來源重查入口。日期、人數測已更新的派送參數，
金額測批准內容完整性，期限測與報價同時到期的批准。取消及查核由測試
明確呼叫，未驗證改口自動觸發、獨立報價期限、PG 競態或真實供應商。
"""
from copy import deepcopy
from dataclasses import asdict
from datetime import timedelta
from unittest.mock import MagicMock, Mock, call

import pytest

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


@pytest.fixture
def booking(monkeypatch):
    conn = MagicMock()
    conn.execute.return_value.fetchone.return_value = None  # 無撤回紀錄
    connector = Mock(wraps=ExperienceReservationMock({ORIGINAL.session_id: ORIGINAL.availability}))
    svc = service.FulfillmentService(connector, worker_connection_factory=lambda: conn)
    work, execution = Mock(), Mock()
    monkeypatch.setattr(service, "work_repository", work)
    monkeypatch.setattr(service, "execution_repository", execution)
    monkeypatch.setattr(service, "fulfillment_repository", Mock())
    decision = Mock()
    repo = service.approval_repository
    monkeypatch.setattr(repo, "create_decision_request", decision)
    work.create_work.return_value = {"revision": 1}
    svc.accept_order(
        conn, tenant_id=TENANT, case_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaac",
        session_id=ORIGINAL.session_id, party_size=ORIGINAL.party_size,
        unit_price_minor_units=ORIGINAL.unit_price_minor_units, currency=ORIGINAL.currency,
        currency_scale_ref="iso4217-minor-unit-2", principal=ACTOR,
        decision_expires_at=EXPIRES_AT, now="2026-12-01T00:00:00Z",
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
    work.get_work.return_value = {"status": "WAITING_DECISION", "revision": 2}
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
    task = dict(execution.create_execution_task.call_args.kwargs, status="NEW", revision=1)
    task["id"] = task.pop("task_id")
    execution.get_execution_task.return_value = task
    work.get_work.return_value = {"status": "RUNNING", "revision": 3}
    assert record["payload_hash"] == canonical_json.payload_hash(record["approved_payload"])
    assert task["request_hash"] == request_hash(task["request_snapshot"])
    assert task["business_key"] == "booking.create:" + record["approved_payload"]["quote_id"]
    connector.reset_mock()
    return svc, conn, connector, execution, task, record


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
        task["request_hash"] = request_hash(snapshot)
    if name == "amount":
        # ENG-05 的 request_snapshot 不含金額，僅驗證改寫已接受總額會破壞原雜湊。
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
