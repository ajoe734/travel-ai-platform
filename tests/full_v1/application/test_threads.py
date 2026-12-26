"""共用對話的 WSGI 權限與失效邊界。"""
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import pytest
from psycopg import OperationalError

from connectors.messaging.text import EnvelopeValidationError, ScopeMismatchError
from services.application.http import Application, InvalidApplicationRequest, StaticSessionResolver
from services.application.threads import ThreadRuntime

from tests.full_v1.application.test_http_entrypoint import app, call

THREAD = "00000000-0000-4000-8000-000000000001"
PATH = f"/v1/threads/{THREAD}/"
UNTIL = "2099-01-01T08:00:00+08:00"


@pytest.mark.parametrize("token,status", [(None, 401), ("partner", 403), ("traveler", 403), ("merchant", 422)])
def test_thread_requires_current_session_and_configured_runtime(token, status):
    assert call(app(), "GET", PATH + "timeline", token=token)[0] == status


def test_authority_denial_and_transport_outage_are_distinct():

    for failure, expected in [(PermissionError(), 403), (TimeoutError(), 503)]:
        def connect():
            raise failure

        target = Application(sessions=app()._sessions, workbench=None,
                             threads=ThreadRuntime(connect, lambda *_: True, "MOCK"))
        assert call(target, "GET", PATH + "timeline")[0] == expected


