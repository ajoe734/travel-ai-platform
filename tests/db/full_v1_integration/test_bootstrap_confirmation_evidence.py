"""以正式入口驗證兩店的合成確認證據與重啟唯讀行為。"""
from uuid import UUID, uuid5

import psycopg
from psycopg import sql
import pytest

from db.seeds import full_v1 as seed
from test_dev_bootstrap import _migrated_schema, itinerary_snapshot, launch, mark, sandbox


def snapshot(conn):
    evidence = conn.execute("""SELECT e.*, e.xmin::text FROM completion_evidence e
                               ORDER BY tenant_id, id""").fetchall()
    return (*itinerary_snapshot(conn), evidence)


def test_confirmation_evidence_survives_two_restarts(sandbox):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    for run in range(3):
        result = launch(env)
        assert result["seeded"] is (run == 0)
        assert result["application_ready"] is False
        with psycopg.connect(**admin) as conn:
            current = snapshot(conn)
            if run == 0:
                original = current
            assert current == original
            assert tuple(map(len, current)) == (8, 2, 6)
            for label in ("north", "south"):
                x = seed.ids(seed.DEFAULT, label)
                rows = conn.execute("""SELECT i.id, i.status, i.evidence_id, e.work_id::text,
                                      e.external_ref, e.source_account, e.evidence_type,
                                      e.environment, e.source_revision, e.verifier_version
                                      FROM supply_item i LEFT JOIN completion_evidence e
                                        ON (e.tenant_id,e.work_id,e.id) = (i.tenant_id,i.work_id,i.evidence_id)
                                      WHERE i.tenant_id=%s""", (x["store"],)).fetchall()
                assert len(rows) == 4
                for index in range(4):
                    item = uuid5(uuid5(UUID(x["store"]), f"supplier-{index}"), "segment")
                    if index == 3:
                        assert (item, "PENDING", *([None] * 8)) in rows
                    else:
                        assert (item, "CONFIRMED", uuid5(item, "confirmation"), x["work"],
                                str(item), x["account"], "SUPPLY_CONFIRMED", "MOCK",
                                "etag-1", "v1") in rows


@pytest.mark.parametrize("label,field,value", [
    ("north", "source_account", str(uuid5(UUID(seed.ids(seed.DEFAULT, "north")["store"]), "DIRECT"))),
    ("south", "source_account", seed.ids(seed.DEFAULT, "north")["account"]),
    ("north", "source_revision", "etag-2"),
    ("south", "verifier_version", "v2"),
])
def test_reject_misplaced_confirmation_without_repair(sandbox, label, field, value):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch(env)["seeded"]
    store = UUID(seed.ids(seed.DEFAULT, label)["store"])
    item = uuid5(uuid5(store, "supplier-1"), "segment")
    with psycopg.connect(**admin) as conn:
        original = snapshot(conn)
        # 0002 禁止原地改證據。只在隔離庫修改副本，再經 0014 的 FK 和觸發器寫回。
        conn.execute("CREATE TEMP TABLE confirmations AS TABLE completion_evidence")
        conn.execute("CREATE TEMP TABLE segments AS TABLE supply_item")
        conn.execute("CREATE TEMP TABLE notices AS TABLE notification_condition")
        assert conn.execute(sql.SQL("UPDATE confirmations SET {}=%s WHERE tenant_id=%s AND id=%s")
                            .format(sql.Identifier(field)),
                            (value, store, uuid5(item, "confirmation"))).rowcount == 1
        conn.execute("TRUNCATE completion_evidence, supply_item, notification_condition")
        conn.execute("INSERT INTO completion_evidence TABLE confirmations")
        conn.execute("""INSERT INTO supply_item (tenant_id,id,revision,case_id,work_id,supplier_id,
                        source_version_id,source_version_revision,quote_id,quote_revision,status,
                        hold_until,external_ref,evidence_id)
                        SELECT tenant_id,id,revision,case_id,work_id,supplier_id,source_version_id,
                        source_version_revision,quote_id,quote_revision,status,hold_until,
                        external_ref,evidence_id FROM segments""")
        conn.execute("INSERT INTO notification_condition TABLE notices")
        changed = snapshot(conn)
        assert tuple(map(len, changed)) == (8, 2, 6)
        for before, after in zip(original[:2], changed[:2]):
            assert [r[:-1] for r in before] == [r[:-1] for r in after]
        assert sum(a[:-1] != b[:-1] for a, b in zip(original[2], changed[2])) == 1
    assert "確認證據不符" in launch(env, 1)
    with psycopg.connect(**admin) as conn:
        assert snapshot(conn) == changed
