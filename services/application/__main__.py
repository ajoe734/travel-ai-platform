"""開發入口：``python -m services.application --port 8080``。"""
from __future__ import annotations

import argparse
import os
from wsgiref.simple_server import make_server

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import db
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService

from .http import Application, AuthenticatedContext, StaticSessionResolver


def create_dev_application(database_url: str | None = None) -> Application:
    """組裝合成登入與正式 PostgreSQL repository，絕不載入 tests 替身。"""
    database_url = database_url or os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required; dev application uses PostgresWorkbenchRepository")
    tenant = "00000000-0000-4000-8000-000000000001"
    merchant = AuthenticatedContext(tenant, {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-000000000002"},
                                    "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    partner = AuthenticatedContext(tenant, {"actor_kind": "PARTNER", "actor_id": "00000000-0000-4000-8000-000000000003"},
                                   "PARTNER", frozenset({"workbench:read", "partner:workbench:read"}))
    repository = PostgresWorkbenchRepository(lambda: db.connect(database_url), actor_id=merchant.actor["actor_id"])
    return Application(sessions=StaticSessionResolver({"dev-merchant": merchant, "dev-partner": partner}),
                       workbench=WorkbenchService(repository=repository, connector=OtaDelayedPublicationMock()))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    with make_server("127.0.0.1", args.port, create_dev_application()) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
