"""UUID value-equivalent Credit replays through the production repository.

The three public operations below used to compare PostgreSQL's canonical UUID
text with request text.  PostgreSQL accepts upper-case and hyphenless UUID
input, so each replay proves that equal UUID values do not create another
ledger/reservation entry merely because their text spelling differs.
"""
from __future__ import annotations

from uuid import UUID, uuid4

import pytest

from db.repository import credit_repository, db
from db.repository.errors import IdempotencyConflict
from tests.db.test_credit_remedy import _account, _grant


def _upper(value: str) -> str:
    return str(UUID(str(value))).upper()


def _compact(value: str) -> str:
    return UUID(str(value)).hex


def _ledger_count(conn, tenant_id, grant_id, entry_type):
    return conn.execute(
        """SELECT count(*) FROM credit_ledger_entry
             WHERE tenant_id = %s AND grant_id = %s AND entry_type = %s""",
        (tenant_id, grant_id, entry_type),
    ).fetchone()[0]


def _grant_balance(conn, tenant_id, grant_id):
    return conn.execute(
        """SELECT COALESCE(SUM(CASE WHEN entry_type IN ('ISSUE', 'REDEEM_REVERSAL')
                                     THEN amount_minor_units ELSE -amount_minor_units END), 0)
             FROM credit_ledger_entry WHERE tenant_id = %s AND grant_id = %s""",
        (tenant_id, grant_id),
    ).fetchone()[0]


def test_issue_credit_grant_replays_equivalent_account_uuid_once(conn, tenant_a):
    account_id = _account(conn, tenant_a)
    request = dict(
        tenant_id=tenant_a, grant_id=str(uuid4()), ledger_entry_id=str(uuid4()),
        account_id=account_id, remedy_action_id=None, operation_key="uuid-issue-replay",
        amount_minor_units=100, currency="TWD", terms_version="v1", scope={"channel": "DIRECT"},
        valid_from="2000-01-01T00:00:00Z", expires_at="2100-01-01T00:00:00Z", evidence={"environment": "MOCK"},
    )
    with db.tenant_transaction(conn, tenant_a):
        original = credit_repository.issue_credit_grant(conn, **request)
    for account_variant in (_upper(account_id), _compact(account_id)):
        with db.tenant_transaction(conn, tenant_a):
            replay = credit_repository.issue_credit_grant(
                conn, **dict(request, grant_id=str(uuid4()), ledger_entry_id=str(uuid4()), account_id=account_variant),
            )
            assert replay == original
            assert _ledger_count(conn, tenant_a, original["id"], "ISSUE") == 1
            assert _grant_balance(conn, tenant_a, original["id"]) == 100


def test_reserve_credit_usage_replays_equivalent_uuids_once(conn, tenant_a, case_factory, payment_chain_factory):
    account_id = _account(conn, tenant_a)
    grant = _grant(conn, tenant_a, account_id, key="uuid-reservation-grant")
    order_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    request = dict(
        tenant_id=tenant_a, reservation_id=str(uuid4()), account_id=account_id, grant_id=grant["id"],
        order_id=order_id, operation_key="uuid-reservation-replay", amount_minor_units=60, currency="TWD",
    )
    with db.tenant_transaction(conn, tenant_a):
        original = credit_repository.reserve_credit_usage(conn, **request)
    for account_variant, grant_variant, order_variant in (
        (_upper(account_id), _upper(grant["id"]), _upper(order_id)),
        (_compact(account_id), _compact(grant["id"]), _compact(order_id)),
    ):
        with db.tenant_transaction(conn, tenant_a):
            replay = credit_repository.reserve_credit_usage(
                conn,
                **dict(request, reservation_id=str(uuid4()), account_id=account_variant,
                       grant_id=grant_variant, order_id=order_variant),
            )
            assert replay == original
            assert conn.execute(
                "SELECT count(*) FROM credit_usage_reservation WHERE tenant_id = %s AND grant_id = %s",
                (tenant_a, grant["id"]),
            ).fetchone()[0] == 1
            assert _grant_balance(conn, tenant_a, grant["id"]) == 100

    with db.tenant_transaction(conn, tenant_a), pytest.raises(IdempotencyConflict):
        credit_repository.reserve_credit_usage(conn, **dict(request, reservation_id=str(uuid4()), amount_minor_units=61))


def test_reverse_credit_redemption_replays_equivalent_uuid_once(conn, tenant_a, case_factory, payment_chain_factory):
    account_id = _account(conn, tenant_a)
    grant = _grant(conn, tenant_a, account_id, key="uuid-reversal-grant")
    order_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    with db.tenant_transaction(conn, tenant_a):
        usage = credit_repository.reserve_credit_usage(
            conn, tenant_id=tenant_a, reservation_id=str(uuid4()), account_id=account_id,
            grant_id=grant["id"], order_id=order_id, operation_key="uuid-reversal-redeem",
            amount_minor_units=40, currency="TWD",
        )
        credit_repository.consume_credit_usage(
            conn, tenant_id=tenant_a, reservation_id=usage["id"], ledger_entry_id=str(uuid4()),
        )
        redemption_entry_id = conn.execute(
            """SELECT id FROM credit_ledger_entry
                 WHERE tenant_id = %s AND grant_id = %s AND entry_type = 'REDEEM'""",
            (tenant_a, grant["id"]),
        ).fetchone()[0]

    with db.tenant_transaction(conn, tenant_a):
        credit_repository.reverse_credit_redemption(
            conn, tenant_id=tenant_a, redemption_entry_id=redemption_entry_id,
            reversal_entry_id=str(uuid4()), reversal_business_key="uuid-reversal-replay",
        )
    for redemption_variant in (_upper(redemption_entry_id), _compact(redemption_entry_id)):
        with db.tenant_transaction(conn, tenant_a):
            credit_repository.reverse_credit_redemption(
                conn, tenant_id=tenant_a, redemption_entry_id=redemption_variant,
                reversal_entry_id=str(uuid4()), reversal_business_key="uuid-reversal-replay",
            )
            assert _ledger_count(conn, tenant_a, grant["id"], "REDEEM") == 1
            assert _ledger_count(conn, tenant_a, grant["id"], "REDEEM_REVERSAL") == 1
            assert _grant_balance(conn, tenant_a, grant["id"]) == 100
