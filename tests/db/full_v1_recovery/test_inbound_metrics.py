"""以合成驗簽結果驗證 PostgreSQL 正式收件與量測的交易邊界。"""
import logging
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from db.repository import db, full_v1
from tests.db.full_v1_delivery import test_verified_ingress as ingress
from tests.db.full_v1_delivery.test_verified_ingress import canonical_text_binding


@pytest.fixture
def observations(caplog):
    logger = "services.ops.inbound_metrics"
    caplog.set_level(logging.INFO, logger=logger)
    return lambda: [r.msg for r in caplog.records if r.name == logger]


def test_concurrent_canonical_replay_then_retry(conn, app_database_url, canonical_text_binding, observations):
    scope, actor, account, binding = canonical_text_binding
    tenant = scope["store"]
    verifier, case, _ = ingress._ingress(tenant, account_id=account, binding=binding)
    resolver = ingress.BlockingResolver(tenant, case, account)
    acks = []

    def submit(connection):
        return ingress._receive(
            connection, verifier, resolver, canonical_projection=True,
            inbox_event_id=str(uuid4()), acknowledge=lambda r: acks.append(r.outcome),
        )

    with db.connect(app_database_url) as first, db.connect(app_database_url) as second, ThreadPoolExecutor(2) as pool:
        initial = pool.submit(submit, first)
        try:
            assert resolver.resolving.wait(timeout=10)
            replay = pool.submit(submit, second)
            with conn.transaction():
                ingress._wait_for_blocker(conn, first.info.backend_pid, second.info.backend_pid, replay)
            assert observations() == acks == []
        finally:
            resolver.release.set()
        results = [initial.result(timeout=20), replay.result(timeout=20), submit(first)]

    expected = ["CREATED", "DUPLICATE", "DUPLICATE"]
    assert [r.receipt.outcome for r in results] == sorted(acks) == expected
    assert len({r.receipt.inbox_event_id for r in results}) == 1
    assert resolver.calls == ["source-1"]
    assert sorted(observations(), key=lambda r: r["outcome"]) == [
        {"event": "verified_text_inbound", "tenant_id": tenant, "outcome": outcome}
        for outcome in expected
    ]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute(
            "SELECT inbox_id::text FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (tenant, binding.thread_id),
        ).fetchall() == [(results[0].receipt.inbox_event_id,)]


def test_shared_source_counts_are_tenant_scoped(conn, tenant_a, tenant_b, observations):
    account = str(uuid4())
    expected = []
    for tenant, attempts in ((tenant_a, 2), (tenant_b, 3)):
        verifier, case, _ = ingress._ingress(tenant, account_id=account)
        resolver = ingress.CountingResolver(tenant, case, account)
        for index in range(attempts):
            outcome = "DUPLICATE" if index else "CREATED"
            expected.append({"event": "verified_text_inbound", "tenant_id": tenant, "outcome": outcome})
            result = ingress._receive(conn, verifier, resolver, inbox_event_id=str(uuid4()),
                                      acknowledge=lambda r: None)
            assert result.acknowledged and result.receipt.outcome == outcome
            assert observations() == expected
        assert resolver.calls == ["source-1"]
        assert len(ingress._inbox_rows(conn, tenant)) == 1


def test_deferred_commit_failure_emits_nothing(conn, admin_database_url, app_database_url, tenant_a, observations):
    # 沿用正式入口的延遲 constraint trigger 故障注入，連同原有 ACK 與回滾斷言一起驗證。
    ingress.test_deferred_postgres_commit_failure_never_acknowledges_or_leaves_ingress(
        conn, admin_database_url, app_database_url, tenant_a,
    )
    assert observations() == []
