"""FV1-BOOKING 派送前的批准投影。模擬儲存讀回及 connector，保留正式有效性判定。"""
import pytest

from services.fulfillment import service
from services.fulfillment.errors import WorkPhaseMismatchError
from tests.full_v1.booking.quote_revision_cases import ACCEPTED_AT, CHECK_AT, EXPIRES_AT
from tests.full_v1.booking.test_quote_revision import BY_NAME, TENANT, booking


def test_approval_preserves_reviewed_decision(booking):
    _, conn, connector, _, task, record = booking
    repo = service.approval_repository
    original = repo.create_decision_request.call_args.kwargs
    approved = repo.get_decision_request(
        conn, tenant_id=TENANT, decision_id=task["request_snapshot"]["decision_id"],
    )
    assert approved == dict(original, status="APPROVED", selected_option_id="approve")
    assert record["decision_id"] == original["decision_id"]
    assert record["reviewed_revision"] == original["revision"]
    assert record["approved_at"] == ACCEPTED_AT
    assert record["expires_at"] == original["expires_at"] == EXPIRES_AT
    assert record["approved_payload"] == original["display_payload"]
    assert connector.method_calls == []


@pytest.mark.parametrize(("state", "now", "expected_calls"), [
    ("pending", CHECK_AT, 0),
    ("new_revision", CHECK_AT, 0),
    ("before_approval", "2026-12-01T00:04:59.999999Z", 0),
    ("approved", ACCEPTED_AT, 1),
    ("approved", BY_NAME["before_expiry"].now, 1),
    ("approved", BY_NAME["at_expiry"].now, 0),
    ("approved", BY_NAME["after_expiry"].now, 0),
    ("revoked", CHECK_AT, 0),
])
def test_dispatch_rechecks_projection(booking, state, now, expected_calls):
    svc, conn, connector, execution, task, record = booking
    read = service.approval_repository.get_decision_request
    approved = read.return_value
    # 保留舊 task 與批准紀錄，每次只替換一項讀回結果。
    if state == "pending":
        read.return_value = dict(approved, status="PENDING", selected_option_id=None)
    elif state == "new_revision":
        read.return_value = dict(approved, revision=record["reviewed_revision"] + 1)
    elif state == "revoked":
        conn.execute.return_value.fetchone.return_value = (1,)

    args = dict(tenant_id=TENANT, task_id=task["id"], holder="worker", now=now)
    if expected_calls:
        execution.claim_new_task_for_dispatch.return_value = dict(
            task, status="EXECUTING", lease_fence_token=1,
        )
        with pytest.raises(RuntimeError, match="simulated process crash after connector success"):
            svc.dispatch_booking(conn, **args, simulate_crash_after_external=True)
    else:
        with pytest.raises(WorkPhaseMismatchError, match="expired, revoked, or unavailable"):
            svc.dispatch_booking(conn, **args)
        execution.claim_new_task_for_dispatch.assert_not_called()
        execution.record_attempt.assert_not_called()
    assert connector.create_booking.call_count == expected_calls
    assert len(connector.method_calls) == expected_calls
    if state == "revoked":
        assert any(
            "FROM approval_revocation" in entry.args[0]
            and entry.args[1] == (TENANT, record["approval_id"], now)
            for entry in conn.execute.call_args_list
        )
