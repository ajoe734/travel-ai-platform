"""FV1-RECOVERY-DEV-8：正式通知派送逾時後，以 app_role 唯讀查核來源。"""
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from connectors.idempotency import request_hash
from db import migrate
from db.repository import db, execution_repository as tasks, full_v1, ops_repository as ops
from scripts.full_v1_recovery import SOURCE_MARKER, _check_empty_and_marker
from services.delivery.orders import CONTRACT
from services.delivery.receipt_replay import NOTIFICATION_OPERATION
from services.delivery.service import receive
from tests.db.full_v1_recovery.test_delivery_service_restore import _connect_store, _seed_formal_unknown
from tests.db.full_v1_recovery.test_restore_rehearsal import mark_recovery_pair, recovery_sandbox


@pytest.fixture(scope="session", autouse=True)
def _migrated_schema():
    """只遷移隔離來源庫，維護庫不動。"""


@pytest.fixture
def formal(recovery_sandbox):
    _, cfg, maintenance = recovery_sandbox
    mark_recovery_pair(maintenance, cfg)
    source = cfg["source_admin"]
    with psycopg.connect(**source, autocommit=True) as admin:
        _check_empty_and_marker(admin, source["dbname"], SOURCE_MARKER, "來源未標記", "來源非空")
        migrate.upgrade(admin, migrate.discover_migrations(), None)
    seed = _seed_formal_unknown(source, cfg["source_app"])
    scope = dict(tenant_id=seed["tenant"], source_kind="notification",
                 source_account=seed["source"]["connector_account_id"], environment="MOCK")
    with _connect_store(make_conninfo(**cfg["source_app"]), seed["actor"]) as conn:
        yield conn, seed, scope, source
    assert seed["delivery"].send.call_count == 1


def test_unknown_then_accepted_then_delivered(formal):
    conn, seed, scope, _ = formal
    tenant = seed["tenant"]
    receipt = dict(tenant_id=tenant, work_id=seed["work"], notification_id=seed["notification"],
                   attempt_id=seed["attempt_id"], source=seed["source"])
    conn.read_only = True
    with db.tenant_transaction(conn, tenant):
        assert not conn.execute("SELECT 1 FROM completion_evidence WHERE tenant_id=%s AND task_id=%s",
                                (tenant, seed["task_id"])).fetchall()
        task = tasks.get_execution_task(conn, tenant_id=tenant, task_id=seed["task_id"])
        assert not ops.affected_operations(conn, tenant_id=tenant, environment="MOCK",
                                           source_account=scope["source_account"])
        row, = ops.affected_operations(conn, **scope)
        assert row == dict(work_id=seed["work"], task_id=seed["task_id"], operation=NOTIFICATION_OPERATION,
                           business_key=seed["sent_business_key"], task_status="UNKNOWN", source_status="UNKNOWN",
                           last_outcome="UNKNOWN", deadline=task["deadline"], next_run_at=task["next_run_at"])
        assert ops.affected_operations(conn, operation=NOTIFICATION_OPERATION, **scope) == [row]
        for mismatch in (dict(operation="booking.create"), dict(environment="SANDBOX"),
                         dict(source_account=str(uuid4())), dict(tenant_id=seed["south_tenant_id"])):
            assert not ops.affected_operations(conn, **(scope | mismatch))
        for unsupported in (dict(source_revision="1"), dict(channel="recovery-channel")):
            with pytest.raises(ValueError):
                ops.affected_operations(conn, **scope, **unsupported)

    conn.read_only = False
    for kind in ("ACCEPTED", "DELIVERED"):
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=seed["actor"]):
            assert receive(conn, **receipt, source_event_id=kind, kind=kind)["status"] == kind
        conn.read_only = True
        with db.tenant_transaction(conn, tenant):
            rows = ops.affected_operations(conn, **scope)
            if kind == "ACCEPTED":
                pending, = rows
                assert (pending["task_status"], pending["source_status"], pending["last_outcome"]) == (
                    "WAITING", "ACCEPTED", "PENDING")
            else:
                assert rows == []
        conn.read_only = False
