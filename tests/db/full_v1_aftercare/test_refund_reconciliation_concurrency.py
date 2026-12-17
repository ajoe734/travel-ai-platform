"""FV1-AFTERCARE 接回點：查核中的原退款與另一渠道競爭同一付款餘額。

渠道以獨立連線及不同業務鍵表示，原收款路徑不變。僅模擬外部回覆。
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from db.repository import db, refund_repository
from db.repository.errors import InsufficientRefundBalance


def _reserve(conn, tenant, payment, key, amount, refund_id=None):
    return refund_repository.reserve_refund(
        conn, tenant_id=tenant, payment_id=payment, refund_id=refund_id or str(uuid4()),
        business_key=key, amount_minor_units=amount, currency="TWD",
        currency_scale_ref="iso4217-minor-unit-2",
    )


def _snapshot(conn, tenant, payment):
    with db.tenant_transaction(conn, tenant):
        totals = conn.execute(
            """SELECT captured_amount_minor_units, refunded_amount_minor_units,
                      reserved_amount_minor_units
                 FROM payment WHERE tenant_id = %s AND id = %s""",
            (tenant, payment),
        ).fetchone()
        rows = conn.execute(
            """SELECT business_key, id::text, amount_minor_units, state,
                      provider_refund_id, source_revision, evidence
                 FROM refund WHERE tenant_id = %s AND payment_id = %s
                 ORDER BY business_key""",
            (tenant, payment),
        ).fetchall()
    return totals, rows


@pytest.mark.parametrize("state", ["PENDING", "UNKNOWN"])
@pytest.mark.parametrize("request_amount", [30, 40])
def test_reconciliation_racing_another_channel_and_replays(
    app_database_url, conn, tenant_a, tenant_b, case_factory, payment_chain_factory,
    state, request_amount,
):
    payment = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["payment_id"]
    other = payment_chain_factory(tenant_b, case_factory(tenant_b), 100)["payment_id"]
    refund_id = str(uuid4())
    # 刻意重用租戶內識別碼及業務鍵，讓誤套用的成功回執能被觀察到。
    with db.tenant_transaction(conn, tenant_b):
        _reserve(conn, tenant_b, other, "channel-a", 15, refund_id)
    control = ((100, 0, 15), [("channel-a", refund_id, 15, "RESERVED", None, None, None)])
    assert _snapshot(conn, tenant_b, other) == control

    evidence = {"processing": True} if state == "PENDING" else {"timeout": True}
    with db.connect(app_database_url) as original:
        with db.tenant_transaction(original, tenant_a):
            _reserve(original, tenant_a, payment, "channel-a", 70, refund_id)
            refund_repository.submit_refund_to_original_collector(
                original, tenant_id=tenant_a, refund_id=refund_id,
                collector_account="mock-collector", connector_account_id=str(uuid4()),
                environment="MOCK",
            )
        with db.tenant_transaction(original, tenant_a):
            refund_repository.mark_refund_awaiting_reconciliation(
                original, tenant_id=tenant_a, refund_id=refund_id, state=state, evidence=evidence,
            )

    def check(expected_totals, expected_rows):
        totals, rows = _snapshot(conn, tenant_a, payment)
        assert totals == expected_totals
        assert rows == expected_rows
        captured, refunded, reserved = totals
        assert refunded + reserved <= captured
        assert _snapshot(conn, tenant_b, other) == control
        return captured - refunded - reserved

    held = [("channel-a", refund_id, 70, state, None, None, evidence)]
    with db.connect(app_database_url) as channel:
        assert _snapshot(channel, tenant_a, payment) == ((100, 0, 70), held)
        with db.tenant_transaction(channel, tenant_a):
            with pytest.raises(InsufficientRefundBalance):
                _reserve(channel, tenant_a, payment, "channel-b-over", 40)
    assert check((100, 0, 70), held) == 30

    def replay_key(expected_state):
        with db.tenant_transaction(conn, tenant_a):
            replay = _reserve(conn, tenant_a, payment, "channel-a", 70)
            assert str(replay["id"]) == refund_id
            assert replay["state"] == expected_state

    replay_key(state)
    assert check((100, 0, 70), held) == 30

    barrier = Barrier(2, timeout=10)
    new_id = str(uuid4())

    def receipt(session):
        refund_repository.mark_refund_succeeded(
            session, tenant_id=tenant_a, refund_id=refund_id,
            provider_refund_id="mock-refund", source_revision="v1", evidence={"settled": True},
        )

    def reserve_other_channel(session):
        if request_amount == 40:
            with pytest.raises(InsufficientRefundBalance):
                _reserve(session, tenant_a, payment, "channel-b", 40, new_id)
        else:
            _reserve(session, tenant_a, payment, "channel-b", 30, new_id)

    def race(action):
        with db.connect(app_database_url) as session:
            with db.tenant_transaction(session, tenant_a):
                session.execute("SET LOCAL statement_timeout = '15s'")
                barrier.wait()
                action(session)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(race, action) for action in (receipt, reserve_other_channel)]
        for future in futures:
            future.result()

    settled = [("channel-a", refund_id, 70, "SUCCEEDED", "mock-refund", "v1", {"settled": True})]
    if request_amount == 30:
        settled.append(("channel-b", new_id, 30, "RESERVED", None, None, None))
    totals = (100, 70, 30 if request_amount == 30 else 0)
    check(totals, settled)
    replay_key("SUCCEEDED")
    check(totals, settled)
    with db.tenant_transaction(conn, tenant_a):
        receipt(conn)
    check(totals, settled)
