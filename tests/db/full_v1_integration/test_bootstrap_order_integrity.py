"""隔離啟動須拒絕任一店的合成報價或訂單偏差。"""
import psycopg
from psycopg import sql
import pytest

from db.repository import case_repository
from db.seeds import full_v1 as seed
from test_dev_bootstrap import _migrated_schema, itinerary_snapshot, launch, mark, sandbox


def snapshot(admin):
    with psycopg.connect(**admin) as conn:
        rows = {}
        for table in ("case_record", "work", "quote_snapshot", "order_record", "completion_evidence"):
            rows[table] = conn.execute(sql.SQL(
                "SELECT r.*, r.xmin::text FROM {} r ORDER BY tenant_id, id"
            ).format(sql.Identifier(table))).fetchall()
        rows["itinerary"] = itinerary_snapshot(conn)
        return rows


@pytest.mark.parametrize("label", ["north", "south"])
@pytest.mark.parametrize("field,value", [
    ("payment_status", "PENDING"),
    ("supplier_booking_status", "UNKNOWN"),
    ("status", "CANCELLED"),
    ("total_amount_minor_units", "1801"),
    ("total_currency", "USD"),
    ("total_currency_scale_ref", "iso4217-USD"),
    ("revision", 2),
    ("case_id", "00000000-0000-4000-8000-000000000002"),
    ("id", "00000000-0000-4000-8000-000000000001"),
])
def test_order_drift(sandbox, label, field, value):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch(env)["seeded"]
    x = seed.ids(seed.DEFAULT, label)
    with psycopg.connect(**admin) as conn:
        if field == "case_id":
            case_repository.create_case(
                conn, tenant_id=x["store"], case_id=value, case_type="BOOKING", demand_revision=1,
                current_owner={"actor_kind": "AI_AGENT", "actor_id": str(seed.DEFAULT)},
                next_step={"summary": "同店另一案件"},
            )
        assert conn.execute(sql.SQL(
            "UPDATE order_record SET {}=%s WHERE tenant_id=%s AND id=%s"
        ).format(sql.Identifier(field)), (value, x["store"], x["order"])).rowcount == 1

    before = snapshot(admin)
    assert "訂單不符" in launch(env, 1)
    assert snapshot(admin) == before


@pytest.mark.parametrize("label", ["north", "south"])
@pytest.mark.parametrize("redirect", [False, True])
def test_additional_quote(sandbox, label, redirect):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch(env)["seeded"]
    x = seed.ids(seed.DEFAULT, label)
    with psycopg.connect(**admin) as conn:
        # 0004 禁止改寫快照，另建同案報價，保留分項的原引用。
        quote, = conn.execute("""INSERT INTO quote_snapshot
            (tenant_id, id, case_id, content, content_hash, total_amount_minor_units,
             total_currency, total_currency_scale_ref)
            SELECT tenant_id, gen_random_uuid(), case_id, content, content_hash, '1801',
                   total_currency, total_currency_scale_ref
            FROM quote_snapshot WHERE tenant_id=%(store)s AND id=%(quote)s RETURNING id""", x).fetchone()
        if redirect:
            assert conn.execute("""UPDATE order_record SET quote_id=%s
                                   WHERE tenant_id=%s AND id=%s""",
                                (quote, x["store"], x["order"])).rowcount == 1

    before = snapshot(admin)
    assert ("訂單不符" if redirect else "報價不符") in launch(env, 1)
    assert snapshot(admin) == before


def test_orders_survive_two_restarts(sandbox):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    for run in range(3):
        result = launch(env)
        assert result["seeded"] is (run == 0)
        assert result["mode"] == "offline"
        assert result["application_ready"] is False
        current = snapshot(admin)
        if run == 0:
            original = current
            assert len(original["order_record"]) == len(original["quote_snapshot"]) == 2
        assert current == original
