"""單店 Work 漂移時，正式入口須拒絕重啟並保留兩店現場。"""
import psycopg
import pytest

from db.seeds import full_v1 as seed
from test_dev_bootstrap import _migrated_schema, itinerary_snapshot, launch, mark, sandbox


def snapshot(conn):
    works = conn.execute("""SELECT w.*, w.xmin::text FROM work w
                            ORDER BY tenant_id, id""").fetchall()
    return works, itinerary_snapshot(conn)


@pytest.mark.parametrize("label", ["north", "south"])
def test_reject_draft_without_repair(sandbox, label):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch(env)["seeded"]

    x = seed.ids(seed.DEFAULT, label)
    with psycopg.connect(**admin) as conn:
        assert conn.execute("""UPDATE work SET status='DRAFT'
                               WHERE tenant_id=%(store)s AND id=%(work)s AND status='RUNNING'
                               RETURNING status""", x).fetchall() == [("DRAFT",)]
        changed = snapshot(conn)

    assert "工作不符" in launch(env, 1)
    with psycopg.connect(**admin) as conn:
        assert snapshot(conn) == changed
