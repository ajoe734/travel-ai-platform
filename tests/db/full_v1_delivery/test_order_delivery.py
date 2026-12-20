"""以正式據點、履約、通知條件與 RLS 驗證，只替換外部連接。"""
from uuid import uuid4

import pytest

from db.repository import db, full_v1
from tests.db.full_v1_execution._helpers import setup_store, create_store_case
from tests.db.test_fulfillment_workflow import _accept_and_approve, fulfillment, connector


@pytest.fixture
def store(admin_database_url, app_database_url):
    return setup_store(admin_database_url, app_database_url)


@pytest.fixture
def tenant_a(store):
    return store["tenant_id"]


@pytest.fixture
def booking(store, conn, app_database_url, fulfillment, tenant_a):
    def connect_store(connection):
        with connection.transaction():
            connection.execute("SELECT set_config('app.actor_id', %s, false)", (store["actor"],))
        return connection

    connect_store(conn)
    fulfillment._worker_connection_factory = lambda: connect_store(db.connect(app_database_url))
    case = create_store_case(app_database_url, tenant_id=tenant_a, actor_id=store["actor"])
    accepted, approved = _accept_and_approve(fulfillment, conn, tenant_a, case)
    return accepted, approved["task"]["id"]


def confirm(fulfillment, conn, tenant, task):
    return fulfillment.dispatch_booking(conn, tenant_id=tenant, task_id=task, holder="worker",
                                        now="2026-12-01T00:10:00+00:00")


def test_existing_required_condition_keeps_booking_verified(booking, fulfillment, conn, tenant_a):
    accepted, task = booking
    work = accepted["work"]
    with db.tenant_transaction(conn, tenant_a):
        full_v1.queue_notification(conn, tenant_id=tenant_a, notification_id=str(uuid4()),
            work_id=work["id"], contract_version=work["completion_contract_version"],
            condition_id="required", required=True, business_key="required", channel="email",
            external_ref="original")
    result = confirm(fulfillment, conn, tenant_a, task)
    assert result["work"]["status"] == "VERIFYING"
    assert result["task"]["status"] == "DONE"
