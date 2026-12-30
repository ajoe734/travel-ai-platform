"""瀏覽器共用測試庫的冷啟動。直接建立原生情境，不啟動 HTTP 主機。"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest

from db.repository import full_v1
from db.seeds import full_v1 as seed
from tests.db.full_v1_acceptance.test_travel_voice_candidate_regressions import empty_database  # noqa: F401
from tests.full_v1_browser.api_server import JourneyScenario, Scenario, database


@pytest.fixture
def browser_db(empty_database, monkeypatch):
    # session fixture 已遷移另一個庫。讓瀏覽器自己遷移 template0 空庫，應用連線也不得沿用外層庫。
    monkeypatch.setattr(database, "ADMIN_DATABASE_URL", empty_database)
    monkeypatch.delenv("ENG02_APP_DATABASE_URL", raising=False)
    monkeypatch.setenv("PGOPTIONS", "-c lock_timeout=15000")
    with psycopg.connect(empty_database, autocommit=True) as probe:
        assert probe.execute(
            "SELECT to_regclass('public.store_membership'), to_regclass('public.scope_event')"
        ).fetchone() == (None, None)
        yield probe


def observe_seeds(monkeypatch, probe, barrier=None):
    """兩個 stores 都從 baseline 寫入第一筆 tenant，在同一條寫入連線上先查目錄。"""
    baseline = seed.baseline
    seen = {}

    def checked(conn, namespace):
        assert conn.info.dbname == probe.info.dbname
        event, role = conn.execute("""
            SELECT to_regclass('public.scope_event')::oid, EXISTS (
                SELECT FROM pg_attribute WHERE attrelid='public.store_membership'::regclass
                AND attname='store_role' AND NOT attisdropped AND attnotnull AND atttypid='text'::regtype
            )""").fetchone()
        assert event is not None and role, f"首筆 seed 前 scope_event={event}, store_role={role}"
        if barrier:
            barrier.wait()
        seen[seed.ids(namespace, "north")["store"]] = (conn.info.backend_pid, event)
        baseline(conn, namespace)

    monkeypatch.setattr(seed, "baseline", checked)
    return seen


def assert_unlocked(probe):
    assert probe.execute("SELECT pg_try_advisory_lock(61)").fetchone() == (True,)
    assert probe.execute("SELECT pg_advisory_unlock(61)").fetchone() == (True,)


@pytest.mark.parametrize("kind", [Scenario, JourneyScenario])
def test_first_seed_and_reentry(kind, browser_db, monkeypatch):
    seen = observe_seeds(monkeypatch, browser_db)
    first = kind()
    assert_unlocked(browser_db)
    second = kind()
    assert_unlocked(browser_db)
    assert len(seen) == 2
    assert seen[first.ids["tenant"]][1] == seen[second.ids["tenant"]][1]
