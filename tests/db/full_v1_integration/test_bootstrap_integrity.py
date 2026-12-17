"""正式遷移允許、但不符合離線合成情境的等筆數資料。"""
from uuid import UUID, uuid5

import psycopg
from psycopg.rows import dict_row
import pytest

from db.repository import full_v1
from db.seeds import full_v1 as seed
from test_dev_bootstrap import _migrated_schema, itinerary_snapshot, launch, mark, sandbox


def replace_supplier(conn, store):
    # 0014 禁止 UPDATE/DELETE。只在 sandbox 重建分項，保留所有 FK 與證據檢查。
    with conn.cursor(row_factory=dict_row) as cur:
        items = cur.execute("""SELECT tenant_id, id AS item_id, revision, case_id, work_id,
                               supplier_id, source_version_id, source_version_revision,
                               quote_id, quote_revision, external_ref, status, evidence_id
                               FROM supply_item""").fetchall()
    conn.execute("TRUNCATE supply_item")
    pending = [i for i in items if i["tenant_id"] == UUID(store) and i["status"] == "PENDING"]
    assert len(pending) == 1
    pending[0]["supplier_id"] = uuid5(UUID(store), "supplier-0")
    for item in items:
        full_v1.append_supply(conn, **item)


def change_notification(conn, store):
    assert conn.execute("""UPDATE notification_condition SET required_for_completion=false
                           WHERE tenant_id=%s AND required_for_completion""", (store,)).rowcount == 1


@pytest.mark.parametrize("label,mutate", [("north", replace_supplier), ("south", change_notification)])
def test_reject_misplaced_itinerary_without_repair(sandbox, label, mutate):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch(env)["seeded"]
    with psycopg.connect(**admin) as conn:
        original = itinerary_snapshot(conn)
        mutate(conn, seed.ids(seed.DEFAULT, label)["store"])
        changed = itinerary_snapshot(conn)
        assert tuple(map(len, original)) == tuple(map(len, changed)) == (8, 2)
        assert changed != original
    assert "分項或通知責任" in launch(env, 1)
    with psycopg.connect(**admin) as conn:
        assert itinerary_snapshot(conn) == changed
