"""開發入口：``python -m services.application --port 8080``。"""
from __future__ import annotations

import argparse
from wsgiref.simple_server import make_server

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from services.workbench.service import WorkbenchService
from tests.full_v1.execution.memory import InMemoryWorkbenchRepository

from .http import Application, AuthenticatedContext, StaticSessionResolver


def create_dev_application() -> Application:
    """只建立明示的合成帳號；正式部署必須注入驗證 middleware 與 PG repository。"""
    tenant = "00000000-0000-4000-8000-000000000001"
    merchant = AuthenticatedContext(tenant, {"actor_kind": "EMPLOYEE", "actor_id": "00000000-0000-4000-8000-000000000002"},
                                    "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"}))
    partner = AuthenticatedContext(tenant, {"actor_kind": "PARTNER", "actor_id": "00000000-0000-4000-8000-000000000003"},
                                   "PARTNER", frozenset({"workbench:read", "partner:workbench:read"}))
    return Application(sessions=StaticSessionResolver({"dev-merchant": merchant, "dev-partner": partner}),
                       workbench=WorkbenchService(repository=InMemoryWorkbenchRepository(), connector=OtaDelayedPublicationMock()))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    with make_server("127.0.0.1", args.port, create_dev_application()) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
