"""獨立空白 PostgreSQL 16 回歸：驗證瀏覽器測試主機首筆建店前的組織擴充與鎖順序。"""
from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import inspect
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
import pytest

from db.seeds import full_v1 as seed
from tests.db import conftest as database
from tests.db.full_v1_execution import _helpers
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1_browser import api_server

REPO_ROOT = Path(__file__).resolve().parents[3]
API_SERVER_PATH = REPO_ROOT / "tests/full_v1_browser/api_server.py"
PLAYWRIGHT_CONFIG_PATH = REPO_ROOT / "tests/full_v1_browser/playwright.config.mjs"
PLAYWRIGHT_API_CONFIG_PATH = REPO_ROOT / "tests/full_v1_browser/playwright.api.config.mjs"
MIGRATION_LOCK_ID = 61


def _database_url_for(admin_database_url: str, dbname: str) -> str:
    parts = urlsplit(admin_database_url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{dbname}", parts.query, parts.fragment))


@contextmanager
def _make_empty_db(admin_database_url: str):
    name = "browser_schema_" + uuid4().hex
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name)))
    try:
        yield _database_url_for(admin_database_url, name)
    finally:
        with psycopg.connect(admin_database_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def empty_database(admin_database_url: str):
    with _make_empty_db(admin_database_url) as url:
        yield url


def _schema_state(admin_url: str) -> dict[str, object]:
    with psycopg.connect(admin_url, autocommit=True) as admin:
        scope_event = admin.execute("SELECT to_regclass('public.scope_event')").fetchone()[0]
        has_store_role = admin.execute(
            """
            SELECT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'store_membership'
                  AND column_name = 'store_role'
            )
            """
        ).fetchone()[0]
        tenants = admin.execute("SELECT count(*) FROM tenant").fetchone()[0]
        memberships = admin.execute("SELECT count(*) FROM store_membership").fetchone()[0]
    return {
        "scope_event": scope_event,
        "has_store_role": bool(has_store_role),
        "tenants": tenants,
        "memberships": memberships,
    }


def _lock_61_is_free(admin_url: str) -> bool:
    with psycopg.connect(admin_url, autocommit=True) as probe:
        acquired = bool(probe.execute("SELECT pg_try_advisory_lock(%s)", (MIGRATION_LOCK_ID,)).fetchone()[0])
        if acquired:
            probe.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_ID,))
        return acquired


def _wait_for_lock_61_free(admin_url: str, *, timeout: float = 5.0) -> bool:
    """有期限等待鎖 61 釋放（供交易中止後由 PG 後端關閉連線才釋放鎖的情境使用）。"""
    deadline = time.monotonic() + timeout
    while True:
        if _lock_61_is_free(admin_url):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)


def _bind_empty_database(monkeypatch, empty_database: str) -> None:
    monkeypatch.setattr(database, "ADMIN_DATABASE_URL", empty_database)
    monkeypatch.delenv("ENG02_APP_DATABASE_URL", raising=False)


def _is_deadlock(exc: BaseException) -> bool:
    # organization_admin() 的 finally 在 install.sql 交易中止後解鎖，會把 DeadlockDetected 包在 __context__。
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, psycopg.errors.DeadlockDetected):
            return True
        current = current.__cause__ or current.__context__
    return False


def _store_roles(admin_url: str) -> dict[tuple[str, str], str]:
    with psycopg.connect(admin_url, autocommit=True) as admin:
        rows = admin.execute(
            "SELECT tenant_id::text, actor_id::text, store_role FROM store_membership"
        ).fetchall()
    return {(tenant_id, actor_id): role for tenant_id, actor_id, role in rows}


def _assert_app_role_posture(info: dict[str, object]) -> None:
    assert info["login"] == "eng02_test_app_user"
    assert info["role"] == "app_role"
    assert info["member"] is True
    assert info["privileged"] is False
    assert info["version"] >= 16


def test_prefix_window_reproduces_journey_undefined_column(empty_database: str):
    """修前僅執行基礎遷移未安裝組織擴充，JourneyScenario 首筆建店必因缺 store_role 失敗。"""
    next(inspect.unwrap(database._migrated_schema)(empty_database))
    state = _schema_state(empty_database)
    assert state["scope_event"] is None
    assert state["has_store_role"] is False

    app_url = inspect.unwrap(database.app_database_url)(empty_database)
    with psycopg.connect(app_url) as app_conn:
        with psycopg.connect(empty_database, autocommit=True) as gate:
            gate.execute("SELECT pg_advisory_lock(%s)", (MIGRATION_LOCK_ID,))
            try:
                with pytest.raises(psycopg.errors.UndefinedColumn, match="store_role"):
                    inspect.unwrap(api_server.organization_stores)(app_conn, empty_database)
            finally:
                gate.execute("SELECT pg_advisory_unlock(%s)", (MIGRATION_LOCK_ID,))
    assert _lock_61_is_free(empty_database) is True


