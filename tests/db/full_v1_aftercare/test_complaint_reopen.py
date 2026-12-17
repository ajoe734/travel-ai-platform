"""以正式 migration、app_role 和獨立連線驗證客訴。外部補救僅模擬供應商回覆。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from uuid import uuid4

import pytest

from db.repository import db, refund_repository, remedy_repository as repo
from db.repository.errors import IdempotencyConflict, VersionConflict


@pytest.fixture
def complaint(conn, tenant_a, case_factory):
    case_id = case_factory(tenant_a)
    cid = str(uuid4())
    with db.tenant_transaction(conn, tenant_a):
        conn.execute("""INSERT INTO complaint
            (tenant_id,id,case_id,status,verification_state,requested_outcome)
            VALUES (%s,%s,%s,'RESOLVING','VERIFIED','{}')""", (tenant_a, cid, case_id))
    return dict(tenant_id=tenant_a, complaint_id=cid)


def snapshot(conn, tenant_id, complaint_id):
    with db.tenant_transaction(conn, tenant_id):
        current = conn.execute("""SELECT status,revision,resolution FROM complaint
            WHERE tenant_id=%s AND id=%s""", (tenant_id, complaint_id)).fetchone()
        events = conn.execute("""SELECT sequence,payload FROM outbox_event
            WHERE tenant_id=%s AND aggregate_type='Complaint' AND aggregate_id=%s ORDER BY sequence""",
            (tenant_id, complaint_id)).fetchall()
    return current, events


def close(conn, complaint, revision=1):
    return repo.resolve_complaint(conn, **complaint, expected_revision=revision,
        resolution_reason="旅客已確認差額核對結果", unresolved_items=[], customer_responded=True)


def request():
    return dict(expected_revision=2, request_id=str(uuid4()), reason="同單另有重複扣款",
                evidence="對帳單顯示第二筆同額扣款", unresolved_items=["查核第二筆"],
                due_at=datetime.now(timezone.utc) + timedelta(days=1))


@pytest.mark.parametrize("state", ["SUCCEEDED", "UNKNOWN", "PENDING", "LAGGING"])
def test_disputed_refund_and_silence(conn, complaint, work_factory, payment_chain_factory, state):
    tenant, cid = complaint.values()
    with db.tenant_transaction(conn, tenant):
        case = str(conn.execute("SELECT case_id FROM complaint WHERE tenant_id=%s AND id=%s",
                                (tenant, cid)).fetchone()[0])
    work = work_factory(tenant, case)
    chain = payment_chain_factory(tenant, case, 100)
    order = chain["order_id"]
    preview, action = str(uuid4()), str(uuid4())
    due = request()["due_at"]
    with db.tenant_transaction(conn, tenant):
        conn.execute("""INSERT INTO remedy_preview (tenant_id,id,case_id,complaint_id,order_id,
            work_id,order_revision,policy_version,payload_hash,preview_payload,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,1,'v1',repeat('a',64),'{}',%s)""",
            (tenant, preview, case, cid, order, work, due))
        conn.execute("""INSERT INTO remedy_action (tenant_id,id,preview_id,complaint_id,work_id,
            selected_item_id,action_type,business_key,authorization_ref,state)
            VALUES (%s,%s,%s,%s,%s,'refund','REFUND',%s,'{}',%s)""",
            (tenant, action, preview, cid, work, action, "SUCCEEDED" if state == "LAGGING" else state))
        refund = str(uuid4())
        refund_repository.reserve_refund(
            conn, tenant_id=tenant, payment_id=chain["payment_id"], refund_id=refund,
            business_key=action, amount_minor_units=50, currency="TWD",
            currency_scale_ref="iso4217-minor-unit-2", remedy_action_id=action,
        )
        refund_repository.submit_refund_to_original_collector(
            conn, tenant_id=tenant, refund_id=refund, collector_account="mock-collector",
            connector_account_id=str(uuid4()), environment="MOCK",
        )
        if state == "SUCCEEDED":
            refund_repository.mark_refund_succeeded(
                conn, tenant_id=tenant, refund_id=refund, provider_refund_id="mock-refund",
                source_revision="v1", evidence={"settled": True},
            )
        else:
            refund_repository.mark_refund_awaiting_reconciliation(
                conn, tenant_id=tenant, refund_id=refund,
                state="PENDING" if state == "LAGGING" else state, evidence={"processing": True},
            )
        assert conn.execute("SELECT status, revision FROM complaint WHERE tenant_id=%s AND id=%s",
                            (tenant, cid)).fetchone() == ("RESOLVING", 1)
        with pytest.raises(ValueError):
            repo.resolve_complaint(conn, **complaint, expected_revision=1, resolution_reason="僅收到退款回執",
                unresolved_items=["仍爭議匯差"], customer_responded=False)
        repo.follow_up_complaint(conn, **complaint, expected_revision=1,
            unresolved_items=["仍爭議匯差"], due_at=due, customer_responded=False)
        if state != "SUCCEEDED":
            with pytest.raises(ValueError):
                close(conn, complaint, 2)
    current, events = snapshot(conn, **complaint)
    assert current == ("WAITING_CUSTOMER", 2, None)
    assert events[0][1]["unresolved_items"] == ["仍爭議匯差"]
    assert datetime.fromisoformat(events[0][1]["due_at"]) == due
    assert events[0][1]["active_actions"] == ([] if state == "SUCCEEDED" else [action])


def test_close_and_reopen_races(conn, complaint, app_database_url, tenant_b):
    tenant = complaint["tenant_id"]

    def race(commands):
        barrier = Barrier(2)

        def worker(command):
            with db.connect(app_database_url) as other:
                with db.tenant_transaction(other, tenant):
                    barrier.wait(timeout=10)
                    try:
                        return command(other)
                    except VersionConflict:
                        return None

        with ThreadPoolExecutor(2) as pool:
            return list(pool.map(worker, commands))

    assert set(race([lambda c: close(c, complaint)] * 2)) == {2, None}
    resolved, _ = snapshot(conn, **complaint)
    assert resolved[:2] == ("RESOLVED", 2)
    a, b = request(), request()
    with db.tenant_transaction(conn, tenant_b), pytest.raises(VersionConflict):
        repo.reopen_complaint(conn, **complaint, **a)
    results = race([lambda c: repo.reopen_complaint(c, **complaint, **a),
                    lambda c: repo.reopen_complaint(c, **complaint, **b)])
    assert set(results) == {3, None}
    winner = (a, b)[results.index(3)]
    with db.tenant_transaction(conn, tenant):
        assert repo.reopen_complaint(conn, **complaint, **winner) == 3
        with pytest.raises(IdempotencyConflict):
            repo.reopen_complaint(conn, **complaint, **dict(winner, reason="不同主張"))
        with pytest.raises(VersionConflict):
            close(conn, complaint)
    current, history = snapshot(conn, **complaint)
    assert current == ("REOPENED", 3, None)
    assert [seq for seq, _ in history] == [2, 3]
    assert history[-1][1]["previous_resolution"] == resolved[2]
    assert history[-1][1]["expected_revision"] == 2
    assert history[-1][1]["evidence"] == winner["evidence"]


def test_replay_after_second_resolution(conn, complaint, app_database_url):
    tenant = complaint["tenant_id"]
    command = request()
    with db.tenant_transaction(conn, tenant):
        close(conn, complaint)
        for invalid in ({"reason": " "}, {"evidence": ""}, {"due_at": datetime.now(timezone.utc) - timedelta(days=1)}):
            with pytest.raises(ValueError):
                repo.reopen_complaint(conn, **complaint, **{**command, **invalid})

    barrier = Barrier(2)

    def retry(_):
        with db.connect(app_database_url) as other, db.tenant_transaction(other, tenant):
            barrier.wait(timeout=10)
            return repo.reopen_complaint(other, **complaint, **command)

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(retry, range(2))) == [3, 3]
    with db.tenant_transaction(conn, tenant):
        assert close(conn, complaint, 3) == 4
        assert repo.reopen_complaint(conn, **complaint, **command) == 3
    current, history = snapshot(conn, **complaint)
    assert current[:2] == ("RESOLVED", 4)
    assert [seq for seq, _ in history] == [2, 3, 4]


def test_follow_up_guards_and_rollback(conn, complaint, tenant_b):
    tenant = complaint["tenant_id"]
    todo = dict(unresolved_items=["補件"], due_at=request()["due_at"], customer_responded=False)
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(VersionConflict):
            repo.follow_up_complaint(conn, **complaint, expected_revision=1, **todo)
        with pytest.raises(VersionConflict):
            close(conn, complaint)
    with pytest.raises(RuntimeError), db.tenant_transaction(conn, tenant):
        repo.follow_up_complaint(conn, **complaint, expected_revision=1, **todo)
        with pytest.raises(VersionConflict):
            repo.follow_up_complaint(conn, **complaint, expected_revision=1, **todo)
        raise RuntimeError("rollback")
    assert snapshot(conn, **complaint) == (("RESOLVING", 1, None), [])


def test_due_queue_tracks_current_revision(conn, complaint, tenant_b):
    tenant = complaint["tenant_id"]
    due = request()["due_at"]
    later = due + timedelta(days=1)
    with db.tenant_transaction(conn, tenant):
        for revision, deadline in enumerate([due, later], start=1):
            repo.follow_up_complaint(conn, **complaint, expected_revision=revision,
                unresolved_items=["等待單據"], due_at=deadline, customer_responded=False)
        assert repo.due_complaints(conn, tenant_id=tenant, as_of=due) == []
        assert repo.due_complaints(conn, tenant_id=tenant_b, as_of=later) == []
        assert repo.due_complaints(conn, tenant_id=tenant, as_of=later) == [
            {"complaint_id": complaint["complaint_id"], "revision": 3,
             "due_at": later.isoformat(), "unresolved_items": ["等待單據"], "active_actions": []}]
        close(conn, complaint, 3)
        assert repo.due_complaints(conn, tenant_id=tenant, as_of=later) == []


def test_reopen_legacy_closed_requires_verification(conn, complaint):
    tenant = complaint["tenant_id"]
    cid = complaint["complaint_id"]
    command = request()
    with db.tenant_transaction(conn, tenant):
        close(conn, complaint)
        # 模擬歷史 CLOSED 資料，重開前須確認原案已驗證。
        previous = conn.execute(
            """UPDATE complaint SET status='CLOSED', verification_state='UNVERIFIED'
                WHERE tenant_id=%s AND id=%s RETURNING resolution""", (tenant, cid),
        ).fetchone()[0]
        with pytest.raises(ValueError, match="verification"):
            repo.reopen_complaint(conn, **complaint, **command)
        conn.execute("""UPDATE complaint SET verification_state='VERIFIED'
                        WHERE tenant_id=%s AND id=%s""", (tenant, cid))
        assert repo.reopen_complaint(conn, **complaint, **command) == 3
        assert repo.due_complaints(conn, tenant_id=tenant, as_of=command["due_at"])[0]["revision"] == 3
    current, history = snapshot(conn, **complaint)
    assert current == ("REOPENED", 3, None)
    assert len(history) == 2
    assert history[-1][1]["previous_status"] == "CLOSED"
    assert history[-1][1]["previous_resolution"] == previous
