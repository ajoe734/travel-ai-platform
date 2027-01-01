"""FV1-APP-SINGLE-ENTRY 單元測試：受管組裝、導入唯一建構點、run_worker、決定清單與共用靜態資產。"""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from services.application import decisions
from services.application.__main__ import create_dev_application, workbench_assets
from services.application.http import AuthenticatedContext, StaticSessionResolver, _HttpError
from services.application.store import ReportingScope, StoreServices, build_onboarding_runtime
from services.application.threads import ThreadRuntime, create_application
from services.onboarding.service import Onboarding
from services.workbench.repository import PostgresWorkbenchRepository
from tests.full_v1.application.test_http_entrypoint import call

TENANT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
ORG = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
ACTOR_ID = "00000000-0000-4000-8000-000000000002"
WORK_ID = "11111111-1111-4111-8111-111111111111"
THREAD_ID = "22222222-2222-4222-8222-222222222222"
SESSION_ID = "33333333-3333-4333-8333-333333333333"
CASE_ID = "44444444-4444-4444-8444-444444444444"


def _merchant(*, session_id: str | None = SESSION_ID, caps: frozenset[str] | None = None) -> AuthenticatedContext:
    return AuthenticatedContext(
        TENANT,
        {"actor_kind": "EMPLOYEE", "actor_id": ACTOR_ID},
        "MERCHANT_USER",
        caps if caps is not None else frozenset({"workbench:read", "workbench:write"}),
        session_id=session_id,
    )


def _prod_config(**overrides):
    conn = SimpleNamespace(execute=lambda *a, **kw: SimpleNamespace(fetchone=lambda: (1,), fetchall=lambda: []))
    repo = PostgresWorkbenchRepository(lambda: nullcontext(conn), actor_id=ACTOR_ID)
    merchant = _merchant()
    sessions = SimpleNamespace(resolve=lambda auth: merchant if auth == "Bearer m" else None)
    threads = ThreadRuntime(
        connect=lambda: nullcontext(conn),
        authorize=lambda *a: True,
        environment="PRODUCTION",
        provider_allowed=lambda *a: True,
    )
    connector = SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION"))
    base = dict(sessions=sessions, repository=repo, connector=connector, threads=threads)
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1. 受管 vs 隔離組裝邊界
# ---------------------------------------------------------------------------
def test_create_application_rejects_dev_dependencies_in_production():
    for bad in (
        dict(sessions=StaticSessionResolver({})),
        dict(connector=OtaDelayedPublicationMock()),
        dict(mock_workspace=object()),
        dict(inbound_event=lambda *a: {}),
        dict(mock_traveler_authorization=lambda *a: True),
        dict(threads=ThreadRuntime(lambda: None, lambda *a: True, "MOCK", provider_allowed=lambda *a: True)),
    ):
        with pytest.raises(ValueError):
            create_application(**_prod_config(**bad))


@pytest.mark.parametrize("conflict", ["threads", "traveler_binding", "inbound_event", "repository", "connector"])
def test_mock_store_cannot_replace_managed_scope_or_other_tenant(conflict):
    target = create_dev_application("unused", store_label="north")
    other = create_dev_application("unused", store_label="south")
    config = dict(sessions=target._sessions, repository=target._workbench._repo,
                  connector=target._workbench._connector, threads=None, environment="MOCK",
                  mock_workspace=target._workspace)
    config[conflict] = {
        "threads": ThreadRuntime(lambda: None, lambda *_: False, "MOCK"),
        "traveler_binding": lambda *a, **kw: None,
        "inbound_event": lambda *_: {},
        "repository": other._workbench._repo,
        "connector": other._workbench._connector,
    }[conflict]
    with pytest.raises(ValueError):
        create_application(**config)


def test_create_application_rejects_offline_capability_and_missing_actor_match():
    bad_cap = _merchant(caps=frozenset({"workbench:read", "journeys:offline"}))
    app = create_application(**_prod_config(sessions=SimpleNamespace(resolve=lambda _a: bad_cap)))
    assert call(app, "GET", "/v1/context", token="m")[0] == 403

    other_actor = AuthenticatedContext(
        TENANT, {"actor_kind": "EMPLOYEE", "actor_id": "other"}, "MERCHANT_USER",
        frozenset({"workbench:read"}), session_id=SESSION_ID,
    )
    app2 = create_application(**_prod_config(sessions=SimpleNamespace(resolve=lambda _a: other_actor)))
    assert call(app2, "GET", "/v1/context", token="m")[0] == 403


