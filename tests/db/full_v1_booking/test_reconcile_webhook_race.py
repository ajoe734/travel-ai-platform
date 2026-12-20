"""FV1-EXECUTION-TOOLS／UCV-05：同一訂位的查核與回呼共用原操作及完成證據。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import pytest

from connectors.types import Pending
from db.repository import db
from services.fulfillment.errors import TaskLeaseContendedError
from tests.db.full_v1_booking.test_booking_operation_isolation import state
from tests.db.full_v1_booking.test_reconciliation_account_binding import SENT, restart
from tests.db.full_v1_booking.test_webhook_account_binding import deliver
from tests.db.test_fulfillment_workflow import SESSION_ID, _accept_and_approve, connector, fulfillment

CHECK = "2026-12-01T00:11:00+00:00"
DURING = "2026-12-01T00:11:01+00:00"
EXPIRED = "2026-12-01T00:11:31+00:00"
REPLAY = "2026-12-01T00:12:00+00:00"


def inbox(conn, tenant, source):
    with db.tenant_transaction(conn, tenant):
        row, = conn.execute("""
            SELECT id::text, processing_status, connector_account_id::text, raw_payload
            FROM inbox_event WHERE tenant_id = %s AND source_event_id = %s
        """, (tenant, source)).fetchall()
        return row


def assert_completion(scope, attempts, ref, payload_ref, account):
    conn, tenant, work, order, task = scope
    with db.tenant_transaction(conn, tenant):
        assert conn.execute("""
            SELECT a.attempt_no, a.attempt_kind, a.fence_token, a.request_ref, o.outcome,
                   a.request_hash = t.request_hash
            FROM execution_task t JOIN execution_attempt a
              ON (a.tenant_id, a.task_id) = (t.tenant_id, t.id)
            LEFT JOIN execution_attempt_observation o
              ON (o.tenant_id, o.attempt_id) = (a.tenant_id, a.id)
            WHERE t.tenant_id = %s AND t.id = %s ORDER BY a.attempt_no
        """, (tenant, task)).fetchall() == [
            (i, kind, i, request, outcome, True)
            for i, (kind, request, outcome) in enumerate(attempts, 1)
        ]
        assert conn.execute("""
            SELECT supplier_booking_status, status, supplier_booking_external_ref
            FROM order_record WHERE tenant_id = %s AND id = %s
        """, (tenant, order)).fetchall() == [("CONFIRMED", "CONFIRMED", ref)]
        rows = conn.execute("""
            SELECT w.status, w.completion_record->'evidence_refs', e.id::text, e.task_id::text,
                   e.evidence_type, e.external_ref, e.payload_ref, e.source_account, e.verified_at IS NOT NULL
            FROM work w JOIN completion_evidence e ON (e.tenant_id, e.work_id) = (w.tenant_id, w.id)
            WHERE w.tenant_id = %s AND w.id = %s
        """, (tenant, work)).fetchall()
        assert len(rows) == 1
        evidence_id = rows[0][2]
        assert rows[0] == (
            "COMPLETED", [{"tenant_id": tenant, "id": evidence_id}], evidence_id, task,
            "SUPPLIER_BOOKING_CONFIRMATION", ref, payload_ref, account, True,
        )
        assert conn.execute("""
            SELECT event_type FROM work_event WHERE tenant_id = %s AND work_id = %s
              AND event_type IN ('execution.verified', 'work.completed') ORDER BY sequence
        """, (tenant, work)).fetchall() == [("execution.verified",), ("work.completed",)]


@pytest.mark.parametrize("initial", ["UNKNOWN", "WAITING"])
@pytest.mark.parametrize("arrival,timeout", [
    ("before", False), ("during", False), ("during", True), ("expired", False), ("expired", True),
])
def test_reconcile_webhook_race(
    fulfillment, connector, conn, app_database_url, tenant_a, case_factory, initial, arrival, timeout,
):
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case_factory(tenant_a))
    task = approved["task"]
    key = task["business_key"]
    scope = conn, tenant_a, accepted["work"]["id"], accepted["order"]["id"], task["id"]
    args = dict(tenant_id=tenant_a, task_id=task["id"])
    source = str(uuid4())
    ref = "exp-res-" + connector.account.reference("booking.create", key)
    entered, release = Event(), Event()
    create, lookup = connector.create_booking, connector.lookup_booking

    def reserve(*params):
        result = create(*params)
        assert result.external_reference == ref
        if initial == "UNKNOWN":
            raise TimeoutError
        return Pending(ref, key, "SUPPLIER_REVIEW", ("mock:accepted",), SENT)

    def paused_lookup(*params):
        entered.set()
        assert release.wait(15), "未釋放訂位查核"
        if timeout:
            raise TimeoutError
        return lookup(*params)

    def callback(service, now):
        return deliver(service, conn, tenant_a, task["id"], source, ref=ref, now=now)

    def check_task(status, fence, holder=None):
        with db.tenant_transaction(conn, tenant_a):
            assert conn.execute("""
                SELECT status, business_key, request_hash, lease_fence_token, lease_holder
                FROM execution_task WHERE tenant_id = %s AND id = %s
            """, (tenant_a, task["id"])).fetchone() == (status, key, task["request_hash"], fence, holder)

    with patch.object(connector, "create_booking", side_effect=reserve) as writes, \
            patch.object(connector, "lookup_booking", side_effect=paused_lookup) as reads:
        sent = fulfillment.dispatch_booking(conn, **args, holder="dispatch", now=SENT)
        outcome = "PENDING" if initial == "WAITING" else "UNKNOWN"
        assert sent["outcome"] == outcome
        check_task(initial, 1)
        attempts = [("DISPATCH", None, outcome)]

        if arrival == "before":
            first = callback(fulfillment, "2026-12-01T00:10:59+00:00")
            done = state(*scope)
            result = fulfillment.reconcile_booking(conn, **args, holder="lookup", now=CHECK)
            assert result["outcome"] == "ALREADY_TERMINAL_NO_OP"
            assert state(*scope) == done
        else:
            # reconcile 的 TX1 使用服務自建連線。主連線必須能在 I/O 期間讀到已提交的租約。
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(fulfillment.reconcile_booking, None, **args, holder="lookup", now=CHECK)
                try:
                    assert entered.wait(15), "未進入訂位查核"
                    check_task(initial, 2, "lookup")
                    first = callback(fulfillment, DURING if arrival == "during" else EXPIRED)
                    if arrival == "during":
                        check_task(initial, 2, "lookup")
                        assert inbox(conn, tenant_a, source)[1] == "RECEIVED"
                    else:
                        check_task("DONE", 3)
                        done = state(*scope)
                finally:
                    release.set()
                if arrival == "expired":
                    with pytest.raises(TaskLeaseContendedError, match="no longer held by fence 2"):
                        future.result()
                    assert state(*scope) == done
                    observed = None
                else:
                    result = future.result()
                    observed = "UNKNOWN" if timeout else "SUCCEEDED"
                    expected = "PENDING" if initial == "WAITING" else "STILL_UNKNOWN"
                    assert result["outcome"] == (expected if timeout else "SUCCEEDED")
                    check_task(initial if timeout else "DONE", 2)
            attempts.append(("RECONCILE", None, observed))

        assert first["inbox_outcome"] == "created"
        assert first["applied"] is (arrival != "during")
        event, status, account, payload = inbox(conn, tenant_a, source)
        assert status == ("RECEIVED" if arrival == "during" else "PROCESSED")
        assert account == connector.account.account_id
        assert payload == {"task_id": task["id"], "outcome": "CONFIRMED", "external_ref": ref}
        service = restart(connector, app_database_url)
        before = state(*scope)
        replay = callback(service, REPLAY)
        assert replay["inbox_outcome"] == "duplicate"
        assert replay["applied"] is (arrival == "during" and timeout)
        if not replay["applied"]:
            assert state(*scope) == before
        if arrival == "during" and not timeout:
            evidence = f"experience-mock:booking:{ref}"
        else:
            attempts.append(("VERIFY", event, "SUCCEEDED"))
            evidence = f"webhook:{event}"

        done = state(*scope)
        assert callback(service, REPLAY) == {"inbox_outcome": "duplicate", "applied": False}
        assert service.reconcile_booking(conn, **args, holder="restart", now=REPLAY)["outcome"] == "ALREADY_TERMINAL_NO_OP"
        assert state(*scope) == done
        assert inbox(conn, tenant_a, source) == (event, "PROCESSED", account, payload)
        check_task("DONE", len(attempts))
        assert_completion(scope, attempts, ref, evidence, account)
        writes.assert_called_once_with(tenant_a, key, SESSION_ID, 2, SENT)
        if arrival == "before":
            reads.assert_not_called()
        else:
            reads.assert_called_once_with(tenant_a, key)
