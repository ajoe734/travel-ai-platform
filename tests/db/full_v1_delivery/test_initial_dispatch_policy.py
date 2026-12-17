"""以正式交易及合成通知驗證新增派送的政策邊界。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db
from services.delivery.notification_events import append_notification_dispatch
from services.delivery.reminder_events import append_reminder_event
from test_notification_events import attempt, result, rows
from test_policy_events import write
from test_receipt_replay import _receipt, _replay, setup
from test_reminder_events import ROUTE_V1, command


@pytest.mark.parametrize("changes", [("INVALID", "WITHDRAWN"), ("INVALID",), ("WITHDRAWN",)])
def test_historical_binding(setup, changes):
    conn, tenant, work = setup
    note = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        first = result(conn, tenant, note)
        write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED")
        for kind in changes:
            write(conn, tenant, kind, 2)
    with pytest.raises(ValueError, match="NOT_CURRENT"):
        with db.tenant_transaction(conn, tenant):
            append_notification_dispatch(conn, **attempt(conn, tenant, work, note))
    assert rows(conn, tenant, note) == [(1, "RESULT", first)]
    assert _replay(conn, tenant, note).state.status == "PENDING"


@pytest.mark.parametrize("case", ["ACTIVE", "GRANTED", "MARKETING", "other_tenant", "missing_channel"])
def test_expiry_and_scope(setup, tenant_b, case):
    conn, tenant, work = setup
    note = str(uuid4())
    if case == "other_tenant":
        with db.tenant_transaction(conn, tenant_b):
            write(conn, tenant_b, "GRANTED")
    with db.tenant_transaction(conn, tenant):
        first = result(conn, tenant, note)
        expiry = conn.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        for kind in ("ACTIVE", "GRANTED"):
            if kind == "ACTIVE" and case == "missing_channel":
                continue
            if kind == "GRANTED" and case == "other_tenant":
                continue
            change = dict(expires_at=expiry) if case == kind else {}
            if kind == "GRANTED" and case == "MARKETING":
                change["purpose"] = case
            write(conn, tenant, kind, **change)
    with pytest.raises(ValueError, match="NOT_CURRENT"):
        with db.tenant_transaction(conn, tenant):
            append_notification_dispatch(conn, **attempt(conn, tenant, work, note))
    assert rows(conn, tenant, note) == [(1, "RESULT", first)]
    assert not _replay(conn, tenant, note).state.attempts


@pytest.mark.parametrize("change", ["CANCELLED", "RESCHEDULED"])
def test_replaced_reminder(setup, change):
    conn, tenant, work = setup
    note = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED")
        first = result(conn, tenant, note, route=ROUTE_V1)
        append_reminder_event(conn, **command(tenant, note))
        target, due = note, None
        if change == "RESCHEDULED":
            target, due = str(uuid4()), "2027-01-01T00:00:00Z"
            route = dict(ROUTE_V1, revision=2)
            result(conn, tenant, target, route=route)
        append_reminder_event(conn, **command(tenant, target, resource_revision=2,
                                              event_type=change, due_at=due))
        if change == "RESCHEDULED":
            append_notification_dispatch(conn, **attempt(conn, tenant, work, target, route=route))
    with pytest.raises(ValueError, match="REMINDER_NOT_CURRENT"):
        with db.tenant_transaction(conn, tenant):
            append_notification_dispatch(conn, **attempt(conn, tenant, work, note, route=ROUTE_V1))
    assert rows(conn, tenant, note) == [(1, "RESULT", first)]


@pytest.mark.parametrize("withdraw_first", [True, False])
def test_withdrawal_serializes_with_dispatch(setup, app_database_url, withdraw_first):
    conn, tenant, work = setup
    note = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        first = result(conn, tenant, note)
        write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED")

    def dispatch(c):
        args = attempt(c, tenant, work, note)
        return args, append_notification_dispatch(c, **args)

    def withdraw(c):
        return write(c, tenant, "WITHDRAWN", 2)

    def competing(c):
        with db.tenant_transaction(c, tenant):
            c.execute("SET LOCAL lock_timeout = '10s'")
            return dispatch(c) if withdraw_first else withdraw(c)

    expected = [(1, "RESULT", first)]
    with db.connect(app_database_url) as other, ThreadPoolExecutor(1) as pool:
        with db.tenant_transaction(conn, tenant):
            if withdraw_first:
                withdraw(conn)
            else:
                args, identity = dispatch(conn)
                expected.append((2, "DISPATCH", identity))
            future = pool.submit(competing, other)
            deadline = monotonic() + 5
            while conn.info.backend_pid not in conn.execute(
                "SELECT pg_blocking_pids(%s)", (other.info.backend_pid,)
            ).fetchone()[0]:
                assert monotonic() < deadline and not future.done()
                sleep(0.01)
        if withdraw_first:
            with pytest.raises(ValueError, match="CONSENT_NOT_CURRENT"):
                future.result()
            assert _replay(conn, tenant, note).state.status == "PENDING"
        else:
            future.result()
            _receipt(conn, tenant, note, args["attempt_id"], "FAILED")
            assert _replay(conn, tenant, note).resend.reason == "CONSENT_NOT_CURRENT"
            with db.connect(app_database_url) as fresh, db.tenant_transaction(fresh, tenant):
                assert append_notification_dispatch(fresh, **args) == identity
            with pytest.raises(ValueError, match="CONSENT_NOT_CURRENT"):
                with db.tenant_transaction(conn, tenant):
                    later = attempt(conn, tenant, work, note, task=args["task_id"], number=2)
                    append_notification_dispatch(conn, **later)
    assert rows(conn, tenant, note) == expected


@pytest.mark.parametrize("kind", ["UNKNOWN", "ACCEPTED", "READ", "unlinked"])
def test_no_resend_without_clear_failure(setup, kind):
    conn, tenant, work = setup
    note = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        result(conn, tenant, note)
        write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED")
        args = attempt(conn, tenant, work, note)
        append_notification_dispatch(conn, **args)
    if kind == "unlinked":
        _receipt(conn, tenant, note, args["attempt_id"], "FAILED")
        _receipt(conn, tenant, note, args["attempt_id"], "DELIVERED", origin={"producer": "wrong"})
    else:
        _receipt(conn, tenant, note, args["attempt_id"], kind)
    replay = _replay(conn, tenant, note)
    assert replay.resend.target is None and not replay.state.requirement_met
    with pytest.raises(ValueError, match="dispatch not allowed|unresolved receipt"):
        with db.tenant_transaction(conn, tenant):
            later = attempt(conn, tenant, work, note, task=args["task_id"], number=2)
            append_notification_dispatch(conn, **later)
    assert len(rows(conn, tenant, note)) == 2
    assert _replay(conn, tenant, note) == replay
