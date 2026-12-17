"""只在專用本機測試叢集建立全新的資料庫，生命週期由外部環境負責。"""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from uuid import uuid4, uuid5

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
import pytest

from db.repository import db, full_v1
from db.seeds import full_v1 as seed
from scripts.run_full_v1 import MARKER, configuration

SCRIPT = Path(__file__).resolve().parents[3] / "scripts/run_full_v1.py"


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema():
    # 覆寫 tests/db/conftest.py 的自動遷移，讓入口自己處理空庫。
    pass


@pytest.fixture
def sandbox():
    url = os.environ.get("ENG02_ADMIN_DATABASE_URL")
    if not url:
        pytest.skip("需要隔離 PostgreSQL 的 ENG02_ADMIN_DATABASE_URL")
    config = conninfo_to_dict(url)
    assert set(config) <= {"host", "port", "user", "password", "dbname"}
    assert config["host"] in ("localhost", "127.0.0.1")
    assert config["dbname"] == "postgres" and config["user"] == "postgres"
    assert not any(k.startswith("PG") for k in os.environ)
    name = "fv1_dev_" + secrets.token_hex(8)
    env = dict(FV1_DEV_DB=name, FV1_DEV_PORT=config.get("port", "5432"),
               FV1_DEV_ADMIN_PASSWORD=config["password"], FV1_DEV_APP_PASSWORD=secrets.token_hex(24))
    admin, app = configuration(env)
    role = sql.Identifier(app["user"])
    with psycopg.connect(**dict(admin, dbname="postgres"), autocommit=True) as conn:
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname='app_role'").fetchone():
            conn.execute("CREATE ROLE app_role NOLOGIN NOINHERIT")
        conn.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
            role, sql.Literal(app["password"])))
        conn.execute(sql.SQL("GRANT app_role TO {}").format(role))
        conn.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
    return env, admin, app


def launch(env, expected=0):
    result = subprocess.run([sys.executable, SCRIPT], env=env, text=True,
                            capture_output=True, timeout=90)
    assert result.returncode == expected, result.stderr
    return json.loads(result.stdout) if not expected else result.stderr


def mark(conn, name):
    conn.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(
        sql.Identifier(name), sql.Literal(MARKER)))


def itinerary_snapshot(conn):
    return (
        conn.execute("""SELECT i.*, i.xmin::text FROM supply_item i
                        ORDER BY tenant_id, id, revision""").fetchall(),
        conn.execute("""SELECT n.*, n.xmin::text FROM notification_condition n
                        ORDER BY tenant_id, id""").fetchall(),
    )


def test_bootstrap_and_two_restarts(sandbox):
    env, admin, app = sandbox
    assert "可拋棄" in launch(env, 1)
    with psycopg.connect(**admin) as conn:
        assert conn.execute("SELECT to_regclass('tenant')").fetchone() == (None,)
        mark(conn, admin["dbname"])
    for index in range(3):
        assert launch(env) == dict(mode="offline", application_ready=False, seeded=index == 0,
                                   stores=2, works=2, source_versions=2)
        with psycopg.connect(**admin) as conn:
            snapshot = conn.execute("""SELECT t.id,w.id,v.id,w.xmin::text,v.xmin::text
                                       FROM tenant t JOIN work w ON w.tenant_id=t.id
                                       JOIN source_version v ON v.tenant_id=t.id ORDER BY t.id""").fetchall()
            itinerary = itinerary_snapshot(conn)
            if index == 0:
                original_itinerary = itinerary
                assert tuple(map(len, itinerary)) == (8, 2)
                original = snapshot
            assert itinerary == original_itinerary
            assert len(snapshot) == 2 and snapshot == original
    with db.connect(make_conninfo(**app)) as client:
        north, south = (seed.ids(seed.DEFAULT, label) for label in ("north", "south"))
        with full_v1.store_transaction(client, tenant_id=north["store"],
                                       actor_id=uuid5(seed.DEFAULT, "dev-actor")):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), client.transaction():
                client.execute("INSERT INTO source_account VALUES (%s,%s,%s,'OTA')",
                               (south["store"], uuid4(), uuid4()))
        with pytest.raises(PermissionError):
            with full_v1.store_transaction(client, tenant_id=seed.ids(seed.DEFAULT, "north")["store"],
                                           actor_id=uuid4()):
                pytest.fail("未授權身分進入據點")
    with psycopg.connect(**admin) as conn:
        conn.execute("UPDATE store_membership SET revoked_at=clock_timestamp() WHERE tenant_id=%s",
                     (seed.ids(seed.DEFAULT, "south")["store"],))
    assert "PermissionError" in launch(env, 1)
    with psycopg.connect(**admin) as conn:
        assert conn.execute("SELECT count(*) FROM store_membership WHERE revoked_at IS NOT NULL").fetchone() == (1,)


def test_existing_data_untouched(sandbox):
    env, admin, _ = sandbox
    with psycopg.connect(**admin) as conn:
        mark(conn, admin["dbname"])
        conn.execute("CREATE TABLE sentinel AS SELECT 42 AS value")
    assert "遷移不符" in launch(env, 1)
    with psycopg.connect(**admin) as conn:
        assert conn.execute("SELECT value,to_regclass('tenant') FROM sentinel").fetchall() == [(42, None)]
