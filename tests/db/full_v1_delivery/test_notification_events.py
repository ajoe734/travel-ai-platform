"""正式 migration、app_role 及合成渠道資料。"""
import hashlib
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db, execution_repository as execution
from services.delivery.notification_events import append_notification_dispatch, append_notification_result
from test_policy_events import write
from test_receipt_replay import NOW, SOURCE, OTHER_ACCOUNT, _receipt, _replay, setup
from test_resend_policy import ROUTE

RESULT = dict(transaction_id="booking-1", voucher_ref="voucher@1", required=True, route=ROUTE)


def result(conn, tenant, note, **changes):
    return append_notification_result(conn, tenant_id=tenant, notification_id=note,
                                      **dict(RESULT, **changes))


def attempt(conn, tenant, work, note, *, operation="notification.send", kind="DISPATCH",
            number=1, task=None, wrong_hash=False, **changes):
    snapshot = dict(RESULT, **SOURCE, notification_id=note.upper())
    snapshot.update(changes)
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    if task is None:
        task = str(uuid4())
        execution.create_execution_task(
            conn, tenant_id=tenant, task_id=task, work_id=work, kind="ACTION",
            operation=operation, business_key=f"{operation}:{note}", request_hash=digest,
            request_snapshot=snapshot, postcondition_version="notification-v1", postcondition={},
        )
    identity = str(uuid4())
    execution.record_attempt(
        conn, tenant_id=tenant, attempt_id=identity, task_id=task, attempt_no=number,
        attempt_kind=kind, fence_token=1, request_hash="b" * 64 if wrong_hash else digest,
        started_at=NOW,
    )
    return dict(tenant_id=tenant, notification_id=note, task_id=task, attempt_id=identity)


def rows(conn, tenant, note):
    with db.tenant_transaction(conn, tenant):
        return conn.execute(
            """SELECT sequence, event_type, id::text FROM outbox_event
               WHERE tenant_id=%s AND aggregate_type='notification' AND aggregate_id=%s
               ORDER BY sequence""", (tenant, note),
        ).fetchall()


def test_gap_then_repair_and_restart(setup, app_database_url):
    conn, tenant, work = setup
    note = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED")
        args = attempt(conn, tenant, work, note)
        with pytest.raises(ValueError, match="missing original"):
            append_notification_dispatch(conn, **args)
    with pytest.raises(ValueError, match="missing original"):
        _replay(conn, tenant, note)
    with db.tenant_transaction(conn, tenant):
        first = result(conn, tenant, note)
    with pytest.raises(ValueError, match="lacks dispatch outbox"):
        _replay(conn, tenant, note)
    aid = args["attempt_id"]
    _receipt(conn, tenant, note, aid, "READ")
    _receipt(conn, tenant, note, aid, "UNKNOWN")
    bad = [str(_receipt(conn, tenant, note, key, "DELIVERED", origin=origin).row["id"])
           for key, origin in [(str(uuid4()), {}), (aid, {"producer": "other"})]]
    with db.tenant_transaction(conn, tenant):
        second = append_notification_dispatch(conn, **args)
    replay = _replay(conn, tenant, note)
    assert replay.state.read and not replay.state.requirement_met
    assert replay.resend.action == "RECONCILE" and set(replay.unlinked) == set(bad)
    with pytest.raises(ValueError, match="dispatch not allowed"):
        with db.tenant_transaction(conn, tenant):
            later = attempt(conn, tenant, work, note, task=args["task_id"], number=2)
            append_notification_dispatch(conn, **later)
    _receipt(conn, tenant, note, aid, "DELIVERED")
    _receipt(conn, tenant, note, aid, "ACCEPTED")
    final = _replay(conn, tenant, note)
    assert final.state.requirement_met and final.state.status == "DELIVERED"
    # 獨立 interpreter，連線資料只經 stdin。
    script = """
import json, sys
from db.repository import db
from services.delivery.notification_events import append_notification_dispatch
from services.delivery.receipt_replay import replay_notification
url, args = json.load(sys.stdin)
with db.connect(url) as conn, db.tenant_transaction(conn, args['tenant_id']):
    print(append_notification_dispatch(conn, **args))
    print(repr(replay_notification(conn, tenant_id=args['tenant_id'], notification_id=args['notification_id'])))
"""
    output = subprocess.check_output([sys.executable, "-c", script], text=True,
                                     input=json.dumps([app_database_url, args]), timeout=15)
    assert output.splitlines() == [second, repr(final)]
    assert rows(conn, tenant, note) == [(1, "RESULT", first), (2, "DISPATCH", second)]


@pytest.mark.parametrize("change", [
    dict(operation="booking.create"), dict(kind="VERIFY"), dict(wrong_hash=True),
    dict(notification_id=str(uuid4())), dict(notification_id=None), dict(voucher_ref="other"),
    dict(producer="other"), dict(environment="PRODUCTION"), dict(connector_account_id=OTHER_ACCOUNT),
    dict(producer=None),
])
def test_wrong_binding(setup, change):
    conn, tenant, work = setup
    note = str(uuid4())
    with db.tenant_transaction(conn, tenant):
        write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED")
        first = result(conn, tenant, note)
    with pytest.raises(ValueError):
        with db.tenant_transaction(conn, tenant):
            args = attempt(conn, tenant, work, note, **change)
            append_notification_dispatch(conn, **args)
    assert rows(conn, tenant, note) == [(1, "RESULT", first)]
    assert _replay(conn, tenant, note).state.status == "PENDING"