def test_create_application_unconfigured_routes_return_422_never_404():
    app = create_application(**_prod_config())
    assert call(app, "GET", "/v1/context", token="m")[0] == 200
    for method, path, body in (
        ("GET", "/v1/onboarding", None),
        ("POST", "/v1/onboarding/commands", {"channel": "DIRECT", "action": "RESUME", "expected_revision": 0}),
        ("POST", f"/v1/journeys/{WORK_ID}/inquire", {"requirements": "lodging", "party_size": 2}),
        ("POST", f"/v1/journeys/{WORK_ID}/book", {"requirements": "lodging", "party_size": 2}),
        ("POST", f"/v1/journeys/{WORK_ID}/refund", {"order_id": WORK_ID, "payment_id": WORK_ID}),
        ("GET", "/v1/decisions", None),
        ("POST", f"/v1/bookings/{WORK_ID}/challenge", {}),
        ("POST", f"/v1/bookings/{WORK_ID}/approve", {}),
        ("POST", f"/v1/refunds/{WORK_ID}/challenge", {}),
        ("POST", f"/v1/refunds/{WORK_ID}/decide", {}),
        ("GET", "/v1/metrics", None),
        ("GET", "/v1/support", None),
    ):
        status, payload, _ = call(app, method, path, token="m", body=body)
        assert (status, payload["code"]) == (422, "CAPABILITY_UNAVAILABLE"), (method, path, status, payload)


# ---------------------------------------------------------------------------
# 2. 導入服務唯一建構點與題庫界線
# ---------------------------------------------------------------------------
def test_build_onboarding_runtime_validates_environment_and_dispatcher_binding():
    prod_conn = SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION"))
    mock_conn = SimpleNamespace(account=SimpleNamespace(environment="test"))
    onboard = Onboarding(connectors={"ota": prod_conn})
    assert build_onboarding_runtime(onboard, environment="PRODUCTION") == (onboard, None)

    with pytest.raises(ValueError, match="環境不符"):
        build_onboarding_runtime(Onboarding(connectors={"ota": mock_conn}), environment="PRODUCTION")

    with pytest.raises(ValueError, match="導入需要組織"):
        build_onboarding_runtime(object(), environment="PRODUCTION")

    # 傳入未綁定的 dispatcher 必須拒絕
    with pytest.raises(ValueError, match="尚未綁定"):
        build_onboarding_runtime(onboard, environment="PRODUCTION", source_dispatcher=SimpleNamespace())

    # 綁定一致且具備 question_bank / change_with_question_bank 才能通過
    bank = object()
    dispatcher = SimpleNamespace(index_change_coordinator=bank)
    onboard.question_bank = bank
    onboard.source_dispatcher = dispatcher
    onboard.change_with_question_bank = Mock(return_value={"revision": 2})
    assert build_onboarding_runtime(onboard, environment="PRODUCTION", source_dispatcher=dispatcher) == (onboard, dispatcher)

    with pytest.raises(ValueError, match="同一受管組裝"):
        build_onboarding_runtime(onboard, environment="PRODUCTION", source_dispatcher=SimpleNamespace())


def _fake_store_session(monkeypatch, service_calls):
    conn = Mock()

    def execute(sql, params=()):
        if "SELECT id::text,CASE environment" in sql:
            return SimpleNamespace(fetchone=lambda: (TENANT, "PRODUCTION"))
        if "FROM store_membership" in sql:
            return SimpleNamespace(fetchone=lambda: (1,))
        return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

    conn.execute.side_effect = execute
    command = SimpleNamespace(conn=conn, tenant=TENANT, require=lambda *a: None, bind=lambda *a: SimpleNamespace(resource_id=CASE_ID))

    class FakeSession:
        def __init__(self, conn, *, organization_id, actor_id):
            assert organization_id == ORG and actor_id == ACTOR_ID

        def switch(self, tenant_id):
            assert tenant_id == TENANT
            return "scope"

        def command(self, scope):
            assert scope == "scope"
            return nullcontext(command)

    monkeypatch.setattr("services.application.store.StoreSession", FakeSession)
    return command


