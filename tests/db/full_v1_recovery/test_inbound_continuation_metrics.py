"""使用正式 PostgreSQL 收件交易，沿用既有驗簽與接續測試替身。"""
import logging
from uuid import uuid4

import pytest

from tests.db.full_v1_delivery import test_verified_ingress as ingress
from tests.db.full_v1_delivery.test_verified_ingress import canonical_text_binding

LOGGER = "services.ops.inbound_continuation_metrics"


@pytest.fixture
def observations(caplog):
    caplog.set_level(logging.INFO, logger=LOGGER)
    return lambda: [r.msg for r in caplog.records if r.name == LOGGER]


def test_shared_source_and_replays_are_tenant_scoped(conn, tenant_a, tenant_b, observations):
    account = str(uuid4())
    expected = []
    for tenant, outcome in ((tenant_a, "CONTINUED"), (tenant_b, "NOT_CONTINUED")):
        verifier, case, _ = ingress._ingress(tenant, account_id=account, raw={"audio": "private"})
        resolver = ingress.CountingResolver(tenant, case, account)
        if tenant == tenant_b:
            resolver.view = None
        expected.append({"event": "verified_text_continuation", "tenant_id": tenant, "outcome": outcome})
        for attempt in ("CREATED", "DUPLICATE"):
            result = ingress._receive(
                conn, verifier, resolver, inbox_event_id=str(uuid4()), acknowledge=lambda _: None,
            )
            assert result.acknowledged and result.receipt.outcome == attempt
            assert observations() == expected
        assert resolver.calls == ["source-1"]


def test_canonical_no_continuation_lost_ack(conn, canonical_text_binding, observations):
    scope, _, account, binding = canonical_text_binding
    tenant = scope["store"]
    verifier, case, _ = ingress._ingress(tenant, account_id=account, binding=binding)
    resolver = ingress.CountingResolver(tenant, case, account)
    resolver.view = None
    expected = [{"event": "verified_text_continuation", "tenant_id": tenant, "outcome": "NOT_CONTINUED"}]

    def lost_ack(receipt):
        assert receipt.outcome == "CREATED" and observations() == expected
        raise ConnectionError("lost ACK")

    with pytest.raises(ConnectionError, match="lost ACK"):
        ingress._receive(conn, verifier, resolver, canonical_projection=True,
                         inbox_event_id=str(uuid4()), acknowledge=lost_ack)
    replay = ingress._receive(conn, verifier, resolver, canonical_projection=True,
                              inbox_event_id=str(uuid4()), acknowledge=lambda _: None)
    assert replay.acknowledged and replay.receipt.outcome == "DUPLICATE"
    assert resolver.calls == ["source-1"] and observations() == expected


def test_concurrent_projection_once(conn, app_database_url, canonical_text_binding, observations):
    # 沿用兩個 app-role 連線及獨立 ACK 查核，另驗證整段流程僅觀測一次。
    ingress.test_canonical_receiver_concurrent_replay_projects_once_before_both_acks(
        conn, app_database_url, canonical_text_binding,
    )
    assert observations() == [{
        "event": "verified_text_continuation", "tenant_id": canonical_text_binding[0]["store"],
        "outcome": "CONTINUED",
    }]


def test_commit_failure(conn, admin_database_url, app_database_url, tenant_a, observations):
    ingress.test_deferred_postgres_commit_failure_never_acknowledges_or_leaves_ingress(
        conn, admin_database_url, app_database_url, tenant_a,
    )
    assert observations() == []


def test_metrics_failure_preserves_projection_and_ack_retry(
    conn, app_database_url, canonical_text_binding, monkeypatch,
):
    attempts = []

    def fail(record):
        attempts.append(record["outcome"])
        raise RuntimeError("metrics unavailable")

    monkeypatch.setattr(logging.getLogger(LOGGER), "info", fail)
    ingress.test_canonical_receiver_ack_timeout_replays_one_projection_without_changing_quote(
        conn, app_database_url, canonical_text_binding,
    )
    assert attempts == ["CONTINUED"]