def test_production_requires_managed_login_and_provider():
    from services.application.threads import create_application
    from services.application.http import _HttpError
    from services.workbench.repository import PostgresWorkbenchRepository

    runtime = ThreadRuntime(lambda: None, lambda *_: True, "PRODUCTION", provider_allowed=lambda *_: False)
    sessions = SimpleNamespace(resolve=lambda token: None)
    config = dict(sessions=sessions, repository=PostgresWorkbenchRepository(lambda: None, actor_id=THREAD),
                  connector=SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION")), threads=runtime)
    assert call(create_application(**config), "GET", PATH + "timeline")[0] == 401
    user = app()._sessions.resolve("Bearer merchant")
    sessions.resolve = lambda token: user
    assert call(create_application(**config), "GET", "/v1/context")[0] == 403
    sessions.resolve = lambda token: replace(user, actor=dict(user.actor, actor_id=THREAD))
    assert call(create_application(**config), "GET", "/v1/context")[0] == 200
    for invalid in [dict(sessions=StaticSessionResolver({})), dict(threads=replace(runtime, environment="MOCK")),
                    dict(threads=replace(runtime, provider_allowed=None)), dict(connector=None),
                    dict(connector=SimpleNamespace(account=SimpleNamespace(environment="sandbox")))]:
        with pytest.raises(ValueError):
            create_application(**(config | invalid))
    with pytest.raises(_HttpError) as denied:
        runtime.require_provider(None, None, "turn", object())
    assert denied.value.status == 422


@pytest.mark.parametrize("action,body", [
    ("claim", {"expected_epoch": True}), ("claim", {"expected_epoch": 1, "connected": True}),
    ("turn", {"session_id": THREAD, "confirmed": True}), ("transfer", {"session_id": THREAD, "destination": "other"}),
    ("reply", {"expected_epoch": 1, "causation_id": THREAD, "text": "ok", "actor": "other"}),
    ("expire", {"expected_epoch": 1}), ("expire", {"expected_epoch": 0, "suspended_until": UNTIL}),
    ("expire", {"expected_epoch": 1, "suspended_until": UNTIL, "actor": "other"}),
    ("expire", {"expected_epoch": 1, "suspended_until": UNTIL, "tenant_id": "other"}),
    ("expire", {"expected_epoch": 1, "suspended_until": UNTIL, "attempt_id": THREAD}),
    ("expire", {"expected_epoch": 1, "suspended_until": 1}), ("expire", {"expected_epoch": 1, "suspended_until": " "}),
    ("expire", {"expected_epoch": 1, "suspended_until": "2099-01-01T00:00:00"}),
    ("expire", {"expected_epoch": 1, "suspended_until": "2099-01-01"}),
    ("expire", {"expected_epoch": 1, "suspended_until": "2099-02-30T00:00:00Z"}),
    ("expire", {"expected_epoch": 1, "suspended_until": "9999-12-31T23:59:59-08:00"}),
    ("close", {}), ("close", {"expected_epoch": "1"}), ("close", {"expected_epoch": 1, "suspended_until": UNTIL}),
    ("close", {"expected_epoch": 1, "actor": "other"}),
])
def test_commands_never_accept_authority_fields(action, body):
    target = Application(sessions=app()._sessions, workbench=None, threads=object())
    assert call(target, "POST", PATH + action, body=body, headers={"HTTP_IDEMPOTENCY_KEY": THREAD})[0] == 400


@pytest.mark.parametrize("failure,status,code", [
    (InvalidApplicationRequest("此渠道不接受額外時間戳記"), 400, "INVALID_REQUEST"),
    (EnvelopeValidationError("private"), 400, "INVALID_REQUEST"),
    (ScopeMismatchError("private"), 403, "SCOPE_DENIED"),
    (ValueError("private"), 409, "THREAD_CONFLICT"),
])
def test_inbound_error_mapping(failure, status, code):
    def receive(*args, **kwargs):
        raise failure

    target = Application(sessions=app()._sessions, workbench=None, threads=SimpleNamespace(receive=receive))
    actual, problem, _ = call(target, "POST", PATH + "inbound",
                              body=dict(provider="LINE", payload="{}", signature="signed", timestamp="1"))
    assert (actual, problem["code"]) == (status, code)
    assert "private" not in problem["detail"]


TRACE = f"/v1/journeys/{THREAD}/trace"


@pytest.mark.parametrize("failure", [ConnectionError, TimeoutError, OperationalError])
def test_work_trace_outage(failure):
    def connect():
        raise failure("private")

    target = Application(sessions=app()._sessions, workbench=None,
                         threads=ThreadRuntime(connect, lambda *_: True, "MOCK"))
    status, problem, _ = call(target, "GET", TRACE)
    assert (status, problem["code"]) == (503, "CHANNEL_UNAVAILABLE")
    assert "private" not in problem["detail"]


def test_work_trace_rejects_non_employee_before_connect():
    user = app()._sessions.resolve("Bearer merchant")
    agent = replace(user, actor=dict(user.actor, actor_kind="AI_AGENT"))
    target = Application(sessions=StaticSessionResolver({"merchant": agent}), workbench=None,
                         threads=ThreadRuntime(lambda: pytest.fail("unexpected connection"), lambda *_: True, "MOCK"))
    assert call(target, "GET", TRACE)[0] == 403


def test_turn_rechecks_authority_before_secondary_read(monkeypatch):
    from services.application import threads

    primary, secondary = object(), object()
    user = app()._sessions.resolve("Bearer merchant")
    monkeypatch.setattr(threads.full_v1, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(threads.repository, "scope", lambda conn: (user.tenant_id, "MOCK"))

    def run_turn(*, transaction, read):
        read(secondary)
        pytest.fail("revoked turn continued")

    def authorize(conn, context, resource, action):
        assert (context, resource, action) == (user, THREAD, "turn")
        return conn is primary

    monkeypatch.setattr(threads.agent, "run_turn", run_turn)
    runtime = ThreadRuntime(lambda: nullcontext(primary), authorize, "MOCK",
                            turns=lambda *_: dict(read=lambda conn: pytest.fail("read after revocation")))
    target = Application(sessions=app()._sessions, workbench=None, threads=runtime)
    assert call(target, "POST", PATH + "turn", body=dict(session_id=THREAD))[0] == 403


@pytest.mark.parametrize("action,body", [
    ("expire", dict(expected_epoch=4, suspended_until=UNTIL)), ("close", dict(expected_epoch=4))])
def test_suspension_commands_use_locked_attempt_and_login_actor(monkeypatch, action, body):
    """只替代 PG 讀寫，核對授權動作名稱、事件內容與關閉的狀態限制。"""
    from services.application import threads

    user = app()._sessions.resolve("Bearer merchant")
    thread, attempt = (dict(tenant_id=user.tenant_id, id=str(i)) for i in ("thread", "attempt"))
    lease = dict(state="SUSPENDED", handoff_attempt=attempt)
    allowed, asked, events = set(), [], []

    def authorize(conn, context, resource, name):
        asked.append((context, resource, name))
        return name in allowed

    def locked(conn, thread_id, *, required):
        assert allowed and required and thread_id == THREAD
        return lease

    def record(conn, event, *, read_evidence):
        assert read_evidence is None
        events.append(event)
        return dict(state="SUSPENDED" if event.kind == "EXPIRE" else "CLOSED", owner_epoch=5)

    monkeypatch.setattr(threads.full_v1, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(threads.repository, "scope", lambda conn: (user.tenant_id, "MOCK"))
    monkeypatch.setattr(threads.ownership, "locked_lease", locked)
    monkeypatch.setattr(threads.ownership, "apply_thread_event", record)
    monkeypatch.setattr(threads.text, "load_text_thread_state", lambda conn, *, thread_id: dict(
        thread=thread, sessions=[object()]))
    target = Application(sessions=app()._sessions, workbench=None,
                         threads=ThreadRuntime(lambda: nullcontext(object()), authorize, "MOCK"))

    def send(key=THREAD):
        return call(target, "POST", PATH + action, body=body,
                    headers={} if key is None else {"HTTP_IDEMPOTENCY_KEY": key})[:2]

    assert send(None)[0] == send("not-a-uuid")[0] == 400 and asked == []
    # 其他動作的授權不能沿用，兩個新動作也不能互相代替。
    for others in (set(), {"claim", "release", "reply"}, {"expire", "close"} - {action}):
        allowed.clear()
        allowed.update(others)
        assert send()[0] == 403
    assert asked == [(user, THREAD, action)] * 3 and events == []

    allowed.add(action)
    assert send() == (200, dict(state="SUSPENDED" if action == "expire" else "CLOSED", owner_epoch=5))
    event, = events
    assert (event.kind, event.event_id, event.thread, event.expected_epoch, event.attempt) == (
        action.upper(), THREAD, thread, 4, attempt)
    assert event.actor == dict(tenant_id=user.tenant_id, id=user.actor["actor_id"])
    assert event.suspended_until == ("2099-01-01T00:00:00+00:00" if action == "expire" else None)

    if action == "close":
        for state in ("AI_ACTIVE", "HUMAN_REQUESTED", "HUMAN_QUEUED", "HUMAN_ACTIVE", "AI_RESUME_PENDING", "CLOSED"):
            lease["state"] = state
            assert send()[0] == 409
        assert len(events) == 1


@pytest.mark.parametrize("key", [None, "", "not-a-uuid", "7C9E6679-7425-40DE-944B-E07FC1F90AE7",
                                 "7c9e6679742540de944be07fc1f90ae7"])
def test_transfer_requires_a_standard_key_before_any_connection(key):
    target = Application(sessions=app()._sessions, workbench=None, threads=ThreadRuntime(
        lambda: pytest.fail("unexpected connection"), lambda *_: True, "MOCK"))
    status, problem, _ = call(target, "POST", PATH + "transfer", body=dict(session_id=THREAD),
                              headers={} if key is None else {"HTTP_IDEMPOTENCY_KEY": key})
    assert (status, problem["code"]) == (400, "INVALID_REQUEST")


@pytest.mark.parametrize("accepted", [True, False])
def test_transfer_uses_its_key_without_a_lease_or_a_second_connection(monkeypatch, accepted):
    """只替代 PG 讀寫。鍵原樣交給 Gateway 並作為 attempt_id，受理後不再另開連線。"""
    from services.application import threads

    user = app()._sessions.resolve("Bearer merchant")
    key, session = "7c9e6679-7425-40de-944b-e07fc1f90ae7", "7c9e6679-7425-40de-944b-000000000033"
    history = dict(thread=dict(tenant_id=user.tenant_id, id=THREAD), conversations=[dict(
        conversation=dict(id="room"), channel_type="VOICE")], sessions=[dict(
            session=dict(id=session), conversation=dict(id="room"), status="ACTIVE", case=dict(id="case"),
            provider_session_ref="call")])
    connections, requests = [], []

    def connect():
        connections.append(1)
        return nullcontext(object())

    def locked(conn, thread_id, *, required):
        assert not required, "沒有租約的 Thread 也可以轉接"

    def request_transfer(*args, attempt_id):
        requests.append((*args, attempt_id))
        return SimpleNamespace(transfer_id="tr_remote") if accepted else None

    monkeypatch.setattr(threads.full_v1, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(threads.repository, "scope", lambda conn: (user.tenant_id, "MOCK"))
    monkeypatch.setattr(threads.ownership, "locked_lease", locked)
    monkeypatch.setattr(threads.text, "load_text_thread_state", lambda conn, *, thread_id: history)
    route = SimpleNamespace(session_id=session, tier=None, binding=SimpleNamespace(
        thread_id=THREAD, conversation_id="room", case_id="case"))
    gateway = SimpleNamespace(_current=lambda *_: (route, None), request_transfer=request_transfer)
    target = Application(sessions=app()._sessions, workbench=None, threads=ThreadRuntime(
        connect, lambda *_: True, "MOCK", voice=lambda *_: (gateway, "desk")))
    status, result, _ = call(target, "POST", PATH + "transfer", body=dict(session_id=session),
                             headers={"HTTP_IDEMPOTENCY_KEY": key})
    assert (status, result) == (200, dict(state="REQUESTED", transfer_id="tr_remote", attempt_id=key) if accepted
                                else dict(state="FAILED", attempt_id=key))
    assert requests == [(user.tenant_id, "call", "desk", key)] and connections == [1]


@pytest.mark.parametrize("state,owner,expected_epoch,proof,status", [
    ("HUMAN_QUEUED", "ai", 4, dict(expected_epoch=4), 200),
    # 沒有認領、別人的認領或前一個 epoch 的認領：沒有接手的依據，不是衝突。
    ("HUMAN_QUEUED", "ai", 4, None, 403),
    ("HUMAN_QUEUED", "ai", 4, dict(expected_epoch=4, actor="other"), 403),
    ("HUMAN_ACTIVE", "me", 4, dict(expected_epoch=3), 403),
    # 認領證據有效，但本人或其他人已接手、已交還：狀態衝突。
    ("HUMAN_ACTIVE", "me", 4, dict(expected_epoch=4), 409),
    ("HUMAN_ACTIVE", "other", 4, dict(expected_epoch=4), 409),
    ("AI_RESUME_PENDING", "me", 4, dict(expected_epoch=4), 409),
    # epoch 過期先於證據判定，因此停在舊畫面的重複接手一律是衝突，不會登出。
    ("HUMAN_ACTIVE", "me", 3, dict(expected_epoch=3), 409),
    ("HUMAN_ACTIVE", "other", 3, None, 409),
])
def test_claim_separates_missing_authority_from_lease_conflicts(monkeypatch, state, owner, expected_epoch, proof, status):
    """只替代 PG 讀寫與收件匣。事件判定、證據核對與錯誤對應都是正式程式。"""
    from db.repository import outbox_inbox_repository
    from db.repository.full_v1 import thread_scope
    from services.application import threads

    user = app()._sessions.resolve("Bearer merchant")

    def ref(n):
        return dict(tenant_id=user.tenant_id, id=f"00000000-0000-4000-8000-{n:012}")

    people = dict(me=dict(tenant_id=user.tenant_id, id=user.actor["actor_id"]), other=ref(8), ai=ref(9))
    thread, attempt, accepted, connected = (dict(tenant_id=user.tenant_id, id=THREAD), ref(2), ref(3), ref(4))
    held = state in ("HUMAN_ACTIVE", "AI_RESUME_PENDING")
    lease = dict(schema_version="1.1", tenant_id=user.tenant_id, thread=thread, owner=people[owner], owner_epoch=4,
                 expires_at=UNTIL, state=state, handoff_attempt=attempt, accepted_evidence=accepted if held else None,
                 connected_evidence=connected if held else None)
    written = []

    def claims(conn, context, event):
        record = proof and dict(thread=thread, attempt=attempt, accepted=accepted, connected=connected, outcome="CLAIMED",
                                expected_epoch=proof["expected_epoch"], actor=people[proof.get("actor", "me")])
        return "INBOX", accepted, connected, lambda source, key: record

    monkeypatch.setattr(threads.full_v1, "store_transaction", lambda *a, **kw: nullcontext())
    monkeypatch.setattr(threads.repository, "scope", lambda conn: (user.tenant_id, "MOCK"))
    monkeypatch.setattr(threads.ownership, "locked_lease", lambda conn, thread_id, **kw: dict(lease))
    monkeypatch.setattr(threads.ownership, "database_now", lambda conn: "2026-12-26T00:00:00+00:00")
    monkeypatch.setattr(threads.text, "load_text_thread_state", lambda conn, *, thread_id: dict(
        thread=thread, sessions=[object()]))
    monkeypatch.setattr(thread_scope, "append_lease", lambda conn, result, **kw: written.append(result["state"]))
    monkeypatch.setattr(outbox_inbox_repository, "append_next_outbox_event", lambda conn, **kw: written.append(kw["event_type"]))
    conn = SimpleNamespace(execute=lambda *a: SimpleNamespace(fetchone=lambda: None))
    target = Application(sessions=app()._sessions, workbench=None, threads=ThreadRuntime(
        lambda: nullcontext(conn), lambda *_: True, "MOCK", claims=claims))
    actual, result, _ = call(target, "POST", PATH + "claim", body=dict(expected_epoch=expected_epoch),
                             headers={"HTTP_IDEMPOTENCY_KEY": THREAD})
    assert actual == status, result
    if status == 200:
        assert result == dict(state="HUMAN_ACTIVE", owner_epoch=5)
        assert written == ["HUMAN_ACTIVE", "Thread.LeaseEvent"]
    else:
        assert result["code"] == {403: "SCOPE_DENIED", 409: "THREAD_CONFLICT"}[status] and written == []
