"""UUID value-equivalent Credit replays through the production repository.

The three public operations below used to compare PostgreSQL's canonical UUID
text with request text.  PostgreSQL accepts upper-case and hyphenless UUID
input, so each replay proves that equal UUID values do not create another
ledger/reservation entry merely because their text spelling differs.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg
import pytest

from db.repository import credit_repository, db
from db.repository.errors import IdempotencyConflict
from tests.db.test_credit_remedy import _account, _grant


def _upper(value: str) -> str:
    return str(UUID(str(value))).upper()


def _compact(value: str) -> str:
    return UUID(str(value)).hex


def _variant(value: str | None, style: str) -> str | None:
    if value is None:
        return None
    if style == "upper":
        return _upper(value)
    if style == "compact":
        return _compact(value)
    raise ValueError(style)


def _remedy_action(conn, tenant_id, case_factory, work_factory, payment_chain_factory):
    """Create the real FK target; replay tests must not bypass production schema."""
    case_id = case_factory(tenant_id)
    work_id = work_factory(tenant_id, case_id)
    order_id = payment_chain_factory(tenant_id, case_id, 100)["order_id"]
    preview_id, action_id = str(uuid4()), str(uuid4())
    with db.tenant_transaction(conn, tenant_id):
        conn.execute(
            """INSERT INTO remedy_preview
                    (tenant_id, id, case_id, order_id, work_id, order_revision,
                     policy_version, payload_hash, preview_payload, expires_at)
                VALUES (%s, %s, %s, %s, %s, 1, 'v1', repeat('a', 64), '{}'::jsonb, %s)""",
            (tenant_id, preview_id, case_id, order_id, work_id, datetime.now(timezone.utc) + timedelta(days=1)),
        )
        conn.execute(
            """INSERT INTO remedy_action
                    (tenant_id, id, preview_id, work_id, selected_item_id,
                     action_type, business_key, authorization_ref, state)
                VALUES (%s, %s, %s, %s, 'credit', 'CREDIT_GRANT', %s, '{}'::jsonb, 'RESERVED')""",
            (tenant_id, action_id, preview_id, work_id, action_id),
        )
    return action_id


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


@pytest.mark.parametrize("style", ["upper", "compact"])
def test_issue_credit_grant_replays_equivalent_ids_once(
    conn, tenant_a, case_factory, work_factory, payment_chain_factory, style,
):
    account_id = _account(conn, tenant_a)
    remedy_action_id = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    request = dict(
        tenant_id=tenant_a, grant_id=str(uuid4()), ledger_entry_id=str(uuid4()),
        account_id=account_id, remedy_action_id=remedy_action_id, operation_key="uuid-issue-replay",
        amount_minor_units=100, currency="TWD", terms_version="v1", scope={"channel": "DIRECT"},
        valid_from="2000-01-01T00:00:00Z", expires_at="2100-01-01T00:00:00Z", evidence={"environment": "MOCK"},
    )
    with db.tenant_transaction(conn, tenant_a):
        original = credit_repository.issue_credit_grant(conn, **request)
    tenant_variant = _variant(tenant_a, style)
    with db.tenant_transaction(conn, tenant_variant):
        replay = credit_repository.issue_credit_grant(
            conn, **dict(request, tenant_id=tenant_variant, grant_id=str(uuid4()), ledger_entry_id=str(uuid4()),
                       account_id=_variant(account_id, style), remedy_action_id=_variant(remedy_action_id, style)),
        )
        assert replay == original
        assert _ledger_count(conn, tenant_a, original["id"], "ISSUE") == 1
        assert _grant_balance(conn, tenant_a, original["id"]) == 100


@pytest.mark.parametrize("style", ["upper", "compact"])
def test_reserve_credit_usage_replays_equivalent_uuids_once(conn, tenant_a, case_factory, payment_chain_factory, style):
    account_id = _account(conn, tenant_a)
    grant = _grant(conn, tenant_a, account_id, key="uuid-reservation-grant")
    order_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    request = dict(
        tenant_id=tenant_a, reservation_id=str(uuid4()), account_id=account_id, grant_id=grant["id"],
        order_id=order_id, operation_key="uuid-reservation-replay", amount_minor_units=60, currency="TWD",
    )
    with db.tenant_transaction(conn, tenant_a):
        original = credit_repository.reserve_credit_usage(conn, **request)
    tenant_variant = _variant(tenant_a, style)
    with db.tenant_transaction(conn, tenant_variant):
        replay = credit_repository.reserve_credit_usage(
            conn,
            **dict(request, tenant_id=tenant_variant, reservation_id=str(uuid4()),
                   account_id=_variant(account_id, style), grant_id=_variant(grant["id"], style),
                   order_id=_variant(order_id, style)),
        )
        assert replay == original
        assert conn.execute(
            "SELECT count(*) FROM credit_usage_reservation WHERE tenant_id = %s AND grant_id = %s",
            (tenant_a, grant["id"]),
        ).fetchone()[0] == 1
        assert _grant_balance(conn, tenant_a, grant["id"]) == 100

    with db.tenant_transaction(conn, tenant_a), pytest.raises(IdempotencyConflict):
        credit_repository.reserve_credit_usage(conn, **dict(request, reservation_id=str(uuid4()), amount_minor_units=61))


@pytest.mark.parametrize("style", ["upper", "compact"])
def test_reverse_credit_redemption_replays_equivalent_uuid_once(conn, tenant_a, case_factory, payment_chain_factory, style):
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
    tenant_variant = _variant(tenant_a, style)
    with db.tenant_transaction(conn, tenant_variant):
        credit_repository.reverse_credit_redemption(
            conn, tenant_id=tenant_variant, redemption_entry_id=_variant(redemption_entry_id, style),
            reversal_entry_id=str(uuid4()), reversal_business_key="uuid-reversal-replay",
        )
        assert _ledger_count(conn, tenant_a, grant["id"], "REDEEM") == 1
        assert _ledger_count(conn, tenant_a, grant["id"], "REDEEM_REVERSAL") == 1
        assert _grant_balance(conn, tenant_a, grant["id"]) == 100


def _issue_request(tenant_id, account_id, *, remedy_action_id=None, operation_key="uuid-issue"):
    return dict(
        tenant_id=tenant_id, grant_id=str(uuid4()), ledger_entry_id=str(uuid4()), account_id=account_id,
        remedy_action_id=remedy_action_id, operation_key=operation_key, amount_minor_units=100,
        currency="TWD", terms_version="v1", scope={"channel": "DIRECT"},
        valid_from="2000-01-01T00:00:00Z", expires_at="2100-01-01T00:00:00Z",
        evidence={"environment": "MOCK"},
    )


def test_issue_replay_conflicts_preserve_nullable_remedy_and_business_content(
    conn, tenant_a, case_factory, work_factory, payment_chain_factory,
):
    account_id, alternate_account = _account(conn, tenant_a), _account(conn, tenant_a)
    remedy_id = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    alternate_remedy = _remedy_action(conn, tenant_a, case_factory, work_factory, payment_chain_factory)
    request = _issue_request(tenant_a, account_id, remedy_action_id=remedy_id, operation_key="uuid-content-fence")
    with db.tenant_transaction(conn, tenant_a):
        original = credit_repository.issue_credit_grant(conn, **request)

    conflicts = (
        {"account_id": alternate_account}, {"remedy_action_id": alternate_remedy}, {"remedy_action_id": None},
        {"amount_minor_units": 99}, {"currency": "USD"}, {"terms_version": "v2"},
        {"scope": {"channel": "OTA"}}, {"valid_from": "2001-01-01T00:00:00Z"},
        {"expires_at": "2099-01-01T00:00:00Z"},
    )
    for changed in conflicts:
        with db.tenant_transaction(conn, tenant_a), pytest.raises(IdempotencyConflict):
            credit_repository.issue_credit_grant(
                conn, **dict(request, grant_id=str(uuid4()), ledger_entry_id=str(uuid4()), **changed),
            )
    with db.tenant_transaction(conn, tenant_a):
        assert _ledger_count(conn, tenant_a, original["id"], "ISSUE") == 1

    # A stored NULL cannot silently become an otherwise valid RemedyAction either.
    null_request = _issue_request(tenant_a, account_id, operation_key="uuid-null-remedy-fence")
    with db.tenant_transaction(conn, tenant_a):
        credit_repository.issue_credit_grant(conn, **null_request)
    with db.tenant_transaction(conn, tenant_a), pytest.raises(IdempotencyConflict):
        credit_repository.issue_credit_grant(
            conn, **dict(null_request, grant_id=str(uuid4()), ledger_entry_id=str(uuid4()), remedy_action_id=remedy_id),
        )


def test_reservation_conflicts_and_tenant_isolation_do_not_mutate_winner(
    conn, tenant_a, tenant_b, case_factory, payment_chain_factory,
):
    account_a = _account(conn, tenant_a)
    grant_a = _grant(conn, tenant_a, account_a, key="uuid-reservation-fence")
    order_a = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    request = dict(tenant_id=tenant_a, reservation_id=str(uuid4()), account_id=account_a, grant_id=grant_a["id"],
                   order_id=order_a, operation_key="uuid-reservation-fence", amount_minor_units=60, currency="TWD")
    with db.tenant_transaction(conn, tenant_a):
        winner = credit_repository.reserve_credit_usage(conn, **request)
    alternate_account = _account(conn, tenant_a)
    alternate_grant = _grant(conn, tenant_a, alternate_account, key="uuid-reservation-alternate")
    alternate_order = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    for changed in ({"account_id": alternate_account}, {"grant_id": alternate_grant["id"]},
                    {"order_id": alternate_order}, {"amount_minor_units": 61}, {"currency": "USD"}):
        with db.tenant_transaction(conn, tenant_a), pytest.raises(IdempotencyConflict):
            credit_repository.reserve_credit_usage(conn, **dict(request, reservation_id=str(uuid4()), **changed))
    with db.tenant_transaction(conn, tenant_a):
        assert _grant_balance(conn, tenant_a, grant_a["id"]) == 100

    account_b = _account(conn, tenant_b)
    grant_b = _grant(conn, tenant_b, account_b, key="uuid-reservation-fence")
    order_b = payment_chain_factory(tenant_b, case_factory(tenant_b), 100)["order_id"]
    with db.tenant_transaction(conn, tenant_b):
        isolated = credit_repository.reserve_credit_usage(
            conn, tenant_id=tenant_b, reservation_id=str(uuid4()), account_id=account_b, grant_id=grant_b["id"],
            order_id=order_b, operation_key=request["operation_key"], amount_minor_units=60, currency="TWD",
        )
    assert isolated["id"] != winner["id"]
    with db.tenant_transaction(conn, tenant_a):
        assert _ledger_count(conn, tenant_a, grant_a["id"], "ISSUE") == 1


@pytest.mark.parametrize("operation", ["revoke", "expire"])
@pytest.mark.parametrize("style", ["upper", "compact"])
def test_zero_balance_terminal_replays_return_canonical_grant_id(
    conn, tenant_a, case_factory, payment_chain_factory, operation, style,
):
    account_id = _account(conn, tenant_a)
    grant = _grant(conn, tenant_a, account_id, key=f"uuid-terminal-{operation}")
    order_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    with db.tenant_transaction(conn, tenant_a):
        usage = credit_repository.reserve_credit_usage(
            conn, tenant_id=tenant_a, reservation_id=str(uuid4()), account_id=account_id, grant_id=grant["id"],
            order_id=order_id, operation_key=f"uuid-terminal-redeem-{operation}", amount_minor_units=100, currency="TWD",
        )
        credit_repository.consume_credit_usage(conn, tenant_id=tenant_a, reservation_id=usage["id"], ledger_entry_id=str(uuid4()))
        if operation == "expire":
            # Setup only: the repository remains the path under test for both terminal calls.
            conn.execute("UPDATE credit_grant SET expires_at = clock_timestamp() - interval '1 second' WHERE tenant_id=%s AND id=%s", (tenant_a, grant["id"]))
    invoke = credit_repository.revoke_unused_credit if operation == "revoke" else credit_repository.expire_credit_grant
    operation_key = f"uuid-terminal-{operation}-replay"
    with db.tenant_transaction(conn, tenant_a):
        original = invoke(conn, tenant_id=tenant_a, grant_id=grant["id"], ledger_entry_id=str(uuid4()), operation_key=operation_key)
    tenant_variant = _variant(tenant_a, style)
    with db.tenant_transaction(conn, tenant_variant):
        replay = invoke(
            conn, tenant_id=tenant_variant, grant_id=_variant(grant["id"], style),
            ledger_entry_id=str(uuid4()), operation_key=operation_key,
        )
    assert replay["grant_id"] == str(grant["id"])
    assert replay["grant_id"] == original["grant_id"]
    assert replay["replayed"] is True
    with db.tenant_transaction(conn, tenant_a):
        assert _ledger_count(conn, tenant_a, grant["id"], "REVOKE" if operation == "revoke" else "EXPIRE") == 0


def test_replay_rejects_python_only_urn_uuid_syntax(conn, tenant_a):
    account_id = _account(conn, tenant_a)
    request = _issue_request(tenant_a, account_id, operation_key="uuid-pg-syntax")
    with db.tenant_transaction(conn, tenant_a):
        credit_repository.issue_credit_grant(conn, **request)
    with pytest.raises(psycopg.errors.InvalidTextRepresentation):
        with db.tenant_transaction(conn, tenant_a):
            credit_repository.issue_credit_grant(
                conn, **dict(request, grant_id=str(uuid4()), ledger_entry_id=str(uuid4()), account_id=f"urn:uuid:{account_id}"),
            )


def test_reversal_key_rejects_different_redemption_uuid_without_second_reversal(
    conn, tenant_a, case_factory, payment_chain_factory,
):
    account_id = _account(conn, tenant_a)
    order_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    redemption_ids = []
    for number in (1, 2):
        grant = _grant(conn, tenant_a, account_id, key=f"uuid-reversal-conflict-{number}")
        with db.tenant_transaction(conn, tenant_a):
            usage = credit_repository.reserve_credit_usage(
                conn, tenant_id=tenant_a, reservation_id=str(uuid4()), account_id=account_id, grant_id=grant["id"],
                order_id=order_id, operation_key=f"uuid-reversal-conflict-redeem-{number}", amount_minor_units=10, currency="TWD",
            )
            credit_repository.consume_credit_usage(conn, tenant_id=tenant_a, reservation_id=usage["id"], ledger_entry_id=str(uuid4()))
            redemption_ids.append(conn.execute(
                "SELECT id FROM credit_ledger_entry WHERE tenant_id=%s AND business_key=%s",
                (tenant_a, f"redeem:uuid-reversal-conflict-redeem-{number}"),
            ).fetchone()[0])
    with db.tenant_transaction(conn, tenant_a):
        credit_repository.reverse_credit_redemption(
            conn, tenant_id=tenant_a, redemption_entry_id=redemption_ids[0], reversal_entry_id=str(uuid4()),
            reversal_business_key="uuid-reversal-conflict",
        )
        with pytest.raises(IdempotencyConflict):
            credit_repository.reverse_credit_redemption(
                conn, tenant_id=_upper(tenant_a), redemption_entry_id=_compact(redemption_ids[1]),
                reversal_entry_id=str(uuid4()), reversal_business_key="uuid-reversal-conflict",
            )
        assert conn.execute("SELECT count(*) FROM credit_ledger_entry WHERE tenant_id=%s AND business_key=%s", (tenant_a, "uuid-reversal-conflict")).fetchone()[0] == 1


def _wait_for_block(conn, pending, pid):
    deadline = monotonic() + 8
    while not conn.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", (pid,)).fetchone()[0]:
        if pending.done():
            pytest.fail(f"UUID-alias replay completed before winning transaction committed: {pending.result()}")
        assert monotonic() < deadline, "UUID-alias replay did not wait on advisory lock"
        sleep(0.01)


def test_concurrent_issue_uuid_alias_waits_on_canonical_tenant_lock(app_database_url, conn, tenant_a):
    account_id = _account(conn, tenant_a)
    first = _issue_request(tenant_a, account_id, operation_key="uuid-concurrent-issue")
    second = dict(first, tenant_id=_upper(tenant_a), grant_id=str(uuid4()), ledger_entry_id=str(uuid4()),
                  account_id=_compact(account_id))

    def issue(other):
        with db.tenant_transaction(other, second["tenant_id"]):
            other.execute("SET LOCAL statement_timeout = '15s'")
            return credit_repository.issue_credit_grant(other, **second)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            winner = credit_repository.issue_credit_grant(conn, **first)
            pending = pool.submit(issue, other)
            _wait_for_block(conn, pending, other.info.backend_pid)
        assert pending.result(timeout=20) == winner
    with db.tenant_transaction(conn, tenant_a):
        assert _ledger_count(conn, tenant_a, winner["id"], "ISSUE") == 1


def test_concurrent_reservation_uuid_alias_waits_on_canonical_tenant_lock(
    app_database_url, conn, tenant_a, case_factory, payment_chain_factory,
):
    account_id = _account(conn, tenant_a)
    grant = _grant(conn, tenant_a, account_id, key="uuid-concurrent-reservation")
    order_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    first = dict(tenant_id=tenant_a, reservation_id=str(uuid4()), account_id=account_id, grant_id=grant["id"],
                 order_id=order_id, operation_key="uuid-concurrent-reservation", amount_minor_units=60, currency="TWD")
    second = dict(first, tenant_id=_compact(tenant_a), reservation_id=str(uuid4()), account_id=_upper(account_id),
                  grant_id=_compact(grant["id"]), order_id=_upper(order_id))

    def reserve(other):
        with db.tenant_transaction(other, second["tenant_id"]):
            other.execute("SET LOCAL statement_timeout = '15s'")
            return credit_repository.reserve_credit_usage(other, **second)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            winner = credit_repository.reserve_credit_usage(conn, **first)
            pending = pool.submit(reserve, other)
            _wait_for_block(conn, pending, other.info.backend_pid)
        assert pending.result(timeout=20) == winner
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute("SELECT count(*) FROM credit_usage_reservation WHERE tenant_id=%s AND grant_id=%s", (tenant_a, grant["id"])).fetchone()[0] == 1


def test_concurrent_reversal_uuid_alias_waits_on_canonical_tenant_lock(
    app_database_url, conn, tenant_a, case_factory, payment_chain_factory,
):
    account_id = _account(conn, tenant_a)
    grant = _grant(conn, tenant_a, account_id, key="uuid-concurrent-reversal")
    order_id = payment_chain_factory(tenant_a, case_factory(tenant_a), 100)["order_id"]
    with db.tenant_transaction(conn, tenant_a):
        usage = credit_repository.reserve_credit_usage(
            conn, tenant_id=tenant_a, reservation_id=str(uuid4()), account_id=account_id, grant_id=grant["id"],
            order_id=order_id, operation_key="uuid-concurrent-redemption", amount_minor_units=40, currency="TWD",
        )
        credit_repository.consume_credit_usage(conn, tenant_id=tenant_a, reservation_id=usage["id"], ledger_entry_id=str(uuid4()))
        redemption_id = conn.execute(
            "SELECT id FROM credit_ledger_entry WHERE tenant_id=%s AND business_key=%s",
            (tenant_a, "redeem:uuid-concurrent-redemption"),
        ).fetchone()[0]
    first = dict(tenant_id=tenant_a, redemption_entry_id=redemption_id, reversal_entry_id=str(uuid4()),
                 reversal_business_key="uuid-concurrent-reversal")
    second = dict(first, tenant_id=_upper(tenant_a), redemption_entry_id=_compact(redemption_id), reversal_entry_id=str(uuid4()))

    def reverse(other):
        with db.tenant_transaction(other, second["tenant_id"]):
            other.execute("SET LOCAL statement_timeout = '15s'")
            return credit_repository.reverse_credit_redemption(other, **second)

    with db.connect(app_database_url) as other, ThreadPoolExecutor(max_workers=1) as pool:
        with db.tenant_transaction(conn, tenant_a):
            assert credit_repository.reverse_credit_redemption(conn, **first) is None
            pending = pool.submit(reverse, other)
            _wait_for_block(conn, pending, other.info.backend_pid)
        assert pending.result(timeout=20) is None
    with db.tenant_transaction(conn, tenant_a):
        assert _ledger_count(conn, tenant_a, grant["id"], "REDEEM_REVERSAL") == 1
