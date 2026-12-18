"""退款與原付款同幣別仍須核對精度版本。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest

from db.repository import db, refund_repository as refunds
from db.repository.errors import IdempotencyConflict, InsufficientRefundBalance, RefundRouteMismatch


@pytest.fixture
def request_data(tenant_a, case_factory, payment_chain_factory):
    chain = payment_chain_factory(tenant_a, case_factory(tenant_a), 100, currency_scale_ref="scale-v1")
    return dict(tenant_id=tenant_a, payment_id=chain["payment_id"], refund_id=str(uuid4()),
                business_key="first", amount_minor_units=30, currency="TWD", currency_scale_ref="scale-v1")


def _snapshot(conn, data):
    ids = data["tenant_id"], data["payment_id"]
    with db.tenant_transaction(conn, ids[0]):
        totals = conn.execute(
            """SELECT captured_amount_minor_units, reserved_amount_minor_units, refunded_amount_minor_units
               FROM payment WHERE tenant_id = %s AND id = %s""", ids,
        ).fetchone()
        rows = conn.execute(
            """SELECT id::text, business_key, currency_scale_ref, state, connector_account_id::text, environment
               FROM refund WHERE tenant_id = %s AND payment_id = %s""", ids,
        ).fetchall()
    return totals, rows


def _reserve(conn, data):
    with db.tenant_transaction(conn, data["tenant_id"]):
        try:
            return refunds.reserve_refund(conn, **data)
        except InsufficientRefundBalance:
            # 捕捉後仍提交，避免 rollback 掩蓋扣額。
            return None


def test_first_scale_mismatch(conn, request_data):
    result = _reserve(conn, dict(request_data, currency_scale_ref="scale-v2"))
    assert _snapshot(conn, request_data) == ((100, 0, 0), [])
    assert result is None


def test_matching_replay_and_conflict(conn, request_data):
    first = _reserve(conn, request_data)
    replay = dict(request_data, refund_id=str(uuid4()))
    assert _reserve(conn, replay) == first
    with db.tenant_transaction(conn, request_data["tenant_id"]):
        with pytest.raises(IdempotencyConflict):
            refunds.reserve_refund(conn, **dict(replay, currency_scale_ref="scale-v2"))
    assert _snapshot(conn, request_data) == (
        (100, 30, 0), [(request_data["refund_id"], "first", "scale-v1", "RESERVED", None, None)]
    )


@pytest.mark.parametrize("submitted", [False, True])
def test_historical_mismatch_blocks_dispatch_and_replay(conn, request_data, submitted):
    data = request_data
    _reserve(conn, data)
    route = dict(tenant_id=data["tenant_id"], refund_id=data["refund_id"], collector_account="mock-collector",
                 connector_account_id=str(uuid4()), environment="MOCK")
    with db.tenant_transaction(conn, data["tenant_id"]):
        if submitted:
            refunds.submit_refund_to_original_collector(conn, **route)
            refunds.submit_refund_to_original_collector(conn, **route)
        # 模擬舊版已寫入的異常退款，讓請求與退款一致、與原付款不同。
        conn.execute("UPDATE refund SET currency_scale_ref = 'scale-v2' WHERE tenant_id = %s AND id = %s",
                     (data["tenant_id"], data["refund_id"]))
    before = _snapshot(conn, data)
    provider = Mock()
    try:
        with db.tenant_transaction(conn, data["tenant_id"]):
            refunds.submit_refund_to_original_collector(conn, **route)
    except RefundRouteMismatch:
        pass
    else:
        provider()
    assert _snapshot(conn, data) == before
    provider.assert_not_called()
    assert _reserve(conn, dict(data, currency_scale_ref="scale-v2")) is None
    assert _snapshot(conn, data) == before


def test_concurrent_scales(app_database_url, conn, request_data):
    barrier = Barrier(2, timeout=10)
    wrong = dict(request_data, refund_id=str(uuid4()), business_key="other", currency_scale_ref="scale-v2")

    def worker(connection, data):
        barrier.wait()
        return _reserve(connection, data)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        assert other.info.backend_pid != conn.info.backend_pid
        pending = pool.submit(worker, other, wrong)
        valid = worker(conn, request_data)
        invalid = pending.result(timeout=15)
    assert _snapshot(conn, request_data) == (
        (100, 30, 0), [(request_data["refund_id"], "first", "scale-v1", "RESERVED", None, None)]
    )
    assert valid is not None and invalid is None
