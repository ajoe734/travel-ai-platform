"""隔離開發入口共用 scripts.run_full_v1。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
import hashlib
import hmac
from http import HTTPStatus
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import threading
from types import SimpleNamespace
from uuid import uuid4, uuid5

from . import booking
from db.seeds import full_v1 as seed
from .journey import Journey
from .provider import OfflinePublication
from .runtime import require_traveler
from .thread_channels import SignedTextRoute
from .threads import ThreadRuntime

from connectors.messaging import (
    ChannelOptIn,
    SignedTextWebhookVerifier,
    TextChannelAdapter,
    WebhookAccountConfig,
    compute_webhook_signature,
    default_text_capabilities,
)
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from connectors.voice_gateway.boundary import (
    CAP_TRANSPORT_MAP,
    VoiceGatewayBoundary,
    default_development_capabilities,
)
from connectors.voice_gateway.errors import HandoffIsolationError
from connectors.voice_gateway.types import TransferState, TransportKind, VerificationTier
from db.repository import (
    case_repository,
    conversation_repository,
    db,
    full_v1,
)
from db.repository.full_v1 import thread_scope
from db.repository.ops_repository import recovery_backlog
from db.repository.outbox_inbox_repository import append_next_outbox_event
from services.conversations.ingress import ChannelAccount
from services.conversations.ownership import LeaseEvent, apply_thread_event
from services.conversations.text import TextThreadBinding
from services.delivery.service import notification_center
from services.insights import build_store_sources_for_context, build_four_axis_overview
from services.insights.improvement_metrics import calculate_observations
from services.onboarding.service import Onboarding
from services.organization.context import StoreSession
from services.voice.errors import VoiceStateConflict
from services.voice.gateway import TravelGateway, VoiceRoute
from services.voice.gateway_store import GatewayStore
from services.voice.service import VoiceService
from services.voice.thread_binding import TrustedVoiceBinding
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
    connector = OfflinePublication(database_url, store) if store_label else OtaDelayedPublicationMock()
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


PRODUCTION_ENV_KEYS = (
    "ENVIRONMENT",
    "APP_ENV",
    "TRAVEL_ENV",
    "FV1_ENVIRONMENT",
    "NODE_ENV",
    "FV1_MODE",
)
_BLOCKED_ENV_VALUES = {"prod", "production", "live", "staging"}
_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
}
_THREAD_VIEW_CAPABILITIES = frozenset(
    {
        "workbench:read",
        "workbench:write",
        "threads:internal",
        "threads:restricted",
        "threads:pii",
        "threads:transcript",
    }
)


def require_non_production_environment(
    env: Mapping[str, str],
    *,
    environment: str,
    provider_mode: str,
    bind_host: str,
) -> None:
    """拒絕非回環綁定、非離線模式與任何正式／預發布環境設定。"""
    if bind_host != "127.0.0.1":
        raise ValueError("隔離測試入口只允許綁定 127.0.0.1")
    if provider_mode != "offline":
        raise ValueError("隔離測試入口只允許 offline 模式")
    if environment != "MOCK":
        raise ValueError("正式模式禁止啟用合成登入與隔離工作台入口")
    if env.get("FV1_PROVIDER_MODE", "offline").strip().lower() != "offline":
        raise ValueError("正式模式禁止啟用合成登入注入：FV1_PROVIDER_MODE 必須為 offline")
    for key in PRODUCTION_ENV_KEYS:
        value = env.get(key)
        if not isinstance(value, str):
            continue
        normalized = value.strip().lower()
        if normalized in _BLOCKED_ENV_VALUES or normalized.startswith("prod"):
            raise ValueError(f"正式模式禁止啟用合成登入注入：{key}={value}")


class SameOriginWorkbenchWSGI:
    """同源工作台 WSGI 入口：提供 clients/full_v1 靜態檔並將 /v1/* 交給正式 Application。

    僅供 127.0.0.1 隔離測試環境使用。synthetic_login_token 只會在明確允許、
    非正式環境、MOCK ThreadRuntime 與 StaticSessionResolver 全部成立時對未帶
    Authorization 標頭的 /v1/* 請求注入。
    """

    def __init__(
        self,
        *,
        application: Application,
        files: Mapping[str, Path],
        synthetic_login_token: str | None = None,
        control_handler: Callable | None = None,
    ) -> None:
        self._application = application
        self._files = dict(files)
        self._synthetic_login_token = synthetic_login_token
        self._control_handler = control_handler

    def __call__(self, environ: Mapping[str, object], start_response: Callable[..., object]):
        path = str(environ.get("PATH_INFO", ""))
        method = str(environ.get("REQUEST_METHOD", "GET"))
        if self._control_handler is not None and path.startswith("/_phone_acceptance/"):
            return self._control_handler(environ, start_response)
        if path == "/healthz":
            return self._application(environ, start_response)
        if path == "/" and method == "GET":
            start_response(
                "302 Found",
                [
                    ("Location", "/thread-workbench.html"),
                    ("Content-Length", "0"),
                    ("Cache-Control", "no-store"),
                ],
            )
            return [b""]
        if not path.startswith("/v1/"):
            target = self._files.get(path) if method == "GET" else None
            if target is None:
                start_response(
                    "404 Not Found",
                    [("Content-Length", "0"), ("Cache-Control", "no-store")],
                )
                return [b""]
            body = target.read_bytes()
            start_response(
                "200 OK",
                [
                    ("Content-Type", _STATIC_TYPES[target.suffix]),
                    ("Content-Length", str(len(body))),
                    ("Cache-Control", "no-store"),
                ],
            )
            return [body]
        if self._synthetic_login_token is not None and not environ.get("HTTP_AUTHORIZATION"):
            forwarded = dict(environ)
            forwarded["HTTP_AUTHORIZATION"] = f"Bearer {self._synthetic_login_token}"
            return self._application(forwarded, start_response)
        return self._application(environ, start_response)


def create_same_origin_workbench_wsgi(
    *,
    application: Application,
    client_dir: Path | None = None,
    synthetic_login_token: str | None = None,
    allow_synthetic_login: bool = False,
    bind_host: str = "127.0.0.1",
    provider_mode: str = "offline",
    env: Mapping[str, str] | None = None,
    control_handler: Callable | None = None,
) -> SameOriginWorkbenchWSGI:
    """組裝同源工作台 WSGI，並在正式模式嚴格拒絕合成登入注入。"""
    if bind_host != "127.0.0.1":
        raise ValueError("隔離測試入口只允許綁定 127.0.0.1")
    if provider_mode != "offline":
        raise ValueError("隔離測試入口只允許 offline 模式")
    threads = getattr(application, "_threads", None)
    if threads is None:
        raise ValueError("同源工作台入口需要已組裝的 ThreadRuntime")
    environment = getattr(threads, "environment", None)
    if environment != "MOCK":
        raise ValueError("正式模式禁止啟用合成登入與隔離工作台入口")
    if synthetic_login_token is not None:
        if allow_synthetic_login is not True:
            raise ValueError("未明確啟用 allow_synthetic_login，拒絕注入合成登入")
        require_non_production_environment(
            os.environ if env is None else env,
            environment=environment,
            provider_mode=provider_mode,
            bind_host=bind_host,
        )
        if not isinstance(application._sessions, StaticSessionResolver):
            raise ValueError("正式登入解析器禁止啟用合成登入注入")
        if application._sessions.resolve(f"Bearer {synthetic_login_token}") is None:
            raise ValueError("合成登入 token 不存在或已失效")
    root_dir = client_dir or (Path(__file__).resolve().parents[2] / "clients/full_v1")
    if not root_dir.is_dir():
        raise ValueError(f"找不到工作台靜態目錄：{root_dir}")
    files = {
        f"/{path.name}": path
        for path in root_dir.iterdir()
        if path.is_file() and path.suffix in _STATIC_TYPES
    }
    return SameOriginWorkbenchWSGI(
        application=application,
        files=files,
        synthetic_login_token=synthetic_login_token,
        control_handler=control_handler,
    )


def _in_process_wsgi(application: Application, method: str, path: str, *, token: str, body: dict) -> tuple[int, dict]:
    raw = json.dumps(body).encode("utf-8")
    env = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": "",
        "CONTENT_LENGTH": str(len(raw)),
        "CONTENT_TYPE": "application/json",
        "wsgi.input": BytesIO(raw),
        "HTTP_AUTHORIZATION": f"Bearer {token}",
    }
    captured: dict = {}
    chunks = list(application(env, lambda status, headers: captured.update(status=status, headers=dict(headers))))
    payload = json.loads(b"".join(chunks).decode("utf-8"))
    return int(captured["status"].split()[0]), payload


class PhoneAcceptanceHarness:
    """手機實測隔離測試環境：正式 Application、ThreadRuntime 與拋棄式 PostgreSQL。

    絕不匯入 tests/ 替身，絕不用於正式環境。只綁 127.0.0.1，透過受控本機介面
    提供 status、reset、pbx 與 shutdown。
    """

    def __init__(
        self,
        database_url: str,
        *,
        store_label: str = "north",
        lease_hours: int = 4,
        bind_host: str = "127.0.0.1",
        provider_mode: str = "offline",
        env: Mapping[str, str] | None = None,
        allow_synthetic_login: bool = True,
        control_token: str | None = None,
        port: int = 8090,
        on_shutdown: Callable[[], None] | None = None,
    ) -> None:
        if not database_url:
            raise ValueError("需要隔離資料庫連線字串")
        if store_label not in ("north", "south"):
            raise ValueError("store_label 必須為 north 或 south")
        if type(lease_hours) is not int or not 1 <= lease_hours <= 24:
            raise ValueError("lease_hours 必須介於 1 與 24 之間")
        resolved_env = os.environ if env is None else env
        require_non_production_environment(
            resolved_env,
            environment="MOCK",
            provider_mode=provider_mode,
            bind_host=bind_host,
        )
        self.database_url = database_url
        self.store_label = store_label
        self.lease_hours = lease_hours
        self.bind_host = bind_host
        self.port = port
        self.allow_synthetic_login = bool(allow_synthetic_login)
        self.control_token = control_token or secrets.token_hex(24)
        self._on_shutdown = on_shutdown
        self._lock = threading.Lock()
        self._threads_state: dict[str, dict] = {}
        self._voice_routes: dict[str, tuple[TravelGateway, str]] = {}
        self.slots: dict[str, dict] = {}
        self.reset_count = 0

        self.store = seed.ids(seed.DEFAULT, store_label)
        other_label = "south" if store_label == "north" else "north"
        self.other_store = seed.ids(seed.DEFAULT, other_label)
        self.actor_id = str(uuid5(seed.DEFAULT, "dev-actor"))
        self.ai_actor_id = str(seed.DEFAULT)
        self.currency = "TWD" if store_label == "north" else "JPY"
        self.scale_ref = f"iso4217-{self.currency}"
        self.synthetic_token = "phone-staff" if self.allow_synthetic_login else None

        merchant = AuthenticatedContext(
            self.store["store"],
            {"actor_kind": "EMPLOYEE", "actor_id": self.actor_id},
            "MERCHANT_USER",
            _THREAD_VIEW_CAPABILITIES,
        )
        south = AuthenticatedContext(
            self.other_store["store"],
            {"actor_kind": "EMPLOYEE", "actor_id": self.actor_id},
            "MERCHANT_USER",
            _THREAD_VIEW_CAPABILITIES,
        )
        self.sessions = StaticSessionResolver({"phone-staff": merchant, "phone-south": south})
        self.runtime = ThreadRuntime(
            connect=self._connect,
            authorize=lambda *_: True,
            environment="MOCK",
            channels=self._channels,
            claims=self._claims,
            evidence=self._evidence,
            replies=self._replies,
            voice=self._voice,
        )
        repository = PostgresWorkbenchRepository(self._connect, actor_id=self.actor_id)
        self.application = Application(
            sessions=self.sessions,
            threads=self.runtime,
            workbench=WorkbenchService(repository=repository),
            source_reader=lambda *_: {"price": 1800},
            ai_owner={"actor_kind": "AI_AGENT", "actor_id": self.ai_actor_id},
        )
        self.wsgi = create_same_origin_workbench_wsgi(
            application=self.application,
            synthetic_login_token=self.synthetic_token,
            allow_synthetic_login=self.allow_synthetic_login,
            bind_host=bind_host,
            provider_mode=provider_mode,
            env=resolved_env,
            control_handler=self._control,
        )
        self.reset()

    def _connect(self):
        return db.connect(self.database_url)

    def _channels(self, _conn, _context, thread_id, _provider):
        with self._lock:
            state = self._threads_state.get(thread_id)
        return state["channel"] if state else None

    def _claims(self, _conn, context, event):
        with self._lock:
            state = self._threads_state.get(event.thread["id"])
        if state is None:
            return None
        tenant = self.store["store"]
        proof = {
            "thread": state["lease"]["thread"],
            "attempt": state["request"].attempt,
            "actor": {"tenant_id": tenant, "id": context.actor["actor_id"]},
            "expected_epoch": 3,
            "accepted": state["accepted_ref"],
            "connected": state["bridged_ref"],
            "outcome": "CLAIMED",
        }
        return "INBOX", state["accepted_ref"], state["bridged_ref"], lambda _source, _key: proof

    def _evidence(self, conn, context, history):
        with self._lock:
            state = self._threads_state.get(history["thread"]["id"])
        if state is None:
            return {}
        tenant = context.tenant_id
        work_row = conn.execute(
            "SELECT id::text FROM work WHERE tenant_id=%s AND case_id=%s AND status='RUNNING'",
            (tenant, state["case_id"]),
        ).fetchone()
        case_ref = {"tenant_id": tenant, "id": state["case_id"]}
        work_id = work_row[0] if work_row else state["work_id"]
        return {
            "identity_link": state["identity_link"],
            "active_case": case_ref,
            "active_work": {"tenant_id": tenant, "id": work_id},
            "active_work_case": case_ref,
        }

    def _replies(self, conn, context, cause):
        with self._lock:
            state = next(
                (s for s in self._threads_state.values() if s["case_id"] == cause["case"]["id"]),
                None,
            )
        if state is None:
            return None
        revision = conn.execute(
            "SELECT owner_revision FROM case_record WHERE tenant_id=%s AND id=%s",
            (context.tenant_id, cause["case"]["id"]),
        ).fetchone()[0]
        tenant = self.store["store"]
        thread_id = state["thread_id"]

        def enqueue(c, result):
            event = result.event
            append_next_outbox_event(
                c,
                tenant_id=tenant,
                event_id=str(uuid4()),
                aggregate_type="Case",
                aggregate_id=event["case"]["id"],
                event_type="Conversation.CustomerReplyRequested",
                schema_version="1.1",
                payload={
                    "case_id": event["case"]["id"],
                    "thread_id": thread_id,
                    "reply_event_id": event["event_id"],
                    "owner_epoch": event["owner_epoch"],
                    "text": result.rendered_text,
                },
                occurred_at=event["occurred_at"],
                causation_id=event["event_id"],
            )

        return SimpleNamespace(
            adapter=state["adapter"],
            owner_revision=revision,
            opt_in=state["opt_in"],
            enqueue=enqueue,
        )

    def _voice(self, _conn, _context, session):
        with self._lock:
            return self._voice_routes.get(session["session"]["id"])

    def _create_case_and_order(self, conn, tenant: str, summary: str) -> tuple[str, str]:
        case_id = str(uuid4())
        quote_id = str(uuid4())
        order_id = str(uuid4())
        case_repository.create_case(
            conn,
            tenant_id=tenant,
            case_id=case_id,
            case_type="BOOKING",
            demand_revision=1,
            current_owner={"actor_kind": "AI_AGENT", "actor_id": self.ai_actor_id},
            next_step={"summary": summary},
        )
        content_hash = hashlib.sha256(quote_id.encode("utf-8")).hexdigest()
        conn.execute(
            """INSERT INTO quote_snapshot
               (tenant_id, id, case_id, content, content_hash,
                total_amount_minor_units, total_currency, total_currency_scale_ref)
               VALUES (%s, %s, %s, '{}'::jsonb, %s, '1800', %s, %s)""",
            (tenant, quote_id, case_id, content_hash, self.currency, self.scale_ref),
        )
        conn.execute(
            """INSERT INTO order_record
               (tenant_id, id, case_id, quote_id, status,
                total_amount_minor_units, total_currency, total_currency_scale_ref,
                supplier_booking_status, payment_status)
               VALUES (%s, %s, %s, %s, 'CONFIRMED', '1800', %s, %s, 'CONFIRMED', 'CAPTURED')""",
            (tenant, order_id, case_id, quote_id, self.currency, self.scale_ref),
        )
        return case_id, order_id

    @staticmethod
    def _issue_session_grant(
        conn,
        *,
        tenant: str,
        case_id: str,
        resource_id: str,
        session_id: str,
        conversation_id: str,
        subject_id: str,
        issued_at: str,
        verified_at: str,
        expires_at: str,
    ) -> dict:
        def ref(value: str) -> dict:
            return {"tenant_id": tenant, "id": value}

        binding = {
            "channel_identity": ref(str(uuid4())),
            "conversation": ref(conversation_id),
            "subject": ref(subject_id),
        }
        identity = {
            **binding,
            "schema_version": "1.0",
            "tenant_id": tenant,
            "link": ref(str(uuid4())),
            "revision": 1,
            "status": "VERIFIED",
            "proof": ref(str(uuid4())),
        }
        full_v1.append_identity(conn, identity, case_id=case_id)
        challenge = {
            **binding,
            "schema_version": "1.1",
            "tenant_id": tenant,
            "method": "OTP",
            "challenge": ref(str(uuid4())),
            "issued_at": issued_at,
            "verified_at": verified_at,
            "expires_at": expires_at,
            "evidence_ref": identity["proof"],
        }
        link = {
            "schema_version": "1.1",
            "tenant_id": tenant,
            "identity": identity,
            "challenge": challenge,
            "identity_grant": ref(str(uuid4())),
            "case": ref(case_id),
            "resource": ref(resource_id),
            "purpose": "BOOK",
            "expires_at": expires_at,
            "revoked_at": None,
        }
        thread_scope.issue_grant(conn, link, session_id=session_id)
        return link

    def provision_thread(self, slot: str) -> dict:
        """建立一筆符合手機實測五項初始條件的獨立 Thread。"""
        tenant = self.store["store"]
        actor = self.actor_id
        now = datetime.now(timezone.utc)
        issued_at = (now - timedelta(minutes=2)).isoformat()
        verified_at = (now - timedelta(minutes=1)).isoformat()
        expires_at = (now + timedelta(hours=self.lease_hours)).isoformat()

        def ref(value: str) -> dict:
            return {"tenant_id": tenant, "id": value}

        thread_id = str(uuid4())
        web_session_id = str(uuid4())
        web_account_id = str(uuid4())
        web_conv_id = str(uuid4())
        line_session_id = str(uuid4())
        line_account_id = str(uuid4())
        line_conv_id = str(uuid4())
        line_subject_id = str(uuid4())
        voice_conv_id = str(uuid4())
        voice_account_id = str(uuid4())
        voice_external_ref = str(uuid4())
        voice_provider_ref = str(uuid4())
        voice_subject_id = str(uuid4())
        work_id = str(uuid4())
        store_scope = {"tenant_id": tenant, "actor_id": actor}
        voice_service = VoiceService(transfer_destinations={"desk"})

        with self._connect() as conn, full_v1.store_transaction(conn, **store_scope):
            case_id, order_id = self._create_case_and_order(conn, tenant, f"手機實測隔離案件 ({slot})")
            principal_json = json.dumps({"actor_kind": "AI_AGENT", "actor_id": self.ai_actor_id})
            conn.execute(
                """INSERT INTO work
                   (tenant_id, id, case_id, work_type, objective,
                    completion_contract_version, completion_conditions, principal, status)
                   VALUES (%s, %s, %s, 'BOOKING', %s, 'v1', '{}'::jsonb, %s, 'RUNNING')""",
                (tenant, work_id, case_id, f"手機實測隔離工作 ({slot})", principal_json),
            )
            conn.execute(
                "INSERT INTO source_account VALUES (%s, %s, %s, 'WEB')",
                (tenant, web_account_id, str(uuid4())),
            )
            conversation_repository.register_session(
                conn,
                thread_id=thread_id,
                conversation_id=web_conv_id,
                session_id=web_session_id,
                account_id=web_account_id,
                channel="WEB",
                external_ref=web_conv_id,
                provider_ref=web_session_id,
                case_ids=[case_id],
            )
            lease = {
                "schema_version": "1.1",
                "tenant_id": tenant,
                "thread": ref(thread_id),
                "owner": ref(self.ai_actor_id),
                "owner_epoch": 1,
                "state": "AI_ACTIVE",
                "handoff_attempt": None,
                "accepted_evidence": None,
                "connected_evidence": None,
                "expires_at": expires_at,
            }
            thread_scope.append_lease(conn, lease, expected_epoch=0)
            request = LeaseEvent(
                event_id=str(uuid4()),
                kind="REQUEST",
                expected_epoch=1,
                thread=lease["thread"],
                attempt=ref(str(uuid4())),
            )

            conn.execute(
                "INSERT INTO source_account VALUES (%s, %s, %s, 'LINE')",
                (tenant, line_account_id, str(uuid4())),
            )
            conversation_repository.register_session(
                conn,
                thread_id=thread_id,
                conversation_id=line_conv_id,
                session_id=line_session_id,
                account_id=line_account_id,
                channel="LINE",
                external_ref=line_conv_id,
                provider_ref=line_session_id,
                case_ids=[case_id],
            )
            identity_link = self._issue_session_grant(
                conn,
                tenant=tenant,
                case_id=case_id,
                resource_id=order_id,
                session_id=line_session_id,
                conversation_id=line_conv_id,
                subject_id=line_subject_id,
                issued_at=issued_at,
                verified_at=verified_at,
                expires_at=expires_at,
            )

            # 獨立第二案供 ACTIVE VOICE session（真人接手第一案後仍可提出轉接）
            voice_case_id, voice_order_id = self._create_case_and_order(conn, tenant, f"手機實測語音案件 ({slot})")
            binding = TrustedVoiceBinding(
                tenant,
                thread_id,
                voice_conv_id,
                voice_account_id,
                voice_external_ref,
                voice_case_id,
                voice_provider_ref,
            )
            conn.execute(
                "INSERT INTO source_account VALUES (%s, %s, %s, 'VOICE')",
                (tenant, binding.account_id, str(uuid4())),
            )
            voice_session = voice_service.create_thread_bound_session(
                conn,
                binding=binding,
                transport="WEBRTC",
                provider_session_ref=binding.provider_ref,
                recording_policy={"recording": False},
                recording_notice_given=False,
            )
            voice_grant = self._issue_session_grant(
                conn,
                tenant=tenant,
                case_id=voice_case_id,
                resource_id=voice_order_id,
                session_id=voice_session["id"],
                conversation_id=binding.conversation_id,
                subject_id=voice_subject_id,
                issued_at=issued_at,
                verified_at=verified_at,
                expires_at=expires_at,
            )["identity_grant"]["id"]
            voice_route = VoiceRoute(
                binding,
                voice_session["id"],
                voice_subject_id,
                voice_grant,
                1,
                1,
                TransportKind.WEBRTC,
                VerificationTier.CONTRACT_UNIT,
            )
            voice_service.start_session(conn, **voice_route.local())

        @contextmanager
        def voice_transaction(_route):
            with self._connect() as fresh, full_v1.store_transaction(fresh, **store_scope):
                yield fresh

        caps = default_development_capabilities()
        webrtc_key = CAP_TRANSPORT_MAP[TransportKind.WEBRTC]
        caps[webrtc_key] = replace(
            caps[CAP_TRANSPORT_MAP[TransportKind.PBX_ARI_EXTERNAL_MEDIA]],
            capability_key=webrtc_key,
            inventory_model="WEBRTC_PEER",
        )
        gateway_store = GatewayStore(
            voice=voice_service,
            transaction=voice_transaction,
            agent_options=None,
            segment=None,
        )
        gateway = TravelGateway(
            VoiceGatewayBoundary(caps),
            tenants=[tenant],
            resolve=lambda *_: voice_route,
            store=gateway_store,
        )
        accepted_transfers: list[str] = []
        original_request_transfer = gateway.boundary.request_transfer

        def record_transfer(**kwargs):
            record = original_request_transfer(**kwargs)
            accepted_transfers.append(record.transfer_id)
            return record

        gateway.boundary.request_transfer = record_transfer
        gateway.connect(
            tenant,
            binding.provider_ref,
            {
                "peer_connection_ref": f"phone-acceptance-{slot}",
                "codec": "opus",
                "sample_rate_hz": 48000,
                "ice_state": "connected",
            },
        )

        signing_secret = secrets.token_hex(16)
        adapter = TextChannelAdapter(
            tenant_id=tenant,
            account_id=line_account_id,
            environment="MOCK",
            channel_type="LINE",
            producer="line-phone-acceptance",
            capabilities=default_text_capabilities("LINE"),
            external_inbox_ref=f"inbox-line-{slot}",
        )
        text_binding = TextThreadBinding(
            tenant,
            "MOCK",
            thread_id,
            line_conv_id,
            line_session_id,
            actor,
            str(uuid4()),
            case_id,
            identity_grant_id=identity_link["identity_grant"]["id"],
        )
        verifier = SignedTextWebhookVerifier(
            {"line": WebhookAccountConfig("line", adapter, signing_secret)},
            resolve_binding=lambda *_: text_binding,
            clock=lambda: verified_at,
        )
        channel = SignedTextRoute(
            ChannelAccount(tenant, line_account_id, "MOCK", adapter.producer, actor),
            "LINE",
            verifier,
            lambda _subject: None,
            lambda _receipt: None,
        )
        opt_in = ChannelOptIn(
            tenant,
            line_account_id,
            "MOCK",
            "LINE",
            "guest",
            "GRANTED",
            "CUSTOMER_REPLY",
            evidence_ref_id=str(uuid4()),
            granted_at=issued_at,
            expires_at=expires_at,
            external_inbox_ref=f"inbox-line-{slot}",
        )

        state = {
            "slot": slot,
            "thread_id": thread_id,
            "case_id": case_id,
            "work_id": work_id,
            "voice_case_id": voice_case_id,
            "voice_session_id": voice_session["id"],
            "binding": binding,
            "gateway": gateway,
            "accepted_transfers": accepted_transfers,
            "adapter": adapter,
            "channel": channel,
            "opt_in": opt_in,
            "identity_link": identity_link,
            "lease": lease,
            "request": request,
            "accepted_ref": ref(str(uuid4())),
            "bridged_ref": ref(str(uuid4())),
            "expires_at": expires_at,
        }
        with self._lock:
            self._threads_state[thread_id] = state
            self._voice_routes[voice_session["id"]] = (gateway, "desk")

        payload = json.dumps(
            {
                "source_event_id": f"line-{slot}-{uuid4().hex[:8]}",
                "external_conversation_ref": line_conv_id,
                "provider_session_ref": line_session_id,
                "external_actor_ref": "guest",
                "external_inbox_ref": f"inbox-line-{slot}",
                "occurred_at": issued_at,
                "text": "想改期",
                "content_ref_id": str(uuid4()),
            }
        )
        signature = compute_webhook_signature("LINE", signing_secret=signing_secret, raw_body=payload.encode("utf-8"))
        status, result = _in_process_wsgi(
            self.application,
            "POST",
            f"/v1/threads/{thread_id}/inbound",
            token="phone-staff",
            body={"provider": "line", "payload": payload, "signature": signature},
        )
        if (status, result.get("outcome")) != (202, "CREATED"):
            raise RuntimeError(f"合成旅客訊息未能入庫：{status} {result}")

        with self._connect() as conn, full_v1.store_transaction(conn, **store_scope):
            apply_thread_event(conn, request)
            queued = apply_thread_event(
                conn,
                replace(request, kind="QUEUE", expected_epoch=2, event_id=str(uuid4())),
            )
            inbound_event_id = conn.execute(
                "SELECT id::text FROM conversation_event WHERE tenant_id=%s AND thread_id=%s ORDER BY sequence LIMIT 1",
                (tenant, thread_id),
            ).fetchone()[0]
        if (queued["state"], queued["owner_epoch"]) != ("HUMAN_QUEUED", 3):
            raise RuntimeError(f"Thread 初始狀態不符：{queued}")

        return {
            "slot": slot,
            "thread_id": thread_id,
            "case_id": case_id,
            "work_id": work_id,
            "voice_session_id": voice_session["id"],
            "voice_case_id": voice_case_id,
            "inbound_event_id": inbound_event_id,
            "state": queued["state"],
            "owner_epoch": queued["owner_epoch"],
            "expires_at": expires_at,
        }

    def reset(self) -> dict:
        """重新建立兩筆彼此獨立的手機與鍵盤實測 Thread。"""
        mobile = self.provision_thread("mobile")
        keyboard = self.provision_thread("keyboard")
        with self._lock:
            self.reset_count += 1
            self.slots = {"mobile": mobile, "keyboard": keyboard}
        return self.snapshot()

    def deliver_pbx(self, target: str, state_name: str) -> dict:
        """由隔離控制端送入 PBX 轉接結果（RINGING / BRIDGED_CONNECTED / FAILED_NO_AGENT）。"""
        if state_name not in ("RINGING", "BRIDGED_CONNECTED", "FAILED_NO_AGENT"):
            raise ValueError(f"不支援的 PBX 轉接狀態：{state_name}")
        with self._lock:
            slot_meta = self.slots.get(target)
            thread_id = slot_meta["thread_id"] if slot_meta else target
            state = self._threads_state.get(thread_id)
        if state is None:
            raise KeyError(f"找不到目標 Thread：{target}")
        if not state["accepted_transfers"]:
            raise ValueError("此 Thread 尚未送出轉接請求")
        transfer_id = state["accepted_transfers"][-1]
        transfer_state = TransferState[state_name]
        state["gateway"].transfer_result(
            state["binding"].tenant_id,
            state["binding"].provider_ref,
            transfer_id,
            transfer_state,
            connected_ref=str(uuid4()) if transfer_state is TransferState.BRIDGED_CONNECTED else None,
        )
        return {"thread_id": thread_id, "transfer_id": transfer_id, "state": state_name}

    def snapshot(self) -> dict:
        with self._lock:
            mobile = dict(self.slots["mobile"])
            keyboard = dict(self.slots["keyboard"])
            reset_count = self.reset_count
        return {
            "status": "running",
            "mode": "offline",
            "environment": "MOCK",
            "host": self.bind_host,
            "port": self.port,
            "url": f"http://{self.bind_host}:{self.port}/thread-workbench.html",
            "base_url": f"http://{self.bind_host}:{self.port}",
            "store": self.store_label,
            "tenant_id": self.store["store"],
            "synthetic_login_enabled": self.allow_synthetic_login,
            "lease_hours": self.lease_hours,
            "reset_count": reset_count,
            "thread_mobile_id": mobile["thread_id"],
            "thread_keyboard_id": keyboard["thread_id"],
            "expires_at": mobile["expires_at"],
            "threads": {"mobile": mobile, "keyboard": keyboard},
        }

    @staticmethod
    def _json_response(start_response, status: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        start_response(
            f"{status} {HTTPStatus(status).phrase}",
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
            ],
        )
        return [body]

    def _control(self, environ: Mapping[str, object], start_response: Callable[..., object]):
        supplied = environ.get("HTTP_X_PHONE_ACCEPTANCE_CONTROL", "")
        if not isinstance(supplied, str) or not hmac.compare_digest(supplied, self.control_token):
            return self._json_response(start_response, 403, {"error": "控制權杖無效"})
        path = str(environ.get("PATH_INFO", ""))
        method = str(environ.get("REQUEST_METHOD", "GET"))
        try:
            if path == "/_phone_acceptance/status" and method == "GET":
                return self._json_response(start_response, 200, self.snapshot())
            if path == "/_phone_acceptance/reset" and method == "POST":
                return self._json_response(start_response, 200, self.reset())
            if path == "/_phone_acceptance/pbx" and method == "POST":
                length = int(environ.get("CONTENT_LENGTH") or 0)
                stream = environ.get("wsgi.input")
                raw = stream.read(length) if stream is not None and length > 0 else b"{}"
                data = json.loads(raw.decode("utf-8"))
                result = self.deliver_pbx(str(data.get("thread", "")), str(data.get("state", "")))
                return self._json_response(start_response, 200, result)
            if path == "/_phone_acceptance/shutdown" and method == "POST":
                response = self._json_response(start_response, 200, {"status": "stopping"})

                def shutdown_after_response():
                    # WSGI 取出內容後才寫入連線。等待寫完或中斷關閉迭代器，避免程序搶先退出。
                    try:
                        yield from response
                    finally:
                        if self._on_shutdown is not None:
                            threading.Thread(target=self._on_shutdown, daemon=True).start()

                return shutdown_after_response()
            return self._json_response(start_response, 404, {"error": "未知控制端點"})
        except (ValueError, KeyError, json.JSONDecodeError) as exc:
            return self._json_response(start_response, 400, {"error": str(exc)})
        except (VoiceStateConflict, HandoffIsolationError) as exc:
            return self._json_response(start_response, 409, {"error": str(exc)})
        except PermissionError as exc:
            return self._json_response(start_response, 403, {"error": str(exc)})
        except Exception as exc:
            return self._json_response(start_response, 500, {"error": f"控制端處理失敗 ({type(exc).__name__})"})


if __name__ == "__main__":
    from scripts.run_full_v1 import main
    raise SystemExit(main(["serve"]))
