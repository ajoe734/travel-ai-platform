"""隔離開發入口共用 scripts.run_full_v1。"""
from __future__ import annotations

import os
from functools import partial
from . import booking
from datetime import timedelta
from uuid import uuid5
from db.seeds import full_v1 as seed
from .journey import Journey
from .provider import OfflinePublication
from .runtime import require_traveler

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from db.repository import db
from services.delivery.service import notification_center
from services.insights import build_store_sources_for_context, build_four_axis_overview
from services.insights.improvement_metrics import calculate_observations
from db.repository.ops_repository import recovery_backlog
from services.onboarding.service import Onboarding
from services.organization.context import StoreSession
from services.workbench.errors import WorkNotFoundError
from services.workbench.repository import PostgresWorkbenchRepository
from services.workbench.service import WorkbenchService

from .http import Application, AuthenticatedContext, InvalidApplicationRequest, StaticSessionResolver


def create_dev_application(database_url: str | None = None, *, store_label: str | None = None) -> Application:
    """組裝合成登入與正式 PostgreSQL repository，絕不載入 tests 替身。"""
    database_url = database_url or os.environ.get("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL is required; dev application uses PostgresWorkbenchRepository")
    tenant = "00000000-0000-4000-8000-000000000001"
    organization = "00000000-0000-4000-8000-000000000000"
    employee = "00000000-0000-4000-8000-000000000002"
    if store_label is not None:
        if store_label not in ("north", "south"):
            raise ValueError("未知合成據點")
        store = seed.ids(seed.DEFAULT, store_label)
        tenant, organization = store["store"], str(seed.DEFAULT)
        employee = str(uuid5(seed.DEFAULT, "dev-actor"))
    merchant = AuthenticatedContext(tenant, {"actor_kind": "EMPLOYEE", "actor_id": employee},
                                    "MERCHANT_USER", frozenset({"workbench:read", "workbench:write"} |
                                                               ({"journeys:offline"} if store_label else set())))
    partner = AuthenticatedContext(tenant, {"actor_kind": "PARTNER", "actor_id": "00000000-0000-4000-8000-000000000003"},
                                   "PARTNER", frozenset({"workbench:read", "partner:workbench:read"}))
    traveler = AuthenticatedContext(tenant, {"actor_kind": "CUSTOMER", "actor_id": "00000000-0000-4000-8000-000000000004"},
                                    "TRAVELER", frozenset({"traveler:work:read"} | ({"traveler:booking:confirm", "traveler:refund:confirm"} if store_label else set())))
    no_scope = AuthenticatedContext(None, merchant.actor, "MERCHANT_USER", frozenset({"workbench:read"}))
    repository = PostgresWorkbenchRepository(lambda: db.connect(database_url), actor_id=merchant.actor["actor_id"])
    connector = OfflinePublication(database_url, tenant) if store_label else OtaDelayedPublicationMock()
    workbench = WorkbenchService(repository=repository, connector=connector)

    def store_view(context, group):
        with db.connect(database_url) as conn:
            session = StoreSession(conn, organization_id=organization, actor_id=context.actor["actor_id"])
            with session.command(session.switch(context.tenant_id)) as command:
                command.require("MANAGER", "OPERATOR")
                if group == "support":
                    return {"items": recovery_backlog(command.conn, tenant_id=command.tenant)}
                now = command.conn.execute("SELECT clock_timestamp()").fetchone()[0]
                sources = build_store_sources_for_context(
                    command, timezone="UTC", as_of=now.isoformat(), version="db-v1",
                    required_cost_kinds=("fulfillment",))
                end = now.date() + timedelta(days=1)
                start = end - timedelta(days=30)
                observations = calculate_observations(sources, tenant_id=command.tenant, store_id=command.tenant,
                    case_id=store["case"], start=start, end=end)
                return dict(build_four_axis_overview(observations), start=start.isoformat(),
                            end=end.isoformat(), timezone="UTC", as_of=now.isoformat())

    def onboarding_command(context: AuthenticatedContext, payload: dict) -> dict:
        # StoreSession rechecks membership and establishes RLS from the verified actor.
        if not isinstance(payload, dict):
            raise InvalidApplicationRequest("導入命令必須是物件")
        action, channel, revision, args = (payload.get("action"), payload.get("channel"),
                                            payload.get("expected_revision"), payload.get("args", {}))
        if not isinstance(action, str) or not action.strip() or not isinstance(channel, str) or not channel.strip() or type(revision) is not int or not isinstance(args, dict):
            raise InvalidApplicationRequest("action、channel、expected_revision 與 args 必須完整且型別正確")
        with db.connect(database_url) as conn:
            session = StoreSession(conn, organization_id=organization, actor_id=context.actor["actor_id"])
            scope = session.switch(context.tenant_id)
            with session.command(scope) as command:
                try:
                    if action == "RESUME":
                        return Onboarding({}).resume(command, channel)
                    return Onboarding({}).change(command, channel, revision, action, **args)
                except (KeyError, TypeError, ValueError) as exc:
                    raise InvalidApplicationRequest(str(exc)) from exc

    def inbound_event(tenant_id: str, payload: dict) -> dict:
        # This endpoint is a narrowly validated execution-result webhook.
        # Channel-message receipt is handled by FV1-CHANNELS' durable
        # ``receive_inbound_message`` adapter before it reaches application.
        # Keep the contract explicit rather than splatting an untrusted body.
        required = {"task_id", "event_id", "source_event_id", "producer", "outcome", "now"}
        if not isinstance(payload, dict) or set(payload) - {
            *required, "external_ref", "source_sequence", "source_revision", "environment",
            "connector_account_id", "waiting_on", "next_check_at", "fail_reason", "evidence_type",
            "escalation_owner", "observed_sales_state", "channel", "listing_id", "observed_payload",
            "submission_ref", "reconciliation_token", "business_key",
        } or any(not isinstance(payload.get(key), str) or not payload[key].strip() for key in required):
            raise InvalidApplicationRequest("收件 webhook 欄位不完整或格式無效")
        try:
            return workbench.process_inbound_event(tenant_id=tenant_id, **payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise InvalidApplicationRequest(str(exc)) from exc

    def notifications(tenant_id: str, work_id: str) -> list[dict]:
        with repository.short_tx(tenant_id) as conn:
            return notification_center(conn, tenant_id=tenant_id, work_id=work_id)

    def traveler_work(context: AuthenticatedContext, work_id: str) -> dict:
        # Reading the merchant-safe status first would disclose a merchant's
        # work to every traveler in the tenant.  Verify the durable principal
        # from the repository before constructing any projection.
        work = repository.get_work(context.tenant_id, work_id)
        if work is None or work.get("principal") != dict(context.actor) or context.actor.get("actor_kind") != "CUSTOMER":
            raise WorkNotFoundError("旅客不可存取此工作")
        if store_label:
            with repository.short_tx(context.tenant_id) as conn:
                require_traveler(conn, store, work_id)
                row = conn.execute("""SELECT o.id::text FROM work_context x JOIN order_record o
                    ON (o.tenant_id,o.id)=(x.target_tenant_id,x.target_id) WHERE x.tenant_id=%s
                    AND x.work_id=%s AND x.ref_kind='ORDER' AND o.case_id=%s""",
                    (context.tenant_id, work_id, work["case_id"]["id"])).fetchone()
            return dict(status=work["status"], order_ref=row[0] if row else None, next_step="請依通知接續")
        return {"status": work["status"], "order_ref": work_id, "next_step": "請依通知接續"}

    def source_reader(context: AuthenticatedContext, work_id: str) -> dict:
        if journey:
            return {"work": journey(context, work_id, "trace", {}, "")}
        return {"work": workbench.get_work_status(context.tenant_id, work_id)}

    journey = None
    if store_label:
        journey = Journey(repository, store, "TWD" if store_label == "north" else "JPY", traveler.actor)
    return Application(booking=partial(booking.command, repository, database_url, store) if store_label else None,
                       journey=journey, store_view=store_view if store_label else None, sessions=StaticSessionResolver({"dev-merchant": merchant, "dev-partner": partner,
                                                        "dev-traveler": traveler, "dev-no-scope": no_scope}),
                       workbench=workbench, traveler_work=traveler_work, source_reader=source_reader,
                       ai_owner={"actor_kind": "AI_AGENT", "actor_id": "00000000-0000-4000-8000-000000000005"},
                       onboarding_command=onboarding_command, inbound_event=None if store_label else inbound_event,
                       notification_center=notifications)


if __name__ == "__main__":
    from scripts.run_full_v1 import main
    raise SystemExit(main(["serve"]))