def test_prefix_window_reproduces_seed_and_install_deadlock(empty_database: str):
    """修前基礎遷移後釋放鎖 61，重現建店 seed 與 install.sql 的反向鎖定死鎖。"""
    next(inspect.unwrap(database._migrated_schema)(empty_database))
    app_url = inspect.unwrap(database.app_database_url)(empty_database)
    with psycopg.connect(app_url) as app_conn:
        login = app_conn.execute("SELECT session_user").fetchone()[0]

    baseline_done = threading.Event()
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def record_error(exc: BaseException) -> None:
        with errors_lock:
            errors.append(exc)

    def seed_worker() -> None:
        try:
            with psycopg.connect(empty_database) as conn_a:
                try:
                    namespace = uuid4()
                    seed.baseline(conn_a, namespace)
                    baseline_done.set()

                    deadline = time.monotonic() + 10.0
                    blocked = False
                    with psycopg.connect(empty_database, autocommit=True) as probe:
                        while time.monotonic() < deadline:
                            blocked = bool(
                                probe.execute(
                                    """
                                    SELECT EXISTS (
                                        SELECT 1 FROM pg_locks
                                        WHERE database = (
                                            SELECT oid FROM pg_database WHERE datname = current_database()
                                        )
                                          AND relation = 'public.tenant'::regclass
                                          AND mode = 'ShareRowExclusiveLock'
                                          AND NOT granted
                                    )
                                    """
                                ).fetchone()[0]
                            )
                            if blocked:
                                break
                            time.sleep(0.02)
                    assert blocked, "未觀察到 install.sql 等待 tenant 的 ShareRowExclusiveLock"
                    seed.enroll(conn_a, namespace, str(uuid4()), login)
                    conn_a.commit()
                except psycopg.Error as exc:
                    record_error(exc)
                    conn_a.rollback()
        finally:
            baseline_done.set()

    def install_worker() -> None:
        assert baseline_done.wait(timeout=10.0)
        try:
            with _helpers.organization_admin(empty_database):
                pass
        except psycopg.Error as exc:
            record_error(exc)

    thread_a = threading.Thread(target=seed_worker)
    thread_b = threading.Thread(target=install_worker)
    thread_a.start()
    thread_b.start()
    thread_a.join(timeout=15.0)
    thread_b.join(timeout=15.0)
    assert not thread_a.is_alive() and not thread_b.is_alive()
    assert any(_is_deadlock(err) for err in errors), f"未重現 DeadlockDetected：{errors!r}"
    # 若死鎖犧牲者為 install 端，organization_admin 的 finally 解鎖會因交易中止失敗，
    # 鎖 61 須等該連線的 PG 後端結束才釋放，故以有期限等待確認最終釋放。
    assert _wait_for_lock_61_free(empty_database) is True


def test_scenario_cold_start_installs_org_schema_before_first_seed(empty_database: str, monkeypatch):
    _bind_empty_database(monkeypatch, empty_database)
    orig_stores = inspect.unwrap(api_server.stores)
    pre_seed: list[tuple[dict[str, object], bool]] = []

    def recording_stores(conn, admin_url):
        pre_seed.append((_schema_state(empty_database), _lock_61_is_free(empty_database)))
        return orig_stores(conn, admin_url)

    monkeypatch.setattr(api_server, "stores", recording_stores)
    scenario = api_server.Scenario()

    assert len(pre_seed) == 1
    state, lock_free = pre_seed[0]
    assert state["scope_event"] is not None
    assert state["has_store_role"] is True
    assert state["tenants"] == 0
    assert state["memberships"] == 0
    assert lock_free is True
    assert _lock_61_is_free(empty_database) is True
    _assert_app_role_posture(scenario.database())

    roles = _store_roles(empty_database)
    assert roles[(scenario.ids["tenant"], scenario.ids["staff"])] == "OPERATOR"
    assert roles[(scenario.ids["tenant"], scenario.ids["colleague"])] == "VIEWER"
    assert roles[(scenario.ids["south"], scenario.ids["staff"])] == "VIEWER"

    staff_status, _, _ = call(
        scenario.apps[scenario.staff], "GET", f"/v1/threads/{scenario.ids['thread']}/timeline", token="staff"
    )
    south_status, south_body, _ = call(
        scenario.apps[scenario.staff], "GET", f"/v1/threads/{scenario.ids['thread']}/timeline", token="south"
    )
    assert staff_status == 200
    assert south_status == 403
    assert south_body["code"] == "SCOPE_DENIED"