def test_rollback_and_retry(setup, tenant_b):
    conn, tenant, work = setup
    note = str(uuid4())
    with pytest.raises(ValueError, match="caller transaction"):
        result(conn, tenant, note)
    with pytest.raises(RuntimeError, match="rollback"):
        with db.tenant_transaction(conn, tenant):
            result(conn, tenant, note)
            args = attempt(conn, tenant, work, note)
            with pytest.raises(ValueError, match="CONSENT_NOT_CURRENT"):
                append_notification_dispatch(conn, **args)
            write(conn, tenant, "ACTIVE")
            write(conn, tenant, "GRANTED")
            append_notification_dispatch(conn, **args)
            raise RuntimeError("rollback")
    assert rows(conn, tenant, note) == []
    with db.tenant_transaction(conn, tenant):
        write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED")
        first = result(conn, tenant, note)
        args = attempt(conn, tenant, work, note)
        for change in (dict(task_id=str(uuid4())), dict(attempt_id=str(uuid4())), dict(tenant_id=tenant_b)):
            with pytest.raises(ValueError, match="mismatch"):
                append_notification_dispatch(conn, **dict(args, **change))
        second = append_notification_dispatch(conn, **args)
        assert first == result(conn, tenant, note.upper())
        for change in (dict(transaction_id="other"), dict(voucher_ref="v2"), dict(required=False),
                       dict(route=dict(ROUTE, purpose="MARKETING"))):
            with pytest.raises(ValueError, match=first):
                result(conn, tenant, note, **change)
    with db.tenant_transaction(conn, tenant_b):
        result(conn, tenant_b, note)
        with pytest.raises(ValueError, match="attempt mismatch"):
            append_notification_dispatch(conn, **dict(args, tenant_id=tenant_b))
    assert not _replay(conn, tenant_b, note).state.attempts
    assert rows(conn, tenant, note) == [(1, "RESULT", first), (2, "DISPATCH", second)]
    _receipt(conn, tenant, note, args["attempt_id"], "FAILED")
    assert _replay(conn, tenant, note).resend.action == "RESEND_NOTIFICATION"
    with db.tenant_transaction(conn, tenant):
        later = attempt(conn, tenant, work, note, task=args["task_id"], number=2)
        third = append_notification_dispatch(conn, **later)
    assert rows(conn, tenant, note)[-1] == (3, "DISPATCH", third)
    assert _replay(conn, tenant, note).resend.action == "RECONCILE"


@pytest.mark.parametrize("case", ["RESULT", "conflict", "DISPATCH"])
def test_concurrent_retries(setup, app_database_url, case):
    conn, tenant, work = setup
    note = str(uuid4())

    def retry(other):
        with db.tenant_transaction(other, tenant):
            other.execute("SET LOCAL lock_timeout = '10s'")
            if case == "DISPATCH":
                return append_notification_dispatch(other, **args)
            return result(other, tenant, note, required=case != "conflict")

    with db.connect(app_database_url) as other, ThreadPoolExecutor(1) as pool:
        with db.tenant_transaction(conn, tenant):
            first = result(conn, tenant, note)
            expected = [(1, "RESULT", first)]
            if case == "DISPATCH":
                write(conn, tenant, "ACTIVE")
                write(conn, tenant, "GRANTED")
                args = attempt(conn, tenant, work, note)
                expected.append((2, "DISPATCH", append_notification_dispatch(conn, **args)))
            future = pool.submit(retry, other)
            deadline = monotonic() + 5
            while conn.info.backend_pid not in conn.execute(
                "SELECT pg_blocking_pids(%s)", (other.info.backend_pid,)
            ).fetchone()[0]:
                assert monotonic() < deadline and not future.done()
                sleep(0.01)
        if case == "conflict":
            with pytest.raises(ValueError, match=first):
                future.result()
        else:
            assert future.result() == expected[-1][-1]
    assert rows(conn, tenant, note) == expected
    assert _replay(conn, tenant, note).state.status == ("UNKNOWN" if case == "DISPATCH" else "PENDING")


def test_optional_reminder_and_late_delivery(setup):
    from services.delivery.reminder_events import append_reminder_event
    from test_reminder_events import ROUTE_V1, command

    conn, tenant, work = setup
    note = str(uuid4())
    snapshot = dict(required=False, route=ROUTE_V1)
    with db.tenant_transaction(conn, tenant):
        write(conn, tenant, "ACTIVE")
        write(conn, tenant, "GRANTED")
        result(conn, tenant, note, **snapshot)
        append_reminder_event(conn, **command(tenant, note))
        args = attempt(conn, tenant, work, note, **snapshot)
        append_notification_dispatch(conn, **args)
    pending = _replay(conn, tenant, note)
    assert pending.state.requirement_met and pending.state.status == "UNKNOWN"
    _receipt(conn, tenant, note, args["attempt_id"], "FAILED")
    _receipt(conn, tenant, note, args["attempt_id"], "DELIVERED")
    with pytest.raises(ValueError, match="prior dispatch"):
        with db.tenant_transaction(conn, tenant):
            later = attempt(conn, tenant, work, note, task=args["task_id"], number=2, **snapshot)
            append_notification_dispatch(conn, **later)
    assert len(rows(conn, tenant, note)) == 2
    assert _replay(conn, tenant, note).state.status == "DELIVERED"
