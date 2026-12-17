"""正式 0014、組織擴充及 app_role，僅登入身分與商家資料為合成。"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from db.repository import full_v1, insight_repository as assets
from db.seeds import full_v1 as seed
from services.organization.context import StoreSession, change_member
from services.organization.effective_scope import ResourceKind
from services.authorization.errors import AuthorizationError


@pytest.fixture(scope="module", autouse=True)
def install(admin_database_url):
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute((Path(__file__).resolve().parents[3] / "services/organization/install.sql").read_text())


@pytest.fixture
def stores(conn, admin_database_url):
    org, actor = uuid4(), uuid4()
    with conn.transaction():
        login = conn.execute("SELECT session_user").fetchone()[0]
    with psycopg.connect(admin_database_url) as admin:
        seed.baseline(admin, org)
        seed.enroll(admin, org, actor, login)
        admin.execute("UPDATE store_membership SET store_role='MANAGER' WHERE actor_id=%s", (actor,))
    manager = StoreSession(conn, organization_id=org, actor_id=actor)
    a, b = (seed.ids(org, label) for label in ("north", "south"))
    for x in (a, b):
        with manager.command(manager.switch(x["store"])) as ctx:
            seed.itinerary(ctx.conn, x)
    return manager, a, b, login


def test_switch_revoke_takeover(stores, conn):
    manager, a, b, login = stores
    operator = StoreSession(conn, organization_id=manager.org, actor_id=uuid4())
    north = manager.switch(a["store"])
    with manager.command(north) as ctx:
        change_member(ctx, operator.actor, login=login, role="OPERATOR")
        full_v1.take_over(conn, tenant_id=ctx.tenant, case_id=a["case"], work_id=a["work"],
                          owner=dict(actor_kind="EMPLOYEE", actor_id=operator.actor))
        old = ctx.bind(ResourceKind.TOOL_ACCOUNT, a["account"])
        assert ctx.resolve(ResourceKind.TOOL_ACCOUNT, old) == a["account"]
        assert ctx.bind(ResourceKind.NOTIFICATION, a["notification"])
    for location in (b, a):
        with manager.command(manager.switch(location["store"])) as ctx:
            with pytest.raises(AuthorizationError):
                ctx.resolve(ResourceKind.TOOL_ACCOUNT, old)
            with pytest.raises(PermissionError):
                ctx.bind(ResourceKind.QUERY, (a if location is b else b)["case"])
    assert operator.overview([a["store"], b["store"]]) == {a["store"]: 1}
    selected = operator.switch(a["store"])
    with operator.command(selected) as ctx:
        with pytest.raises(PermissionError):
            change_member(ctx, manager.actor)
    with manager.command(manager.switch(a["store"])) as ctx:
        assert change_member(ctx, operator.actor) == [a["work"]]
        assert str(conn.execute("""SELECT actor_id FROM ownership WHERE work_id=%s
                                ORDER BY owner_revision DESC LIMIT 1""", (a["work"],)).fetchone()[0]) == manager.actor
    with pytest.raises(PermissionError), operator.command(selected):
        pytest.fail()
    with manager.command(manager.switch(a["store"])) as ctx:
        change_member(ctx, operator.actor, login=login, role="VIEWER")
    with pytest.raises(PermissionError), operator.command(selected):
        pytest.fail()
    with operator.command(operator.switch(a["store"])) as ctx:
        assert ctx.bind(ResourceKind.QUERY, a["case"])
        with pytest.raises(PermissionError):
            ctx.bind(ResourceKind.TOOL_ACCOUNT, a["account"])