@pytest.mark.parametrize("payload", [
    {"channel": "DIRECT", "action": "SOURCE", "expected_revision": 1, "args": {}},
    {"channel": "DIRECT", "action": "SOURCE_REPLAY", "expected_revision": 1, "args": {}},
    {"channel": "DIRECT", "action": "SOURCE_WITHDRAW", "expected_revision": 1, "args": {}},
    {"channel": "DIRECT", "action": "REPLAY_SOURCE", "expected_revision": 1, "args": {}},
    {"channel": "DIRECT", "action": "WITHDRAW_SOURCE", "expected_revision": 1, "args": {}},
    {"channel": "DIRECT", "action": "START", "expected_revision": 0, "args": {"sources": ["s1"]}},
])
def test_onboarding_without_dispatcher_explicitly_rejects_source_commands(monkeypatch, payload):
    _fake_store_session(monkeypatch, [])
    onboard = Onboarding(connectors={})
    onboard.change = Mock(side_effect=AssertionError("must not silently call change"))
    app = create_application(**_prod_config(organization_id=ORG, onboarding=onboard))
    status, problem, _ = call(app, "POST", "/v1/onboarding/commands", token="m", body=payload)
    assert (status, problem["code"]) == (422, "CAPABILITY_UNAVAILABLE")
    onboard.change.assert_not_called()


def test_onboarding_non_source_commands_read_and_write_normally(monkeypatch):
    _fake_store_session(monkeypatch, [])
    onboard = Onboarding(connectors={})
    onboard.resume = Mock(return_value={"revision": 1, "channel": "DIRECT"})
    onboard.change = Mock(return_value={"revision": 2, "channel": "DIRECT"})
    app = create_application(**_prod_config(organization_id=ORG, onboarding=onboard))

    assert call(app, "GET", "/v1/onboarding?channel=DIRECT", token="m")[:2] == (200, {"revision": 1, "channel": "DIRECT"})
    status, result, _ = call(app, "POST", "/v1/onboarding/commands", token="m", body={
        "channel": "DIRECT", "action": "START", "expected_revision": 0, "args": {"services": ["lodging"]},
    })
    assert status == 200 and result == {"revision": 2, "channel": "DIRECT"}
    onboard.change.assert_called_once()


def test_onboarding_with_dispatcher_rejects_synthetic_login_and_calls_coordinator(monkeypatch):
    _fake_store_session(monkeypatch, [])
    bank = object()
    dispatcher = SimpleNamespace(index_change_coordinator=bank)
    onboard = Onboarding(connectors={})
    onboard.question_bank = bank
    onboard.source_dispatcher = dispatcher
    onboard.change_with_question_bank = Mock(return_value={"revision": 3, "dispatched": True})

    # 無 session_id 或含 journeys:offline 的合成登入不可發動受管索引／撤回
    repo = PostgresWorkbenchRepository(lambda: nullcontext(object()), actor_id=ACTOR_ID)
    store = StoreServices(repo, ORG, onboard, None, environment="MOCK", source_dispatcher=dispatcher)
    with pytest.raises(PermissionError):
        store.onboard(_merchant(session_id=None), {"channel": "DIRECT", "action": "SOURCE", "expected_revision": 2, "args": {}})
    with pytest.raises(PermissionError):
        store.onboard(_merchant(caps=frozenset({"workbench:read", "workbench:write", "journeys:offline"})),
                      {"channel": "DIRECT", "action": "SOURCE", "expected_revision": 2, "args": {}})
    onboard.change_with_question_bank.assert_not_called()

    app = create_application(**_prod_config(organization_id=ORG, onboarding=onboard, onboarding_dispatcher=dispatcher))
    status, result, _ = call(app, "POST", "/v1/onboarding/commands", token="m",
                             body={"channel": "DIRECT", "action": "SOURCE", "expected_revision": 2, "args": {}})
    assert status == 200 and result == {"revision": 3, "dispatched": True}
    onboard.change_with_question_bank.assert_called_once()


