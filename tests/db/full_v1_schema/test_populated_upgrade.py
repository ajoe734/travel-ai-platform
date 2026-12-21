"""FV1-DATA 接回新遷移時，從已有案件及授權的 0013 繼續升級。"""
from __future__ import annotations

import hashlib
import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from db import migrate
from db.repository import case_repository, db, work_repository
from db.seeds.full_v1 import baseline as seed_two_tenants


@pytest.fixture
def upgrade_database(admin_database_url):
    # conftest 的 session fixture 已升級共用庫。從 template0 建空庫，
    # 避免對共用庫降版或移除叢集共用的 app_role。
    name = f"fv1_upgrade_{uuid.uuid4().hex}"
    identifier = sql.Identifier(name)
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(identifier))
        try:
            yield make_conninfo(admin_database_url, dbname=name)
        finally:
            admin.execute(sql.SQL("DROP DATABASE {}").format(identifier))


def _seed_legacy_records(admin, database_url):
    tenant = str(uuid.uuid4())
    admin.execute(
        "INSERT INTO tenant (id, name, environment) VALUES (%s, 'FV1-DATA-0012', 'TEST')",
        (tenant,),
    )
    with db.connect(database_url) as conn, db.tenant_transaction(conn, tenant):
        for index in (1, 2):
            case_id, work_id, authorization_id = (str(uuid.uuid4()) for _ in range(3))
            actor = {"actor_kind": "AI_AGENT", "actor_id": str(uuid.uuid4())}
            key = f"booking:fv1-0012:{index}"
            case_repository.create_case(
                conn, tenant_id=tenant, case_id=case_id, case_type="BOOKING",
                demand_revision=index, current_owner=actor,
                next_step={"summary": f"保留舊案承諾 {index}"},
            )
            conn.execute(
                "INSERT INTO case_conversation (tenant_id, case_id, conversation_id) VALUES (%s, %s, %s)",
                (tenant, case_id, uuid.uuid4()),
            )
            work_repository.create_work(
                conn, tenant_id=tenant, work_id=work_id, case_id=case_id,
                work_type="BOOKING", objective=f"確認預約 {index}",
                completion_contract_version="v1", principal=actor,
                completion_conditions=[{"kind": "BOOKING_CONFIRMED"}],
            )
            conn.execute(
                """
                INSERT INTO execution_authorization
                    (tenant_id, id, work_id, root_business_key, capabilities, resource_refs,
                     grant_refs, policy_versions, manifest_hash, issued_at, expiry)
                VALUES (%s, %s, %s, %s, '["booking.create"]', %s, %s, %s, %s,
                        '2026-01-01T00:00:00Z', '2026-01-02T00:00:00Z')
                """,
                (tenant, authorization_id, work_id, key,
                 Jsonb([{"tenant_id": tenant, "id": case_id}]),
                 Jsonb([{"tenant_id": tenant, "id": str(uuid.uuid4())}]),
                 Jsonb([f"booking-v{index}"]), hashlib.sha256(key.encode()).hexdigest()),
            )


def _snapshot(conn):
    # 分表讀取，避免 JOIN 遮蔽多出的孤立紀錄。保留所有舊欄位及時間戳。
    rows = {
        table: conn.execute(
            sql.SQL("SELECT to_jsonb(t) FROM {} AS t ORDER BY tenant_id, id").format(
                sql.Identifier(table)
            )
        ).fetchall()
        for table in ("case_record", "work", "execution_authorization")
    }
    rows["case_conversation"] = conn.execute(
        "SELECT * FROM case_conversation ORDER BY tenant_id, case_id, conversation_id"
    ).fetchall()
    return rows


def test_snapshot_detects_changed_or_missing_link(upgrade_database):
    with psycopg.connect(upgrade_database, autocommit=True) as conn:
        migrate.upgrade(conn, migrate.discover_migrations(), to="0013")
        with conn.transaction():
            seed_two_tenants(conn)
        before = _snapshot(conn)
        links = before["case_conversation"]
        assert len(links) == 2 and links[0][0] != links[1][0]
        key = links[0][:3]
        where = "WHERE tenant_id = %s AND case_id = %s AND conversation_id = %s"
        # 每次只改一筆，還原後再驗下一種偏差。
        for change in (
            "UPDATE case_conversation SET linked_at = linked_at + interval '1 second' ",
            "UPDATE case_conversation SET conversation_id = gen_random_uuid() ",
            "DELETE FROM case_conversation ",
        ):
            with conn.transaction(force_rollback=True):
                assert conn.execute(change + where, key).rowcount == 1
                after = _snapshot(conn)
                # 原本只比較這三表，關聯遺失或錯置仍會通過。
                for table in ("case_record", "work", "execution_authorization"):
                    assert after[table] == before[table]
                assert after["case_conversation"] != links
            assert _snapshot(conn) == before


