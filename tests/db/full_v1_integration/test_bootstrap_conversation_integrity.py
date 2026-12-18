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
@pytest.mark.parametrize("replace", [False, True])
def test_missing_conversation(sandbox, label, replace):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    assert launch(env)["seeded"]
    x = seed.ids(seed.DEFAULT, label)
    with psycopg.connect(**admin) as conn:
        assert conn.execute("""DELETE FROM case_conversation
                               WHERE tenant_id=%(store)s AND case_id=%(case)s
                               AND conversation_id=%(conversation)s""", x).rowcount == 1
        if replace:
            conn.execute("""INSERT INTO case_conversation (tenant_id, case_id, conversation_id)
                            VALUES (%(store)s, %(case)s, gen_random_uuid())""", x)

    before = snapshot(admin)
    assert "案件對話關聯不符" in launch(env, 1)
    assert snapshot(admin) == before


def test_fixed_conversations_survive_two_restarts(sandbox):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
    expected = set()
    for label in ("north", "south"):
        x = seed.ids(seed.DEFAULT, label)
        expected.add((x["store"], x["case"], x["conversation"]))

    for run in range(3):
        result = launch(env)
        assert result["seeded"] is (run == 0)
        assert result["application_ready"] is False
        current = snapshot(admin)
        if run == 0:
            original = current
            assert {tuple(map(str, row[:3])) for row in current[0]} == expected
        assert current == original
