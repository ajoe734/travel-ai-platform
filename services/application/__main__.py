"""開發入口：``python -m services.application --port 8080``。"""
from __future__ import annotations

import argparse
import os
from wsgiref.simple_server import make_server

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import db
from services.delivery.service import notification_center
from services.onboarding.service import Onboarding
from services.organization.context import StoreSession
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService

from .http import Application, AuthenticatedContext, StaticSessionResolver


def create_dev_application(database_url: str | None = None) -> Application:
    """組裝合成登入與正式 PostgreSQL repository，絕不載入 tests 替身。"""
    database_url = database_url or os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required; dev application uses PostgresWorkbenchRepository")
    tenant = "00000000-0000-4000-8000-000000000001"
    organization = "00000000-0000-4000-8000-000000000000"
    merchant = AuthenticatedContext(tenant, {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-000000000002"},
                                    "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    partner = AuthenticatedContext(tenant, {"actor_kind": "PARTNER", "actor_id": "00000000-0000-4000-8000-000000000003"},
                                   "PARTNER", frozenset({"workbench:read", "partner:workbench:read"}))
    traveler = AuthenticatedContext(tenant, {"actor_kind": "CUSTOMER", "actor_id": "00000000-0000-4000-8000-000000000004"},
                                    "TRAVELER", frozenset({"traveler:work:read"}))
    no_scope = AuthenticatedContext(None, merchant.actor, "MERCHANT_USER", frozenset({"workbench:read"}))
    repository = PostgresWorkbenchRepository(lambda: db.connect(database_url), actor_id=merchant.actor["actor_id"])
    workbench = WorkbenchService(repository=repository, connector=OtaDelayedPublicationMock())

    def onboarding_command(context: AuthenticatedContext, payload: dict) -> dict:
        # StoreSession rechecks membership and establishes RLS from the verified actor.
        with db.connect(database_url) as conn:
            session = StoreSession(conn, organization_id=organization, actor_id=context.actor["actor_id"])
            scope = session.switch(context.tenant_id)
            with session.command(scope) as command:
                action, channel, revision = payload.get("action"), payload.get("channel"), payload.get("expected_revision")
                if not isinstance(action, str) or not isinstance(channel, str) or type(revision) is not int:
                    raise ValueError("action、channel 與 expected_revision 為必要欄位")
                return Onboarding({}).change(command, channel, revision, action, **dict(payload.get("args", {})))

    def inbound_event(tenant_id: str, payload: dict) -> dict:
        # The HTTP layer supplies tenant_id; payload cannot substitute it.
        return workbench.process_inbound_event(tenant_id=tenant_id, **payload)

    def notifications(tenant_id: str, work_id: str) -> list[dict]:
        with repository.short_tx(tenant_id) as conn:
            return notification_center(conn, tenant_id=tenant_id, work_id=work_id)

    def traveler_work(context: AuthenticatedContext, work_id: str) -> dict:
        # This dev projection intentionally derives only non-internal state from the same RLS work read.
        work = workbench.get_work_status(context.tenant_id, work_id)
        return {"status": work["status"], "order_ref": work_id, "next_step": "請依通知接續"}

    def source_reader(context: AuthenticatedContext, work_id: str) -> dict:
        return {"work": workbench.get_work_status(context.tenant_id, work_id)}

    return Application(sessions=StaticSessionResolver({"dev-merchant": merchant, "dev-partner": partner,
                                                        "dev-traveler": traveler, "dev-no-scope": no_scope}),
                       workbench=workbench, traveler_work=traveler_work, source_reader=source_reader,
                       ai_owner={"actor_kind": "AI_AGENT", "actor_id": "00000000-0000-4000-8000-000000000005"},
                       onboarding_command=onboarding_command, inbound_event=inbound_event,
                       notification_center=notifications)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    with make_server("127.0.0.1", args.port, create_dev_application()) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