def test_populated_upgrade_preserves_evidence(upgrade_database):
    migrations = migrate.discover_migrations()
    versions = [f"{number:04d}" for number in range(1, len(migrations) + 1)]
    assert len(versions) >= 14
    assert [migration.version for migration in migrations] == versions

    with psycopg.connect(upgrade_database, autocommit=True) as conn:
        def upgrade(target, expected_new, previous_history):
            assert migrate.upgrade(conn, migrations, to=target) == expected_new
            history = conn.execute(
                "SELECT version, name, applied_at FROM schema_migrations ORDER BY version"
            ).fetchall()
            assert history[:len(previous_history)] == previous_history
            count = int(target) if target else len(migrations)
            assert [(v, name) for v, name, _ in history] == [
                (m.version, m.name) for m in migrations[:count]
            ]
            return history

        history = upgrade("0012", versions[:12], [])
        _seed_legacy_records(conn, upgrade_database)
        baseline = _snapshot(conn)
        assert all(len(rows) == 2 for rows in baseline.values())

        # 固定驗證 0014，再依實際發現的版本升至最新版。
        for target, expected_new in (
            ("0013", ["0013"]),
            ("0013", []),
            ("0014", ["0014"]),
            ("0014", []),
            (None, versions[14:]),
            (None, []),
        ):
            history = upgrade(target, expected_new, history)
            assert _snapshot(conn) == baseline
        assert conn.execute("SELECT tenant_id::text,case_id::text FROM thread_case ORDER BY tenant_id,case_id").fetchall() == [
            (row[0]["tenant_id"], row[0]["id"]) for row in baseline["case_record"]
        ]


def test_thread_backfill_and_refusal(upgrade_database):
    from db.seeds import full_v1 as seed

    migrations = migrate.discover_migrations()
    with psycopg.connect(upgrade_database, autocommit=True) as conn:
        migrate.upgrade(conn, migrations, "0014")
        with conn.transaction():
            seed.baseline(conn)
            seed.enroll(conn, seed.DEFAULT, uuid.uuid4(), "legacy_fixture")
        def snapshot():
            return {table: conn.execute(sql.SQL("SELECT * FROM {} ORDER BY tenant_id").format(
                sql.Identifier(table))).fetchall() for table in (
                    "order_record", "work", "case_record", "case_conversation", "execution_authorization")}
        before = snapshot()
        assert migrate.upgrade(conn, migrations, "0015") == ["0015"]
        assert before == snapshot()
        expected = [(row[0], row[2], row[1]) for row in before["case_conversation"]]
        assert conn.execute("SELECT * FROM thread_case ORDER BY tenant_id").fetchall() == expected
        assert conn.execute("""SELECT t.tenant_id,t.thread_id,o.id FROM thread_case t
                               JOIN order_record o USING (tenant_id,case_id) ORDER BY tenant_id""").fetchall() == [
            (tenant, thread, order[1]) for (tenant, thread, _), order in zip(expected, before["order_record"])]
        assert not conn.execute("SELECT FROM session_grant").fetchall()
        with pytest.raises(psycopg.errors.RaiseException, match="forward-fix"):
            migrate.downgrade(conn, migrations, "0014")
        conn.execute("ROLLBACK")
        assert "0015" in migrate.applied_versions(conn)
        assert before == snapshot()
        assert conn.execute("SELECT * FROM thread_case ORDER BY tenant_id").fetchall() == expected


def test_unlinked_legacy_cases_remain_separate(upgrade_database):
    migrations = migrate.discover_migrations()
    with psycopg.connect(upgrade_database, autocommit=True) as conn:
        migrate.upgrade(conn, migrations, "0014")
        _seed_legacy_records(conn, upgrade_database)
        assert conn.execute("DELETE FROM case_conversation").rowcount == 2
        before = _snapshot(conn)
        assert migrate.upgrade(conn, migrations, "0015") == ["0015"]
        assert _snapshot(conn) == before
        assert conn.execute("""SELECT count(DISTINCT thread_id),count(DISTINCT case_id)
                               FROM thread_case""").fetchone() == (2, 2)
        assert conn.execute("SELECT count(*) FROM channel_session").fetchone() == (0,)
