"""以正式任務與嘗試重播合成通知，僅變更 DISPATCH 的環境欄位。"""
import pytest

from db.repository import db
from test_receipt_replay import SOURCE, _counts, _notification, _receipt, _replay, setup


def _operation(conn, tenant, attempt):
    with db.tenant_transaction(conn, tenant):
        return conn.execute(
            """
            SELECT t.id, t.operation, t.business_key, a.id
            FROM execution_task t
            JOIN execution_attempt a ON a.tenant_id = t.tenant_id AND a.task_id = t.id
            WHERE t.tenant_id = %s AND a.id = %s
            """,
            (tenant, attempt),
        ).fetchone()


@pytest.mark.parametrize("environment", [
    pytest.param(["MOCK"], id="array"),
    pytest.param({"name": "MOCK"}, id="object"),
    pytest.param(None, id="null"),
    pytest.param("", id="empty"),
    pytest.param("TEST", id="unknown"),
    pytest.param(False, id="boolean"),
    pytest.param(1, id="number"),
    pytest.param(..., id="missing"),
])
def test_invalid_dispatch_environment_is_local_and_read_only(setup, environment):
    conn, tenant, work = setup
    source = SOURCE.copy()
    if environment is ...:
        del source["environment"]
    else:
        source["environment"] = environment
    note, (attempt,) = _notification(conn, tenant, work, source=source)
    _receipt(conn, tenant, note, attempt, "DELIVERED")
    other, (valid,) = _notification(conn, tenant, work)
    _receipt(conn, tenant, other, valid, "DELIVERED")
    before = _counts(conn, tenant)
    operation = _operation(conn, tenant, attempt)
    assert operation[1:3] == ("notification.send", f"notification.send:{note}")

    with pytest.raises(ValueError, match="^dispatch lacks expected receipt source$"):
        _replay(conn, tenant, note)

    replay = _replay(conn, tenant, other)
    assert replay.state.status == "DELIVERED" and replay.state.requirement_met
    assert _operation(conn, tenant, attempt) == operation
    assert _counts(conn, tenant) == before


@pytest.mark.parametrize("environment", ["MOCK", "SANDBOX", "PRODUCTION"])
def test_valid_dispatch_environment_preserves_reconciliation_and_delivery(setup, environment):
    conn, tenant, work = setup
    source = dict(SOURCE, environment=environment)
    note, (attempt,) = _notification(conn, tenant, work, source=source)
    operation = _operation(conn, tenant, attempt)
    assert operation[1:3] == ("notification.send", f"notification.send:{note}")
    before = _counts(conn, tenant)
    pending = _replay(conn, tenant, note)
    assert pending.state.status == "UNKNOWN" and not pending.state.requirement_met
    assert pending.resend.action == "RECONCILE" and pending.resend.target is None
    assert _counts(conn, tenant) == before
    assert _operation(conn, tenant, attempt) == operation

    _receipt(conn, tenant, note, attempt, "DELIVERED", origin=source)
    before = _counts(conn, tenant)
    delivered = _replay(conn, tenant, note)
    assert delivered.state.status == "DELIVERED" and delivered.state.requirement_met
    assert len(delivered.applied_receipts) == 1 and delivered.resend.target is None
    assert _counts(conn, tenant) == before
    assert _operation(conn, tenant, attempt) == operation
