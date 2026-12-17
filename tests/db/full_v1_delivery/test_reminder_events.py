"""正式 migration、app_role 與合成 RESULT，不呼叫外部渠道。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db
from services.delivery.reminder_events import append_reminder_event
from test_receipt_replay import NOW, _counts, _notification, _receipt, _replay, setup
from test_resend_policy import BINDING, ROUTE, append, grant

ROUTE_V1 = dict(ROUTE, kind="REMINDER", slot="pre-trip", revision=1)


def command(tenant, notification, **changes):
    return dict(dict(tenant_id=tenant, transaction_id="booking-1", purpose="pre-trip",
                     resource_revision=1, event_type="SCHEDULED", notification_id=notification,
                     due_at=NOW), **changes)


def rows(conn, tenant):
    with db.tenant_transaction(conn, tenant):
        return conn.execute(
            """SELECT sequence, resource_revision, id::text FROM outbox_event
               WHERE tenant_id = %s AND aggregate_type = 'notification.reminder' ORDER BY sequence""",
            (tenant,),
        ).fetchall()


def test_rollback_with_result(setup, app_database_url):
    conn, tenant, work = setup
    before = _counts(conn, tenant)
    with pytest.raises(RuntimeError, match="abort"):
        with db.tenant_transaction(conn, tenant):
            n, _ = _notification(conn, tenant, work, route=ROUTE_V1, attempts=0)
            event = append_reminder_event(conn, **command(tenant, n))
            assert rows(conn, tenant) == [(1, 1, event)]
            raise RuntimeError("abort")
    with db.connect(app_database_url) as fresh:
        assert _counts(fresh, tenant) == before
        with pytest.raises(ValueError, match="missing original result"):
            _replay(fresh, tenant, n)


@pytest.mark.parametrize("conflict", [False, True])
def test_concurrent_first_write(setup, app_database_url, conflict):
    conn, tenant, work = setup
    n, _ = _notification(conn, tenant, work, route=ROUTE_V1, attempts=0)
    due = "2026-01-01T08:00:01+08:00" if conflict else "2026-01-01T08:00:00+08:00"

    def retry(other):
        with db.tenant_transaction(other, tenant):
            other.execute("SET LOCAL lock_timeout = '10s'")
            return append_reminder_event(other, **command(tenant, n.upper(), due_at=due))

    with db.connect(app_database_url) as other, ThreadPoolExecutor(1) as pool:
        with db.tenant_transaction(conn, tenant):
            first = append_reminder_event(conn, **command(tenant, n))
            future = pool.submit(retry, other)
            deadline = monotonic() + 5
            while conn.info.backend_pid not in conn.execute(
                "SELECT pg_blocking_pids(%s)", (other.info.backend_pid,)
            ).fetchone()[0]:
                assert monotonic() < deadline and not future.done()
                sleep(0.01)
        if conflict:
            with pytest.raises(ValueError, match=first):
                future.result()
        else:
            assert future.result() == first
    with db.tenant_transaction(conn, tenant):
        with pytest.raises(ValueError, match=first):
            append_reminder_event(conn, **command(tenant, n, event_type="RESCHEDULED"))
        cancel = command(tenant, n, event_type="CANCELLED", due_at=None, resource_revision=3)
        second = append_reminder_event(conn, **cancel)
        assert append_reminder_event(conn, **cancel) == second
    assert rows(conn, tenant) == [(1, 1, first), (2, 3, second)]


def test_source_and_scope(setup, tenant_b):
    conn, tenant, work = setup
    n, _ = _notification(conn, tenant, work, route=ROUTE_V1, attempts=0)
    with pytest.raises(ValueError, match="caller transaction"):
        append_reminder_event(conn, **command(tenant, n))
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(ValueError, match="tenant mismatch"):
            append_reminder_event(conn, **command(tenant, n))
        with pytest.raises(ValueError, match="missing original result"):
            append_reminder_event(conn, **command(tenant_b, n))
    for route in (ROUTE, dict(ROUTE_V1, revision=True), dict(ROUTE_V1, purpose="OTHER"),
                  dict(ROUTE_V1, subject_id=" ")):
        bad, _ = _notification(conn, tenant, work, route=route, attempts=0)
        with db.tenant_transaction(conn, tenant), pytest.raises(ValueError):
            append_reminder_event(conn, **command(tenant, bad))
    with db.tenant_transaction(conn, tenant):
        for changes in (dict(resource_revision=True), dict(resource_revision=0),
                        dict(resource_revision=2), dict(transaction_id="booking-2"),
                        dict(purpose="post-trip"), dict(notification_id=str(uuid4())),
                        dict(due_at="2026-01-01"), dict(event_type="DISPATCH"),
                        dict(event_type="CANCELLED"), dict(event_type="CANCELLED", due_at=None)):
            with pytest.raises(ValueError):
                append_reminder_event(conn, **command(tenant, n, **changes))
    assert rows(conn, tenant) == rows(conn, tenant_b) == []


def test_out_of_order_and_corrupt_history(setup, app_database_url):
    conn, tenant, work = setup
    grant(conn, tenant)
    append(conn, tenant, "channel", ("contact",), "ACTIVE", BINDING)
    old, _ = _notification(conn, tenant, work, route=ROUTE_V1, attempts=0)
    new, (attempt,) = _notification(conn, tenant, work, route=dict(ROUTE_V1, revision=3))
    _receipt(conn, tenant, new, attempt, "FAILED")
    with db.tenant_transaction(conn, tenant):
        third = command(tenant, new, resource_revision=3, event_type="RESCHEDULED")
        event = append_reminder_event(conn, **third)
        with pytest.raises(ValueError, match="obsolete"):
            append_reminder_event(conn, **command(tenant, old))
        with pytest.raises(ValueError, match="target mismatch"):
            append_reminder_event(conn, **command(tenant, old, resource_revision=4,
                                                  event_type="CANCELLED", due_at=None))
    assert rows(conn, tenant) == [(1, 3, event)]
    with db.connect(app_database_url) as fresh:
        assert _replay(fresh, tenant, new).resend.target.notification_id == new
        # 模擬舊來源繞過入口，先亂序，再注入同版衝突。
        key = ("booking-1", "pre-trip")
        body = dict(transaction_id=key[0], purpose=key[1], notification_id=old, due_at=NOW)
        append(conn, tenant, "reminder", key, "SCHEDULED", body, 2, 1)
        assert _replay(fresh, tenant, new).resend.target.notification_id == new
        append(conn, tenant, "reminder", key, "CANCELLED",
               dict(transaction_id=key[0], purpose=key[1]), 3, 3)
        decision = _replay(fresh, tenant, new).resend
        assert decision.target is None and decision.reason == "INVALID_POLICY_EVIDENCE"
        with db.tenant_transaction(fresh, tenant), pytest.raises(ValueError, match="conflicting"):
            append_reminder_event(fresh, **third)