def test_journey_scenario_cold_start_installs_org_schema_before_first_seed(empty_database: str, monkeypatch):
    _bind_empty_database(monkeypatch, empty_database)
    orig_org_stores = inspect.unwrap(api_server.organization_stores)
    pre_seed: list[tuple[dict[str, object], bool]] = []

    def recording_org_stores(conn, admin_url):
        pre_seed.append((_schema_state(empty_database), _lock_61_is_free(empty_database)))
        return orig_org_stores(conn, admin_url)

    monkeypatch.setattr(api_server, "organization_stores", recording_org_stores)
    journey = api_server.JourneyScenario()

    assert len(pre_seed) == 1
    state, lock_free = pre_seed[0]
    assert state["scope_event"] is not None
    assert state["has_store_role"] is True
    assert state["tenants"] == 0
    assert state["memberships"] == 0
    assert lock_free is True
    assert _lock_61_is_free(empty_database) is True
    _assert_app_role_posture(journey.database())

    roles = _store_roles(empty_database)
    assert roles[(journey.ids["tenant"], journey.ids["staff"])] == "MANAGER"

    merchant_status, _, _ = call(journey.apps[journey.staff], "GET", "/v1/decisions", token="merchant")
    foreign_status, _, _ = call(
        journey.apps[journey.staff],
        "POST",
        f"/v1/journeys/{journey.ids['intake']}/book",
        token="foreign",
        body=journey.journey.request,
        headers={"HTTP_IDEMPOTENCY_KEY": str(uuid4())},
    )
    assert merchant_status == 200
    assert foreign_status == 403


@pytest.mark.parametrize("pair", [("scenario", "scenario"), ("scenario", "journey"), ("journey", "journey")])
def test_concurrent_cold_start_two_connections_no_deadlock(empty_database: str, monkeypatch, pair):
    _bind_empty_database(monkeypatch, empty_database)
    orig_stores = inspect.unwrap(api_server.stores)
    orig_org_stores = inspect.unwrap(api_server.organization_stores)
    records_lock = threading.Lock()
    pre_seed: list[dict[str, object]] = []

    def recording_stores(conn, admin_url):
        snapshot = _schema_state(empty_database)
        with records_lock:
            pre_seed.append(snapshot)
        return orig_stores(conn, admin_url)

    def recording_org_stores(conn, admin_url):
        snapshot = _schema_state(empty_database)
        with records_lock:
            pre_seed.append(snapshot)
        return orig_org_stores(conn, admin_url)

    monkeypatch.setattr(api_server, "stores", recording_stores)
    monkeypatch.setattr(api_server, "organization_stores", recording_org_stores)

    constructors = {"scenario": api_server.Scenario, "journey": api_server.JourneyScenario}
    barrier = threading.Barrier(2)

    def start(kind: str):
        barrier.wait(timeout=10.0)
        return constructors[kind]()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(start, kind) for kind in pair]
        first, second = [future.result(timeout=60.0) for future in futures]

    assert len(pre_seed) == 2
    for state in pre_seed:
        assert state["scope_event"] is not None
        assert state["has_store_role"] is True
    assert first.ids["tenant"] != second.ids["tenant"]
    assert _lock_61_is_free(empty_database) is True


def test_reentrant_initialization_and_consecutive_cold_starts(admin_database_url: str, monkeypatch):
    # 重入：同一測試庫依序啟動 Scenario -> JourneyScenario -> Scenario。
    with _make_empty_db(admin_database_url) as db_url:
        _bind_empty_database(monkeypatch, db_url)
        s1 = api_server.Scenario()
        assert _lock_61_is_free(db_url) is True
        j1 = api_server.JourneyScenario()
        assert _lock_61_is_free(db_url) is True
        s2 = api_server.Scenario()
        assert _lock_61_is_free(db_url) is True

        assert len({s1.ids["tenant"], j1.ids["tenant"], s2.ids["tenant"]}) == 3
        roles = _store_roles(db_url)
        assert roles[(s1.ids["tenant"], s1.ids["staff"])] == "OPERATOR"
        assert roles[(j1.ids["tenant"], j1.ids["staff"])] == "MANAGER"
        assert roles[(s2.ids["tenant"], s2.ids["staff"])] == "OPERATOR"

    # 連續三次全新冷啟動：Scenario、JourneyScenario、雙連線並行。
    for mode in ("scenario", "journey", "concurrent"):
        with _make_empty_db(admin_database_url) as db_url:
            _bind_empty_database(monkeypatch, db_url)
            if mode == "scenario":
                api_server.Scenario()
            elif mode == "journey":
                api_server.JourneyScenario()
            else:
                barrier = threading.Barrier(2)

                def run(cls):
                    barrier.wait(timeout=10.0)
                    return cls()

                with ThreadPoolExecutor(max_workers=2) as pool:
                    futures = [pool.submit(run, api_server.Scenario), pool.submit(run, api_server.JourneyScenario)]
                    for future in futures:
                        future.result(timeout=60.0)
            state = _schema_state(db_url)
            assert state["scope_event"] is not None
            assert state["has_store_role"] is True
            assert _lock_61_is_free(db_url) is True


