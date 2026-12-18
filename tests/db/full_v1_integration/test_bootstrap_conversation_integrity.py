"""逐店驗證固定案件對話關聯，重啟不得改寫任一店的資料。"""
import psycopg
import pytest

from db.seeds import full_v1 as seed
from test_dev_bootstrap import _migrated_schema, itinerary_snapshot, launch, mark, sandbox


def snapshot(admin):
    with psycopg.connect(**admin) as conn:
        links = conn.execute("""SELECT c.*, c.xmin::text FROM case_conversation c
                                ORDER BY tenant_id, case_id, conversation_id""").fetchall()
        cases = conn.execute("""SELECT c.*, c.xmin::text FROM case_record c
                                ORDER BY tenant_id, id""").fetchall()
        works = conn.execute("""SELECT w.*, w.xmin::text FROM work w
                                ORDER BY tenant_id, id""").fetchall()
        return links, cases, works, itinerary_snapshot(conn)


@pytest.mark.parametrize("label", ["north", "south"])
def test_missing_conversation(sandbox, label):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch(env)["seeded"]
    x = seed.ids(seed.DEFAULT, label)
    with psycopg.connect(**admin) as conn:
        assert conn.execute("""DELETE FROM case_conversation
                               WHERE tenant_id=%(store)s AND case_id=%(case)s
                               AND conversation_id=%(conversation)s""", x).rowcount == 1

    before = snapshot(admin)
    try:
        assert "案件對話關聯不符" in launch(env, 1)
    finally:
        after = snapshot(admin)
        print(label, before[0], after[0], "unchanged", before == after)
        assert after == before
