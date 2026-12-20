"""保留兩店關聯、訂單與 Work，逐欄驗證固定案件。"""
import psycopg
from psycopg import sql
import pytest

from db.seeds import full_v1 as seed
from test_bootstrap_order_integrity import snapshot as order_snapshot
from test_dev_bootstrap import _migrated_schema, launch, mark, sandbox


def snapshot(admin):
    rows = order_snapshot(admin)
    with psycopg.connect(**admin) as conn:
        rows["links"] = conn.execute("""SELECT c.*, c.xmin::text FROM case_conversation c
                                       ORDER BY tenant_id, case_id, conversation_id""").fetchall()
    return rows


@pytest.mark.parametrize("label", ["north", "south"])
@pytest.mark.parametrize("field,value", [
    ("demand_revision", 2),
    ("status", "ARCHIVED"),
    ("case_type", "APPROVAL"),
])
def test_case_drift(sandbox, label, field, value):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch(env)["seeded"]
    original = snapshot(admin)
    x = seed.ids(seed.DEFAULT, label)
    with psycopg.connect(**admin) as conn:
        assert conn.execute(sql.SQL(
            "UPDATE case_record SET {}=%s WHERE tenant_id=%s AND id=%s"
        ).format(sql.Identifier(field)), (value, x["store"], x["case"])).rowcount == 1

    before = snapshot(admin)
    for key in original.keys() - {"case_record"}:
        assert before[key] == original[key]
    try:
        assert "案件內容不符" in launch(env, 1)
    finally:
        assert snapshot(admin) == before
        print(label, field, value, "兩店重啟前後快照一致", [row[-1] for row in before["case_record"]])


def test_cases_survive_two_restarts(sandbox):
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
            assert len(original["case_record"]) == len(original["links"]) == 2
        assert current == original