def test_lock_released_after_failure_and_no_nested_lock(empty_database: str, monkeypatch):
    _bind_empty_database(monkeypatch, empty_database)

    # 1. 基礎遷移失敗後須釋放鎖 61。
    with monkeypatch.context() as patch:
        def failing_migration(_admin_url):
            raise RuntimeError("boom-migrate")
            yield  # pragma: no cover

        patch.setattr(database, "_migrated_schema", failing_migration)
        with pytest.raises(RuntimeError, match="boom-migrate"):
            api_server.Scenario()
    assert _lock_61_is_free(empty_database) is True

    # 2. 進入 organization_admin 前鎖 61 必須已釋放（無跨連線巢狀鎖），且失敗後鎖仍釋放。
    with monkeypatch.context() as patch:
        @contextmanager
        def checking_org_admin(admin_url):
            assert _lock_61_is_free(admin_url) is True, "Scenario.__init__ 未在進入 organization_admin 前釋放鎖 61"
            raise RuntimeError("boom-org")
            yield  # pragma: no cover

        patch.setattr(api_server, "organization_admin", checking_org_admin)
        with pytest.raises(RuntimeError, match="boom-org"):
            api_server.Scenario()
    assert _lock_61_is_free(empty_database) is True

    # 3. 兩種情境的 build 失敗後，組織擴充已就位且鎖 61 保持釋放。
    with monkeypatch.context() as patch:
        def failing_build(self, *args, **kwargs):
            raise RuntimeError("boom-build")

        patch.setattr(api_server.Scenario, "build", failing_build)
        patch.setattr(api_server.JourneyScenario, "build", failing_build)
        with pytest.raises(RuntimeError, match="boom-build"):
            api_server.Scenario()
        state = _schema_state(empty_database)
        assert state["scope_event"] is not None
        assert state["has_store_role"] is True
        assert _lock_61_is_free(empty_database) is True

        with pytest.raises(RuntimeError, match="boom-build"):
            api_server.JourneyScenario()
        assert _lock_61_is_free(empty_database) is True

    # 4. 異常復原後同庫仍可正常建立兩種情境。
    s = api_server.Scenario()
    j = api_server.JourneyScenario()
    assert s.ids["tenant"] != j.ids["tenant"]
    assert _lock_61_is_free(empty_database) is True


def test_decision_scenario_keeps_isolated_db_and_role(admin_database_url: str, monkeypatch):
    if conninfo_to_dict(admin_database_url).get("dbname") != "postgres":
        pytest.skip("DecisionScenario 依 sandbox() 契約需要 dbname=postgres 的本機管理連線")
    monkeypatch.setattr(database, "ADMIN_DATABASE_URL", admin_database_url)
    monkeypatch.setenv("FV1_DEV_REFUND_LIMIT", str(api_server.LIMIT))
    ds = None
    try:
        ds = api_server.DecisionScenario()
        dbname = ds.shop.admin["dbname"]
        assert dbname.startswith("fv1_dev_") and dbname != "postgres"
        info = ds.database()
        assert info["login"] == f"{dbname}_app"
        assert info["role"] == "app_role"
        assert info["member"] is True
        assert info["privileged"] is False
        assert info["version"] >= 16
        assert _lock_61_is_free(admin_database_url) is True
    finally:
        if ds is not None:
            dbname = ds.shop.admin["dbname"]
            app_role = conninfo_to_dict(ds.app_url).get("user") or f"{dbname}_app"
            with psycopg.connect(admin_database_url, autocommit=True) as admin:
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(dbname)))
                admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(app_role)))


def test_api_server_removes_redundant_wrapper_and_preserves_playwright_parallelism():
    assert not hasattr(api_server, "_organization_admin")
    assert api_server.organization_admin is _helpers.organization_admin

    tree = ast.parse(API_SERVER_PATH.read_text(encoding="utf-8"), filename=str(API_SERVER_PATH))
    forbidden_nodes = [
        node
        for node in ast.walk(tree)
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_organization_admin")
        or (isinstance(node, ast.Name) and node.id == "_organization_admin")
    ]
    assert forbidden_nodes == []

    pw_config = PLAYWRIGHT_CONFIG_PATH.read_text(encoding="utf-8")
    pw_api_config = PLAYWRIGHT_API_CONFIG_PATH.read_text(encoding="utf-8")
    assert "workers: 2" in pw_config
    assert "retries: 0" in pw_config
    assert "workers:" not in pw_api_config
    assert "retries:" not in pw_api_config