def test_onboarding_rejects_untrusted_internal_args(monkeypatch):
    _fake_store_session(monkeypatch, [])
    onboard = Onboarding(connectors={})
    app = create_application(**_prod_config(organization_id=ORG, onboarding=onboard))
    for bad_arg in ("organization_id", "question_bank", "source_dispatcher", "authority", "vertical_key"):
        status, problem, _ = call(app, "POST", "/v1/onboarding/commands", token="m", body={
            "channel": "DIRECT", "action": "START", "expected_revision": 0, "args": {bad_arg: "x"},
        })
        assert (status, problem["code"]) == (400, "INVALID_REQUEST")


# ---------------------------------------------------------------------------
# 3. Application.run_worker 五種命令與邊界檢查
# ---------------------------------------------------------------------------
def test_run_worker_routes_all_five_operations_and_validates_args(monkeypatch):
    onboard = Onboarding(connectors={})
    cfg = _prod_config(organization_id=ORG, onboarding=onboard)
    booking = SimpleNamespace(store=None, dispatch=Mock(return_value=2), reconcile_payments=Mock(return_value=1))
    refunds = SimpleNamespace(store=None, consume=Mock(return_value=3))
    app = create_application(**cfg)
    app._booking = booking
    app._refunds = refunds
    app._workbench.run_worker_tick = Mock(return_value={"status": "RUNNING"})
    monkeypatch.setattr(app._store.repository, "short_tx", lambda _t: nullcontext(object()))
    monkeypatch.setattr("services.application.http.require_store_session", lambda *a, **kw: None)
    monkeypatch.setattr("services.application.threads.dispatch",
                        Mock(return_value=(200, {"status": "DELIVERED", "event_id": "e1"})))

    assert app.run_worker("Bearer m", "turn", thread_id=THREAD_ID, session_id=SESSION_ID) == {
        "status": "DELIVERED", "event_id": "e1",
    }
    assert app.run_worker("Bearer m", "publication", work_id=WORK_ID) == {"status": "RUNNING"}
    assert app.run_worker("Bearer m", "booking") == 2
    assert app.run_worker("Bearer m", "payment-lookup") == 1
    assert app.run_worker("Bearer m", "refund") == 3

    # 未知操作、錯配參數、無 session_id 都要拒絕
    with pytest.raises(ValueError, match="不支援"):
        app.run_worker("Bearer m", "unknown")
    with pytest.raises(ValueError, match="識別"):
        app.run_worker("Bearer m", "booking", work_id=WORK_ID)
    with pytest.raises(ValueError, match="識別"):
        app.run_worker("Bearer m", "turn", thread_id=THREAD_ID)

    # 未組裝受管服務回 422
    bare = create_application(**_prod_config())
    with pytest.raises(_HttpError) as exc:
        bare.run_worker("Bearer m", "booking")
    assert (exc.value.status, exc.value.code) == (422, "CAPABILITY_UNAVAILABLE")

    # 缺少 session_id 拒絕非 turn 背景操作
    no_sid = _merchant(session_id=None)
    app._sessions = SimpleNamespace(resolve=lambda _a: no_sid)
    with pytest.raises(PermissionError):
        app.run_worker("Bearer m", "refund")


