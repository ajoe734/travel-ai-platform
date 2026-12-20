"""正式 Aftercare 逾時後備份，還原後只核對原收款方。"""
import json
from functools import partial
from uuid import UUID

import psycopg
from psycopg.conninfo import make_conninfo

from db import migrate
from db.repository import db, ops_repository as ops
from scripts.full_v1_recovery import REHEARSAL_ACTOR, SOURCE_MARKER, _check_empty_and_marker
from services.aftercare.service import Aftercare
from tests.db import conftest as fixtures
from tests.db.full_v1_execution._helpers import setup_store
from tests.db.full_v1_aftercare import test_application as app
from tests.db.full_v1_recovery.test_publication_worker_restore import _restore, _migrated_schema
from tests.db.full_v1_recovery.test_restore_rehearsal import mark_recovery_pair, recovery_sandbox


def test_refund_lookup_after_restore(recovery_sandbox, capsys):
    _, cfg, maintenance = recovery_sandbox
    mark_recovery_pair(maintenance, cfg)
    admin = cfg["source_admin"]
    with psycopg.connect(**admin, autocommit=True) as conn:
        _check_empty_and_marker(conn, admin["dbname"], SOURCE_MARKER, "來源未標記", "來源非空")
        migrate.upgrade(conn, migrate.discover_migrations(), None)
    store = setup_store(make_conninfo(**admin), make_conninfo(**cfg["source_app"]),
                        actor_id=UUID(REHEARSAL_ACTOR))
    tenant = store["tenant_id"]
    with db.connect(make_conninfo(**cfg["source_app"])) as conn:
        setup = app.setup.__wrapped__(
            conn, tenant, partial(fixtures._make_case, conn), partial(fixtures._make_work, conn),
            lambda t, c, amount: fixtures._make_payment_chain(conn, t, c, captured_amount=amount))
        source, service, args, _ = setup
        request = app.approve(conn, tenant, setup)
        source.replies = ["TIMEOUT", "SUCCEEDED"]
        result = service.execute(conn, **request)
        assert result["state"] == "UNKNOWN"
        action = result["id"]
        key = source.calls[0][1]
        assert app.balance(conn, tenant, args) == (60, 0)
    timings = _restore(cfg)
    with db.connect(make_conninfo(**cfg["target_app"])) as conn:
        source.conn = conn
        worker = Aftercare(source, source)
        scope = dict(tenant_id=tenant, source_account=source.connector, environment="MOCK", source_kind="refund")
        with db.tenant_transaction(conn, tenant):
            row, = ops.affected_operations(conn, **scope)
            assert (row["task_id"], row["source_status"], row["business_key"]) == (action, "UNKNOWN", key)
            assert not ops.affected_operations(conn, **dict(scope, source_account=app.uid()))
            item, = ops.recovery_backlog(conn, tenant_id=tenant)
            assert item["refund"] == "UNKNOWN" and item["next_run_at"]
        for _ in range(2):
            assert worker.reconcile(conn, tenant_id=tenant, action=action)["state"] == "SUCCEEDED"
        assert source.calls == [("submit", key), ("lookup", key)]
        assert app.balance(conn, tenant, args) == (0, 60)
        with db.tenant_transaction(conn, tenant):
            assert not ops.affected_operations(conn, **scope)
            item, = ops.recovery_backlog(conn, tenant_id=tenant)
            assert (item["task_id"], item["refund"], item["notification"]) == (action, "SUCCEEDED", "PENDING")
            assert "original" not in str(item)
    with capsys.disabled():
        print(json.dumps({"aftercare_ms": timings, "calls": [method for method, _ in source.calls]}), flush=True)
