"""在既有 CI 的 0013 資料庫核對升級前後完整資料列。"""
import os

import psycopg
from psycopg import sql

from db import migrate
from db.seeds.full_v1 import baseline


def snapshot(conn):
    rows = {table: conn.execute(sql.SQL("SELECT * FROM {} ORDER BY tenant_id,id").format(
        sql.Identifier(table))).fetchall() for table in (
            "case_record", "work", "quote_snapshot", "order_record",
            "execution_authorization", "billing_contract_version", "business_fee_charge"
        )}
    rows["case_conversation"] = conn.execute(
        "SELECT * FROM case_conversation ORDER BY tenant_id, case_id, conversation_id"
    ).fetchall()
    return rows


with psycopg.connect(os.environ["DATABASE_URL"], autocommit=True) as conn:
    with conn.transaction():
        baseline(conn)
    before = snapshot(conn)
    assert all(len(rows) == 2 for rows in before.values())
    migrations = migrate.discover_migrations()
    assert migrate.upgrade(conn, migrations, to="0014") == ["0014"]
    assert before == snapshot(conn)
    assert migrate.downgrade(conn, migrations, "0013") == ["0014"]
    assert before == snapshot(conn)