# ---------------------------------------------------------------------------
# 4. decisions.pending: 逐筆授權、來源損壞、渠道暫停 (3c538a64) 與保留 503/422
# ---------------------------------------------------------------------------
def test_decisions_pending_counts_paused_and_unavailable_separately_and_hides_unauthorized(monkeypatch):
    expires = datetime(2099, 12, 20, tzinfo=timezone.utc)
    conn = SimpleNamespace(execute=lambda *a, **kw: SimpleNamespace(fetchall=lambda: [("MANAGER",)]))
    repo = SimpleNamespace(short_tx=lambda _t: nullcontext(conn))

    def auth_booking(_c, _ctx, work, _action):
        if work == "hidden-work":
            raise PermissionError

    booking = SimpleNamespace(
        store=None, repository=repo, environment="PRODUCTION", authorize=auth_booking,
        pending_decisions=lambda _c, _t: [
            ("d-hidden", expires, "hidden-work"),
            ("d-paused", expires, "paused-work"),
            ("d-broken", expires, "broken-work"),
            ("d-ok", expires, "ok-work"),
        ],
    )
    refunds = SimpleNamespace(
        store=None, repository=repo, threads=SimpleNamespace(environment="PRODUCTION"),
        authorize=lambda *a: None, pending_decisions=lambda _c, _t: [],
    )

    class FakeBookingAuthority:
        def __init__(self, _conn, _booking, _ctx, work, merchant_review=False):
            if work == "paused-work":
                raise _HttpError(422, "CAPABILITY_UNAVAILABLE", "渠道暫停")
            if work == "broken-work":
                raise ValueError("corrupted quote")
            self.confirmed = {"merchant_decision": "d-ok"}
            self.target = {
                "quote": {
                    "kind": "lodging", "party_size": 2, "unit_price_minor_units": "1000",
                    "total_amount_minor_units": "2000", "currency": "TWD",
                    "price_source": {"observed_at": "2026-12-20T00:00:00Z"},
                    "inventory_source": {"observed_at": "2026-12-20T00:00:00Z"},
                    "terms": {},
                },
                "required_consent_refs": [{"id": "c-1"}],
            }
            self.repo = SimpleNamespace(get_decision_latest=lambda _t, _d: {"status": "PENDING"})

        def bound(self, _d):
            return True

        def consented(self):
            return True

    monkeypatch.setattr("services.application.http.require_store_session", lambda *a, **kw: None)
    monkeypatch.setattr("services.application.booking.BookingAuthority", FakeBookingAuthority)
    result = decisions.pending(_merchant(), booking, refunds)
    assert result["view_state"] == "READY"
    assert [item["id"] for item in result["items"]] == ["ok-work"]
    assert result["paused"] == 1 and result["unavailable"] == 1


@pytest.mark.parametrize("status,code", [(422, "INVALID_REQUEST"), (503, "CAPABILITY_UNAVAILABLE")])
def test_decisions_pending_does_not_swallow_other_http_errors(monkeypatch, status, code):
    expires = datetime(2099, 12, 20, tzinfo=timezone.utc)
    conn = SimpleNamespace(execute=lambda *a, **kw: SimpleNamespace(fetchall=lambda: [("MANAGER",)]))
    repo = SimpleNamespace(short_tx=lambda _t: nullcontext(conn))
    booking = SimpleNamespace(
        store=None, repository=repo, environment="PRODUCTION", authorize=lambda *a: None,
        pending_decisions=lambda _c, _t: [("d-err", expires, "err-work")],
    )

    class FailingAuthority:
        def __init__(self, *a, **kw):
            raise _HttpError(status, code, "other failure")

    monkeypatch.setattr("services.application.http.require_store_session", lambda *a, **kw: None)
    monkeypatch.setattr("services.application.booking.BookingAuthority", FailingAuthority)
    with pytest.raises(_HttpError) as exc:
        decisions.pending(_merchant(), booking, None)
    assert (exc.value.status, exc.value.code) == (status, code)


# ---------------------------------------------------------------------------
# 5. 共用工作台靜態資產
# ---------------------------------------------------------------------------
def test_workbench_assets_serves_client_files_and_redirects_root():
    client_dir = Path(__file__).resolve().parents[3] / "clients/full_v1"
    assets = workbench_assets(client_dir)

    def fetch(method, path):
        captured = {}
        body = b"".join(assets({"REQUEST_METHOD": method, "PATH_INFO": path},
                               lambda s, h: captured.update(status=s, headers=dict(h))))
        return int(captured["status"].split()[0]), body, captured["headers"]

    status, _, headers = fetch("GET", "/")
    assert status == 302 and headers["Location"] == "/thread-workbench.html"
    status, body, headers = fetch("GET", "/thread-workbench.html")
    assert status == 200 and body == (client_dir / "thread-workbench.html").read_bytes()
    assert fetch("GET", "/../AGENTS.md")[0] == 404
    assert fetch("POST", "/thread-workbench.html")[0] == 404
