"""重啟後只可向原批准帳號查詢訂位。"""
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from connectors.mocks.experience_reservation import ExperienceReservationMock
from db.repository import db, execution_repository
from services.authorization.canonical_json import payload_hash
from services.fulfillment.errors import WorkPhaseMismatchError
from services.fulfillment.service import FulfillmentService
from tests.db.full_v1_booking.test_booking_operation_isolation import state
from tests.db.test_fulfillment_workflow import SESSION_ID, _accept_and_approve, connector, fulfillment

SENT = "2026-12-01T00:10:00+00:00"


def restart(connector, url):
    return FulfillmentService(connector, worker_connection_factory=lambda: db.connect(url))


def prepare(fulfillment, conn, tenant, case_factory, status="UNKNOWN"):
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant, case_factory(tenant))
    task = approved["task"]
    args = dict(tenant_id=tenant, task_id=task["id"], holder="worker")
    scope = (conn, tenant, accepted["work"]["id"], accepted["order"]["id"], task["id"])
    if status == "EXECUTING":
        with pytest.raises(RuntimeError, match="simulated process crash"):
            fulfillment.dispatch_booking(conn, **args, now=SENT, simulate_crash_after_external=True)
    else:
        sent = fulfillment.dispatch_booking(conn, **args, now=SENT, simulate_timeout=True)
        if status == "WAITING":
            # 模擬已知待處理的排程狀態。同步 mock 本身只產生成功或失敗。
            with db.tenant_transaction(conn, tenant):
                execution_repository.update_task_status(
                    conn, tenant_id=tenant, task_id=task["id"],
                    expected_revision=sent["task"]["revision"], new_status="WAITING",
                )
    expiry = datetime.fromisoformat(task["request_snapshot"]["expires_at"])
    args["now"] = (expiry + timedelta(minutes=1)).isoformat()
    assert state(*scope)[0][0][0] == status
    return task, args, scope


@pytest.mark.parametrize("status", ["UNKNOWN", "EXECUTING", "WAITING"])
def test_restart(fulfillment, connector, conn, app_database_url, tenant_a, tenant_b, case_factory, status):
    task, args, scope = prepare(fulfillment, conn, tenant_a, case_factory, status)
    key = task["business_key"]
    before = state(*scope)
    other = ExperienceReservationMock({SESSION_ID: 10}, account=replace(connector.account, account_id=str(uuid4())))
    foreign = other.create_booking(tenant_a, key, SESSION_ID, 2, SENT)
    cross = ExperienceReservationMock({}, account=replace(connector.account, tenant_id=tenant_b))
    for wrong in (other, cross, ExperienceReservationMock({})):
        with patch.object(wrong, "lookup_booking", wraps=wrong.lookup_booking) as lookup, \
                patch.object(wrong, "create_booking") as create, \
                patch.object(execution_repository, "acquire_lease", wraps=execution_repository.acquire_lease) as claim:
            with pytest.raises(WorkPhaseMismatchError):
                restart(wrong, app_database_url).reconcile_booking(conn, **args)
            claim.assert_not_called()
            lookup.assert_not_called()
            create.assert_not_called()
            assert state(*scope) == before

    with patch.object(connector, "lookup_booking", wraps=connector.lookup_booking) as lookup, \
            patch.object(connector, "create_booking") as create:
        result = restart(connector, app_database_url).reconcile_booking(conn, **args)
        assert result["outcome"] == "SUCCEEDED"
        expected = "exp-res-" + connector.account.reference("booking.create", key)
        assert result["evidence"]["external_ref"] == expected != foreign.external_reference
        with db.tenant_transaction(conn, tenant_a):
            assert conn.execute("""
                SELECT supplier_booking_status, supplier_booking_external_ref
                FROM order_record WHERE tenant_id=%s AND id=%s
            """, (tenant_a, scope[3])).fetchone() == ("CONFIRMED", expected)
            assert conn.execute("""
                SELECT attempt_kind FROM execution_attempt WHERE tenant_id=%s AND task_id=%s ORDER BY attempt_no
            """, (tenant_a, task["id"])).fetchall() == [("DISPATCH",), ("RECONCILE",)]
        done = state(*scope)
        replay = restart(connector, app_database_url).reconcile_booking(conn, **args)
        assert replay["outcome"] == "ALREADY_TERMINAL_NO_OP"
        assert state(*scope) == done
        lookup.assert_called_once_with(tenant_a, key)
        create.assert_not_called()


@pytest.mark.parametrize("damage", ["missing", "substituted", "manifest", "during_claim"])
def test_damaged_source(fulfillment, connector, conn, app_database_url, tenant_a, case_factory, damage):
    task, args, scope = prepare(fulfillment, conn, tenant_a, case_factory)
    snapshot = task["request_snapshot"]
    inventory = snapshot["quote"]["inventory_source"]
    if damage == "missing":
        del inventory["account"]
    elif damage == "manifest":
        snapshot["manifest_items"][0]["account"] = str(uuid4())
    else:
        inventory["account"]["id"] = str(uuid4())
        snapshot["manifest_items"][0]["account"] = inventory["account"]["id"]

    if damage == "substituted":
        connector = ExperienceReservationMock({}, account=replace(connector.account, account_id=inventory["account"]["id"]))

    def corrupt(worker):
        worker.execute("""
            UPDATE execution_task SET request_snapshot=%s, request_hash=%s WHERE tenant_id=%s AND id=%s
        """, (Jsonb(snapshot), payload_hash(snapshot), tenant_a, task["id"]))

    acquire = execution_repository.acquire_lease

    def claim(worker, **kwargs):
        # 在同一 TX 注入取租約前的變動，讓正式 UPDATE RETURNING 讀到不同的快照。
        corrupt(worker)
        return acquire(worker, **kwargs)

    if damage != "during_claim":
        with db.tenant_transaction(conn, tenant_a):
            corrupt(conn)
    before = state(*scope)
    with patch.object(execution_repository, "acquire_lease", side_effect=claim) as lease, \
            patch.object(connector, "lookup_booking", wraps=connector.lookup_booking) as lookup:
        with pytest.raises(WorkPhaseMismatchError):
            restart(connector, app_database_url).reconcile_booking(conn, **args)
        assert lease.call_count == int(damage == "during_claim")
        lookup.assert_not_called()
    assert state(*scope) == before
