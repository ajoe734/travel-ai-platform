"""FV1-BOOKING-DEV 離線回歸。只替換儲存與 connector I/O。

ENG-05 沒有最新報價／來源重查入口。日期、人數測已更新的派送參數，
金額測批准內容完整性，期限測與報價同時到期的批准。取消及查核由測試
明確呼叫，未驗證改口自動觸發、獨立報價期限、PG 競態或真實供應商。
"""
from dataclasses import asdict
from unittest.mock import MagicMock, Mock, call

import pytest

from connectors.idempotency import request_hash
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
    connector = Mock()
    connector.query_availability.return_value = ORIGINAL.availability
    svc = service.FulfillmentService(connector, worker_connection_factory=lambda: conn)
    work, execution = Mock(), Mock()
    monkeypatch.setattr(service, "work_repository", work)
    monkeypatch.setattr(service, "execution_repository", execution)
    monkeypatch.setattr(service, "fulfillment_repository", Mock())
    decision, approval = Mock(), Mock()
    repo = service.approval_repository
    monkeypatch.setattr(repo, "create_decision_request", decision)
    monkeypatch.setattr(repo, "approve_decision", approval)
    work.create_work.return_value = {"revision": 1}
    svc.accept_order(
        conn, tenant_id=TENANT, case_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaac",
        session_id=ORIGINAL.session_id, party_size=ORIGINAL.party_size,
        unit_price_minor_units=ORIGINAL.unit_price_minor_units, currency=ORIGINAL.currency,
        currency_scale_ref="iso4217-minor-unit-2", principal=ACTOR,
        decision_expires_at=EXPIRES_AT, now="2026-12-01T00:00:00Z",
    )
    pending = dict(decision.call_args.kwargs, status="PENDING")
    monkeypatch.setattr(repo, "get_decision_request", Mock(return_value=pending))
    work.get_work.return_value = {"status": "WAITING_DECISION", "revision": 2}
    svc.approve_consent(
        conn, tenant_id=TENANT, work_id=pending["work_id"], decision_id=pending["decision_id"],
        expected_revision=1, selected_option_id="approve", approved_by=ACTOR,
        verified_actor_ref="synthetic-text-confirmation",
        scope_manifest=[{"item_id": "booking", "operation": "booking.create"}],
        approved_at=ACCEPTED_AT, now=ACCEPTED_AT,
    )
    record = approval.call_args.kwargs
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
        # 在 connector 呼叫處停止，避免將未測試的完成流程解讀成成功。
        connector.create_booking.side_effect = TimeoutError
        with pytest.raises(TimeoutError):
            svc.dispatch_booking(conn, **args)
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
