"""FV1-CHANNELS-INGRESS-DEV：正式 inbox 首次接收的交易交錯與來源隔離。"""
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import psycopg
import pytest

from db.repository import db
from db.repository.outbox_inbox_repository import InboxOutcome, record_inbound_event


def _event(tenant, account, environment):
    return dict(tenant_id=tenant, event_id=str(uuid4()), connector_account_id=account,
                environment=environment, producer="channel", source_event_id=str(uuid4()),
                raw_hash="a" * 64, raw_payload={"message": "original"})


def _receive(conn, event):
    with db.tenant_transaction(conn, event["tenant_id"]):
        conn.execute("SET LOCAL statement_timeout = '15s'")
        return record_inbound_event(conn, **event)


def _wait_for_blocker(conn, second_pid, future):
    # 由第一筆交易觀察真正的鎖等待，避免用固定延遲猜測第二筆是否已到達。
    deadline = monotonic() + 10
    while monotonic() < deadline:
        if future.done():
            pytest.fail(f"首次交易尚未結束，第二筆已回傳 {future.result().outcome}")
        if conn.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (second_pid,)).fetchone()[0]:
            return
        sleep(0.01)
    pytest.fail("第二筆未等待首次交易")


@pytest.mark.parametrize("account,environment", [
    (str(uuid4()), "MOCK"), (None, "MOCK"), (str(uuid4()), None), (None, None),
])
@pytest.mark.parametrize("outcome", [InboxOutcome.DUPLICATE, InboxOutcome.CONFLICT, InboxOutcome.CREATED])
def test_first_receipt_race(conn, app_database_url, tenant_a, account, environment, outcome):
    original = _event(tenant_a, account, environment)
    replay = dict(original, event_id=str(uuid4()))
    if outcome != InboxOutcome.DUPLICATE:
        replay.update(raw_hash="b" * 64, raw_payload={"message": "changed"})

    with db.connect(app_database_url) as second, ThreadPoolExecutor(max_workers=1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            first = record_inbound_event(conn, **original)
            assert first.outcome == InboxOutcome.CREATED
            assert first.row["id"] == original["event_id"]
            future = pool.submit(_receive, second, replay)
            _wait_for_blocker(conn, second.info.backend_pid, future)
            if outcome == InboxOutcome.CREATED:
                raise psycopg.Rollback()
        result = future.result(timeout=20)

    assert result.outcome == outcome
    winner = replay if outcome == InboxOutcome.CREATED else original
    if winner is original:
        assert result.row == first.row
    assert result.row["id"] == winner["event_id"]
    conflict = outcome == InboxOutcome.CONFLICT
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute("""
            SELECT id::text, raw_hash, raw_payload, processing_status FROM inbox_event
        """).fetchall() == [(winner["event_id"], winner["raw_hash"], winner["raw_payload"],
                             "QUARANTINED" if conflict else "RECEIVED")]
        evidence = conn.execute("""
            SELECT id::text, inbox_event_id::text, conflicting_hash, conflicting_payload
            FROM inbox_event_conflict
        """).fetchall()
        assert evidence == ([(replay["event_id"], original["event_id"], replay["raw_hash"],
                              replay["raw_payload"])] if conflict else [])


@pytest.mark.parametrize("dimension", ["connector_account_id", "tenant_id", "environment"])
def test_independent_sources(conn, app_database_url, tenant_a, tenant_b, dimension):
    original = _event(tenant_a, str(uuid4()), "MOCK")
    other = dict(original, event_id=str(uuid4()))
    other[dimension] = {"connector_account_id": str(uuid4()), "tenant_id": tenant_b,
                        "environment": "SANDBOX"}[dimension]
    with db.connect(app_database_url) as second, db.tenant_transaction(conn, tenant_a):
        assert record_inbound_event(conn, **original).outcome == InboxOutcome.CREATED
        # 不同來源可在首筆仍未提交時獨立完成。
        assert _receive(second, other).outcome == InboxOutcome.CREATED

    for event in (original, other):
        result = _receive(conn, dict(event, event_id=str(uuid4())))
        assert result.outcome == InboxOutcome.DUPLICATE
        assert result.row["id"] == event["event_id"]
        assert result.row["tenant_id"] == event["tenant_id"]


def test_unrelated_primary_key_collision_is_not_a_replay(conn, tenant_a):
    original = _event(tenant_a, None, None)
    assert _receive(conn, original).outcome == InboxOutcome.CREATED
    with pytest.raises(psycopg.errors.UniqueViolation):
        _receive(conn, dict(original, source_event_id=str(uuid4())))
