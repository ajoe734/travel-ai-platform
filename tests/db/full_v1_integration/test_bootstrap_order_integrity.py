"""隔離啟動須拒絕任一店的合成報價或訂單偏差。"""
import psycopg
from psycopg import sql
import pytest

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
def test_order_drift(sandbox, label):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch(env)["seeded"]
    x = seed.ids(seed.DEFAULT, label)
    with psycopg.connect(**admin) as conn:
        assert conn.execute("""UPDATE order_record SET payment_status='PENDING'
                               WHERE tenant_id=%(store)s AND id=%(order)s""", x).rowcount == 1

    before = snapshot(admin)
    assert "訂單不符" in launch(env, 1)
    assert snapshot(admin) == before
