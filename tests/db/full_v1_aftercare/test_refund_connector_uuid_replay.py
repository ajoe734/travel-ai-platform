"""Original-route submission replays compare connector UUIDs by identity."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest

from db.repository import db, refund_repository
from db.repository.errors import RefundRouteMismatch


# A fixed legal UUID with alphabetic hex characters makes case normalization
# observable; numeric-only UUIDs would let the former string comparison pass.
CONNECTOR_ID = "a1b2c3d4-e5f6-4a7b-8c9d-e0f1a2b3c4d5"


def _route(tenant_id: str, refund_id: str, connector_id: str = CONNECTOR_ID, **overrides: str) -> dict[str, str]:
    route = {
        "tenant_id": tenant_id,
        "refund_id": refund_id,
        "collector_account": "mock-collector",
        "connector_account_id": connector_id,
        "environment": "MOCK",
    }
    route.update(overrides)
    return route


def _reserve(conn, tenant_id: str, payment_id: str, refund_id: str, key: str = "connector-uuid-replay") -> None:
    with db.tenant_transaction(conn, tenant_id):
        refund_repository.reserve_refund(
            conn, tenant_id=tenant_id, payment_id=payment_id, refund_id=refund_id,
            business_key=key, amount_minor_units=30, currency="TWD",
            currency_scale_ref="iso4217-minor-unit-2",
        )


def _snapshot(conn, tenant_id: str, payment_id: str, refund_id: str) -> tuple[tuple, tuple]:
    with db.tenant_transaction(conn, tenant_id):
        payment = conn.execute(
            """SELECT captured_amount_minor_units, refunded_amount_minor_units, reserved_amount_minor_units
                 FROM payment WHERE tenant_id = %s AND id = %s""",
            (tenant_id, payment_id),
        ).fetchone()
        refund = conn.execute(
            """SELECT id::text, state, connector_account_id::text, environment
                 FROM refund WHERE tenant_id = %s AND id = %s""",
            (tenant_id, refund_id),
        ).fetchone()
    return payment, refund


@pytest.mark.parametrize("alias", [CONNECTOR_ID.upper(), CONNECTOR_ID.replace("-", "")])
def test_original_route_connector_uuid_alias_replays_original_submission(
    conn, tenant_a, case_factory, payment_chain_factory, alias,
):
    payment_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["payment_id"]
    refund_id = str(uuid4())
    _reserve(conn, tenant_a, payment_id, refund_id)

    with db.tenant_transaction(conn, tenant_a):
        refund_repository.submit_refund_to_original_collector(conn, **_route(tenant_a, refund_id))
    original = _snapshot(conn, tenant_a, payment_id, refund_id)

    with db.tenant_transaction(conn, tenant_a):
        refund_repository.submit_refund_to_original_collector(conn, **_route(tenant_a, refund_id, alias))

    assert _snapshot(conn, tenant_a, payment_id, refund_id) == original
    assert original == ((100, 0, 30), (refund_id, "SUBMITTED", CONNECTOR_ID, "MOCK"))


@pytest.mark.parametrize("bad_route", [
    {"connector_id": "b1b2c3d4-e5f6-4a7b-8c9d-e0f1a2b3c4d5"},
    {"collector_account": "other-collector"},
    {"environment": "SANDBOX"},
])
def test_original_route_replay_mismatch_does_not_mutate_refund_or_balance(
    conn, tenant_a, case_factory, payment_chain_factory, bad_route,
):
    payment_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["payment_id"]
    refund_id = str(uuid4())
    _reserve(conn, tenant_a, payment_id, refund_id)
    with db.tenant_transaction(conn, tenant_a):
        refund_repository.submit_refund_to_original_collector(conn, **_route(tenant_a, refund_id))
    original = _snapshot(conn, tenant_a, payment_id, refund_id)

    route = _route(
        tenant_a, refund_id, bad_route.get("connector_id", CONNECTOR_ID),
        **{key: value for key, value in bad_route.items() if key != "connector_id"},
    )
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(RefundRouteMismatch):
            refund_repository.submit_refund_to_original_collector(conn, **route)

    assert _snapshot(conn, tenant_a, payment_id, refund_id) == original


@pytest.mark.parametrize("state", ["PENDING", "UNKNOWN"])
def test_pending_or_unknown_alias_replay_never_resubmits_or_releases_reservation(
    conn, tenant_a, case_factory, payment_chain_factory, state,
):
    payment_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["payment_id"]
    refund_id = str(uuid4())
    _reserve(conn, tenant_a, payment_id, refund_id)
    with db.tenant_transaction(conn, tenant_a):
        refund_repository.submit_refund_to_original_collector(conn, **_route(tenant_a, refund_id))
        refund_repository.mark_refund_awaiting_reconciliation(
            conn, tenant_id=tenant_a, refund_id=refund_id, state=state, evidence={"test": state},
        )
    original = _snapshot(conn, tenant_a, payment_id, refund_id)

    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(ValueError, match="cannot be submitted"):
            refund_repository.submit_refund_to_original_collector(
                conn, **_route(tenant_a, refund_id, CONNECTOR_ID.upper())
            )

    assert _snapshot(conn, tenant_a, payment_id, refund_id) == original
    assert original[0] == (100, 0, 30)


def test_concurrent_alias_replays_and_cross_tenant_request_keep_one_submission(
    app_database_url, conn, tenant_a, tenant_b, case_factory, payment_chain_factory,
):
    payment_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["payment_id"]
    other_payment_id = payment_chain_factory(tenant_b, case_factory(tenant_b), 100)["payment_id"]
    refund_id = str(uuid4())
    _reserve(conn, tenant_a, payment_id, refund_id)

    def replay(other, connector_id: str) -> None:
        with db.tenant_transaction(other, tenant_a):
            other.execute("SET LOCAL statement_timeout = '15s'")
            refund_repository.submit_refund_to_original_collector(
                other, **_route(tenant_a, refund_id, connector_id)
            )

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        other_pid = other.info.backend_pid
        assert other_pid != conn.info.backend_pid
        with db.tenant_transaction(conn, tenant_a):
            refund_repository.submit_refund_to_original_collector(conn, **_route(tenant_a, refund_id))
            pending = pool.submit(replay, other, CONNECTOR_ID.replace("-", "").upper())
            deadline = monotonic() + 8
            while not conn.execute(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (other_pid,)
            ).fetchone()[0]:
                if pending.done():
                    pytest.fail(f"alias replay finished before submission committed: {pending.result()}")
                assert monotonic() < deadline, "alias replay did not wait for submitted refund"
                sleep(0.01)
        pending.result(timeout=15)

    original = _snapshot(conn, tenant_a, payment_id, refund_id)
    with db.tenant_transaction(conn, tenant_b):
        with pytest.raises(ValueError, match="does not exist"):
            refund_repository.submit_refund_to_original_collector(
                conn, **_route(tenant_b, refund_id, CONNECTOR_ID.upper())
            )

    assert _snapshot(conn, tenant_a, payment_id, refund_id) == original
    with db.tenant_transaction(conn, tenant_b):
        assert conn.execute(
            "SELECT reserved_amount_minor_units FROM payment WHERE tenant_id = %s AND id = %s",
            (tenant_b, other_payment_id),
        ).fetchone() == (0,)
