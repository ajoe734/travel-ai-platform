"""UI-01。正式 WSGI 及 StoreSession，登入目錄和 PostgreSQL 皆為記憶體替身。"""
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.application.http import InvalidApplicationRequest, _HttpError
from services.application.threads import create_application
from services.organization.context import StoreSession
from tests.full_v1.application.test_http_entrypoint import ACTOR, NOW, TENANT, app, call, managed_store
from tests.full_v1.application.test_merchant_settings import MEMBER, login, merchant as merchant
from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult

__all__ = ("managed_store",)

PATH = "/v1/context"
OTHER = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
HIDDEN = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"


def test_external_login_has_no_store_command_or_identity_inputs():
    target = app()
    for token in ("merchant", "traveler", "partner"):
        status, view, _ = call(target, "GET", PATH, token=token)
        assert status == 200 and "store_choices" not in view and "store_snapshot" not in view
        expected = 422 if token == "merchant" else 403
        assert call(target, "POST", PATH, token=token, body={"selection_id": uuid4().hex})[0] == expected
    assert call(target, "GET", PATH + "?selection_id=forged")[0] == 400
    assert call(target, "GET", PATH, body={"session_id": "claimed"})[0] == 400


@pytest.fixture
def stores(managed_store, monkeypatch):
    from services.application.store_selection import StoreSelection

    config, db, users = managed_store
    session = StoreSession(db, organization_id=config["organization_id"], actor_id=ACTOR["actor_id"])
    staff = users["Bearer merchant"]
    state = SimpleNamespace(config=config, users=users, db=db, session=session, time=0, selected=[],
                            roles={TENANT: "MANAGER", OTHER: "OPERATOR", HIDDEN: "MANAGER"},
                            names={TENANT: "海行旅行社", OTHER: "山海旅宿", HIDDEN: "他組織門市"},
                            environments={TENANT: "PRODUCTION", OTHER: "PRODUCTION"})
    execute = db.execute

    def query(sql, params=()):
        if "SELECT organization_id FROM tenant" in sql:
            db.tenant, = params
            if db.tenant not in state.roles:
                return _FakeResult()
            return _FakeResult((HIDDEN if db.tenant == HIDDEN else session.org,))
        if "SELECT m.store_role" in sql:
            allowed = params == (session.org, db.tenant, session.actor) and db.tenant != HIDDEN
            return _FakeResult((state.roles[db.tenant], NOW, "login") if allowed else None)
        if "SELECT 1 FROM store_membership" in sql:
            tenant, actor, role = params
            assert (tenant, actor) == (db.tenant, session.actor)
            return _FakeResult((1,) if state.roles.get(tenant) in role else None)
        if "SELECT id::text,CASE environment" in sql:
            return _FakeResult((db.tenant, state.environments[db.tenant]))
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)

    def sign_in():
        current = users["Bearer merchant"] = replace(staff, session_id=str(uuid4()))
        state.directory = StoreSelection(current, session, session.switch(TENANT),
            directory=lambda context: state.names, clock=lambda: state.time)

    def select_store(context, selection_id):
        scope = state.directory.select_store(context, selection_id)
        state.selected.append(scope)
        caps = {"workbench:read"} if scope.principal.tenant_id == OTHER else staff.capabilities
        users["Bearer merchant"] = replace(context, tenant_id=scope.principal.tenant_id, capabilities=frozenset(caps))
        return scope

    state.sign_in = sign_in
    sign_in()
    login = state.login = config["sessions"]
    login.selected_store = lambda context: state.directory.selected_store(context)
    login.store_choices = lambda context: state.directory.store_choices(context)
    login.select_store = select_store
    state.target = create_application(**config)
    return state


def context(target):
    status, view, headers = call(target, "GET", PATH)
    assert status == 200 and headers["Cache-Control"] == "private, no-store", view
    return view


def snapshot(view):
    return {"HTTP_X_STORE_SNAPSHOT": view["store_snapshot"]}


@pytest.mark.parametrize("operation, fields", [
    ("booking", {}), ("refund", {}), ("payment-lookup", {}),
    ("publication", {"work_id": "work"}), ("turn", {"thread_id": "thread", "session_id": "channel"}),
])
def test_worker_rechecks_the_login_and_original_store_even_when_switching_back(stores, operation, fields):
    target = stores.target
    before = context(target)

    def wake(token="Bearer merchant", **kwargs):
        return target.run_worker(token, operation, **fields, **kwargs)

    with pytest.raises(PermissionError):
        wake()
    status, second = choose(target, before)
    assert status == 200
    with pytest.raises(PermissionError):
        wake(store_snapshot=before["store_snapshot"])
    with pytest.raises(_HttpError) as err:
        wake(store_snapshot=second["store_snapshot"])
    assert err.value.code == "SCOPE_DENIED"
    assert choose(target, second)[0] == 200
    with pytest.raises(PermissionError):
        wake(store_snapshot=before["store_snapshot"])
    latest = context(target)
    del stores.users["Bearer merchant"]
    with pytest.raises(_HttpError) as err:
        wake(store_snapshot=latest["store_snapshot"])
    assert err.value.code == "SESSION_INVALID"


@pytest.mark.parametrize("operation, fields", [
    ("turn", {}), ("publication", {"work_id": ""}), ("publication", {"work_id": "bad-id"}),
    ("refund", {"work_id": "work"}),
    ("booking", {"session_id": "channel"}), ("payment-lookup", {"thread_id": "thread"}),
    ("turn", {"thread_id": "thread", "session_id": "channel", "work_id": "work"}), ("other", {}),
])
def test_worker_only_accepts_its_own_identifiers(stores, operation, fields):
    current = context(stores.target)
    with pytest.raises(InvalidApplicationRequest):
        stores.target.run_worker("Bearer merchant", operation, store_snapshot=current["store_snapshot"], **fields)


@pytest.mark.parametrize("operation", ["booking", "payment-lookup", "refund"])
def test_worker_never_falls_back_to_mock_or_a_different_operation(stores, operation):
    current = context(stores.target)
    with pytest.raises(_HttpError) as err:
        stores.target.run_worker("Bearer merchant", operation, store_snapshot=current["store_snapshot"])
    assert err.value.code == "CAPABILITY_UNAVAILABLE"


def test_turn_and_http_use_the_same_authenticated_thread(stores, monkeypatch):
    target = stores.target
    current = context(target)
    thread, channel = str(uuid4()), str(uuid4())
    calls = []

    def turn(runtime, user, thread_id, session_id):
        assert runtime is stores.config["threads"] and user is stores.users["Bearer merchant"]
        calls.append((thread_id, session_id))
        return {"status": "UNKNOWN"}

    monkeypatch.setattr(type(stores.config["threads"]), "run_turn", turn)
    response = target.run_worker("Bearer merchant", "turn", thread_id=thread, session_id=channel,
                                 store_snapshot=current["store_snapshot"])
    assert response == {"status": "UNKNOWN"}
    assert call(target, "POST", f"/v1/threads/{thread}/turn", headers=snapshot(current),
                body={"session_id": channel})[:2] == (200, response)
    assert calls == [(thread, channel), (thread, channel)]
    with pytest.raises(InvalidApplicationRequest):
        target.run_worker("Bearer merchant", "turn", thread_id=thread, session_id="bad-id",
                          store_snapshot=current["store_snapshot"])
    assert len(calls) == 2


def choose(target, view, **extra):
    option, = view["store_choices"]
    return call(target, "POST", PATH, headers=snapshot(view),
                body={"selection_id": option["selection_id"], **extra})[:2]


def test_selection_rebinds_the_same_login_and_refreshes_authority(stores):
    target = stores.target
    before = context(target)
    option, = before["store_choices"]
    assert before["store_label"] == "海行旅行社"
    assert set(option) == {"tenant_id", "label", "selection_id"}
    assert option["tenant_id"] == OTHER and option["label"] == "山海旅宿"
    assert len(option["selection_id"]) == 32 and option["selection_id"] != OTHER
    assert {"onboarding", "settings"} <= set(before["available_views"])
    assert HIDDEN not in str(before) and "他組織門市" not in str(before)
    assert stores.users["Bearer merchant"].session_id not in str(before)
    original = stores.directory.scope
    status, after = choose(target, before)
    assert status == 200 and after["tenant_id"] == OTHER and after["store_label"] == "山海旅宿"
    assert after["actor_id"] == before["actor_id"] and after["login_ref"] == before["login_ref"]
    assert after["store_snapshot"] != before["store_snapshot"]
    assert after["available_views"] == ["support", "connection"] and after["capabilities"] == ["workbench:read"]
    assert context(target) == after
    assert stores.selected == [stores.directory.scope] and stores.directory.scope.revision != original.revision
    with pytest.raises(PermissionError), stores.session.command(original):
        pass
    assert choose(target, before)[0] == 403
    status, restored = choose(target, after)
    assert status == 200 and restored["tenant_id"] == TENANT
    assert restored["store_snapshot"] not in {after["store_snapshot"], before["store_snapshot"]}
    assert choose(target, restored, selection_id=option["selection_id"])[0] == 409
    assert len(stores.selected) == 2


def test_selection_accepts_only_the_menu_identifier_and_original_snapshot(stores):
    target = stores.target
    before = context(target)
    key = before["store_choices"][0]["selection_id"]
    for field in ("tenant_id", "role", "actor_id", "session_id", "authorization", "credentials", "scope",
                  "store_snapshot", "login_ref", "org_id", "label", "capabilities"):
        assert choose(target, before, **{field: "claimed"})[0] == 400
    for value in (None, 1, {}, [], "", OTHER, "1" * 33, " " + key):
        assert choose(target, before, selection_id=value)[0] == 400
    for headers in (None, {"HTTP_X_STORE_SNAPSHOT": "forged"}):
        assert call(target, "POST", PATH, body={"selection_id": key}, headers=headers)[0] == 403
    assert call(target, "POST", PATH + "?label=other", body={"selection_id": key}, headers=snapshot(before))[0] == 400
    assert choose(target, before, selection_id=uuid4().hex)[0] == 409
    assert stores.selected == [] and context(target) == before


@pytest.mark.parametrize("reason", ["expired", "unlisted", "revoked", "renamed", "environment"])
def test_stale_choices_do_not_change_the_selected_store(stores, reason):
    target = stores.target
    before = context(target)
    if reason == "expired":
        stores.time = 120
    elif reason == "unlisted":
        del stores.names[OTHER]
    elif reason == "renamed":
        stores.names[OTHER] = "更名後的店家"
    elif reason == "revoked":
        del stores.roles[OTHER]
    else:
        stores.environments[OTHER] = "MOCK"
    status, problem = choose(target, before)
    assert status == 409 and problem["code"] == "VERSION_CONFLICT"
    assert OTHER not in str(problem) and not stores.selected
    after = context(target)
    assert after["store_snapshot"] == before["store_snapshot"] and after["tenant_id"] == TENANT
    assert before["store_choices"][0]["selection_id"] not in str(after)
    if reason in {"unlisted", "revoked", "environment"}:
        assert after["store_choices"] == [] and OTHER not in str(after)


@pytest.mark.parametrize("change", ["actor", "session", "wrong_store", "new_scope", "revoked", "expired", "no_read"])
def test_switch_requires_authoritative_readback_on_the_same_login(stores, change):
    before = context(stores.target)
    select = stores.login.select_store

    def inconsistent(context, key):
        scope = select(context, key)
        merchant = stores.users["Bearer merchant"]
        if change == "new_scope":
            return replace(scope, revision=scope.revision + 1)
        if change == "revoked":
            del stores.roles[OTHER]
        else:
            values = {"actor": {"actor": dict(ACTOR, actor_id=HIDDEN)},
                      "session": {"session_id": str(uuid4())},
                      "wrong_store": {"tenant_id": TENANT},
                      "expired": {"expires_at": "2000-01-01T00:00:00Z"},
                      "no_read": {"capabilities": frozenset()}}
            stores.users["Bearer merchant"] = replace(merchant, **values[change])
        return scope

    stores.login.select_store = inconsistent
    target = create_application(**stores.config)
    status, problem = choose(target, before)
    assert status == (401 if change == "expired" else 403)
    assert OTHER not in str(problem) and "available_views" not in problem


def test_original_login_must_still_own_the_scope_and_membership(stores):
    before = context(stores.target)
    staff = stores.users["Bearer merchant"]
    for changes in ({"session_id": str(uuid4())}, {"actor": dict(ACTOR, actor_kind="CUSTOMER")},
                    {"tenant_id": OTHER}, {"capabilities": frozenset()}):
        stores.users["Bearer merchant"] = replace(staff, **changes)
        assert choose(stores.target, before)[0] == 403
        assert call(stores.target, "GET", PATH)[0] == 403
    stores.users["Bearer merchant"] = staff
    stores.roles[TENANT] = "VIEWER"
    assert choose(stores.target, before)[0] == 403
    assert not stores.selected


def test_snapshot_required_before_reads_and_writes_including_switch_back(stores):
    target = stores.target
    original = context(target)
    start = {"action": "START", "channel": "DIRECT", "expected_revision": 0,
             "args": {"services": ["dive"], "description": "開放水域潛水體驗"}}

    def check(headers, status):
        assert call(target, "GET", "/v1/onboarding", headers=headers)[0] == status
        assert call(target, "POST", "/v1/onboarding/commands", headers=headers, body=start)[0] == status

    check(None, 403)
    check({"HTTP_X_STORE_SNAPSHOT": uuid4().hex}, 403)
    _, other = choose(target, original)
    check(snapshot(original), 403)
    _, current = choose(target, other)
    check(snapshot(original), 403)
    check(snapshot(other), 403)
    assert not stores.db.revisions
    check(snapshot(current), 200)
    assert len(stores.db.revisions) == 1
    del stores.roles[TENANT]
    check(snapshot(current), 403)
    assert len(stores.db.revisions) == 1


@pytest.mark.parametrize("part", ["store_choices", "select_store", "selected_store"])
def test_incomplete_directory_does_not_enable_selection(stores, part):
    setattr(stores.login, part, None)
    with pytest.raises(ValueError, match="選店"):
        create_application(**stores.config)


def test_timeout_after_login_changed_never_replays_selection(stores):
    first = context(stores.target)
    select = stores.login.select_store

    def lost(context, key):
        select(context, key)
        raise TimeoutError

    stores.login.select_store = lost
    target = create_application(**stores.config)
    assert choose(target, first)[0] == 503
    assert context(target)["tenant_id"] == OTHER
    assert choose(target, first)[0] == 403 and len(stores.selected) == 1


def test_concurrent_selection_consumes_one_option_once(stores):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    first = context(stores.target)
    ready = Barrier(2)

    def submit():
        ready.wait(timeout=5)
        return choose(stores.target, first)[0]

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(submit) for _ in range(2)]
    assert sorted(result.result() for result in results) == [200, 403]
    assert len(stores.selected) == 1 and context(stores.target)["tenant_id"] == OTHER


def test_return_to_same_store_requires_fresh_roster_even_with_latest_header(merchant, stores):
    cfg, db, _ = merchant
    app = create_application(**cfg, member_login=login)
    first = context(app)
    status, roster, _ = call(app, "GET", "/v1/settings", headers=snapshot(first))
    assert status == 200
    change = dict(expected_version=roster["version"], member=MEMBER, change="VIEWER")
    status, second = choose(app, first)
    assert status == 200
    status, again = choose(app, second)
    assert status == 200 and again["store_snapshot"] != first["store_snapshot"]
    headers = dict(snapshot(again), HTTP_IDEMPOTENCY_KEY="staff-roster")
    assert call(app, "POST", "/v1/settings/permissions", headers=headers, body=change)[0] == 409
    assert not db.events and not db.keys
    status, current, _ = call(app, "GET", "/v1/settings", headers=snapshot(again))
    assert status == 200 and current["version"] != roster["version"]
    change["expected_version"] = current["version"]
    assert call(app, "POST", "/v1/settings/permissions", headers=headers, body=change)[0] == 200
    assert len(db.events) == 1


def test_expiry_while_waiting_for_idempotency_lock_prevents_receipt_replay(merchant, monkeypatch):
    cfg, db, users = merchant
    deadline = db.today + timedelta(seconds=5)
    users["Bearer merchant"] = replace(users["Bearer merchant"], expires_at=deadline.isoformat())
    app = create_application(**cfg, member_login=login)
    before = call(app, "GET", "/v1/settings")[1]
    body = dict(expected_version=before["version"], member=MEMBER, change="VIEWER")
    headers = {"HTTP_IDEMPOTENCY_KEY": "role-change"}
    path = "/v1/settings/permissions"
    assert call(app, "POST", path, headers=headers, body=body)[0] == 200
    execute = db.execute

    def wait(sql, params=()):
        result = execute(sql, params)
        if "pg_advisory_xact_lock" in sql and str(params[0]).startswith("journey:"):
            db.today = deadline
        return result

    monkeypatch.setattr(db, "execute", wait)
    assert call(app, "POST", path, headers=headers, body=body)[0] == 403
    assert db.today == deadline and len(db.events) == len(db.keys) == 1


def test_document_recheck_keeps_original_store_selection(merchant, stores, monkeypatch):
    from tests.full_v1.application.test_merchant_knowledge import READ, START, WRITE, _command, knowledge

    config, h = knowledge(merchant, monkeypatch)
    target = create_application(**config)
    first = context(target)
    assert call(target, "POST", WRITE, headers=snapshot(first), body=START)[0] == 200
    original, = call(target, "GET", READ, headers=snapshot(first))[1]["documents"]
    status, second = choose(target, first)
    assert status == 200
    status, latest = choose(target, second)
    assert status == 200
    old = _command(original, "RECONCILE_SOURCE")
    assert call(target, "POST", WRITE, headers=snapshot(latest), body=old)[0] == 409
    assert not h.observed
    current, = call(target, "GET", READ, headers=snapshot(latest))[1]["documents"]
    assert current["version"] != original["version"]
    fresh = _command(current, "RECONCILE_SOURCE")
    assert call(target, "POST", WRITE, headers=snapshot(latest), body=fresh)[0] == 200
    assert h.observed


def test_switch_back_between_header_check_and_store_command_requires_new_request(merchant, stores, monkeypatch):
    config, db, _ = merchant
    app = create_application(**config, member_login=login)
    first = context(app)
    before = call(app, "GET", "/v1/settings", headers=snapshot(first))[1]
    change = dict(expected_version=before["version"], member=MEMBER, change="VIEWER")
    read = app._body

    def switch_during_read(environ):
        result = read(environ)
        if "change" in result:
            status, second = choose(app, first)
            assert status == 200 and choose(app, second)[0] == 200
        return result

    monkeypatch.setattr(app, "_body", switch_during_read)
    headers = dict(snapshot(first), HTTP_IDEMPOTENCY_KEY="stale-selection")
    assert call(app, "POST", "/v1/settings/permissions", headers=headers, body=change)[0] == 403
    assert not db.events and not db.keys


@pytest.mark.parametrize("group", ["metrics", "support"])
def test_operations_reject_changed_selection_after_snapshot_validation(stores, monkeypatch, group):
    target = stores.target
    first = context(target)
    check = target._check_snapshot

    def just_before_dispatch(user, supplied):
        original = check(user, supplied)
        with monkeypatch.context() as scoped:
            scoped.setattr(target, "_check_snapshot", check)
            status, other = choose(target, first)
            assert status == 200 and choose(target, other)[0] == 200
        return original

    monkeypatch.setattr(target, "_check_snapshot", just_before_dispatch)
    assert call(target, "GET", "/v1/" + group, headers=snapshot(first))[0] == 403


@pytest.mark.parametrize("change", ["unchanged", "switch", "expiry"])
def test_publication_rechecks_selection_and_login_after_tick_grant(stores, monkeypatch, change):
    from contextlib import nullcontext
    from unittest.mock import Mock

    db = stores.db
    first = context(stores.target)
    work = str(uuid4())
    deadline = db.today + timedelta(seconds=1)
    stores.users["Bearer merchant"] = replace(stores.users["Bearer merchant"], expires_at=deadline.isoformat())
    authorized = []

    def grant(conn, user, source, action):
        assert conn is db and source == work and action == "publication.tick"
        authorized.append(source)
        if change == "switch":
            status, other = choose(stores.target, first)
            assert status == 200 and choose(stores.target, other)[0] == 200
        if change == "expiry":
            db.today = deadline
        return True

    monkeypatch.setattr(stores.config["repository"], "short_tx", lambda tenant: nullcontext(db))
    app = create_application(**dict(stores.config, threads=replace(stores.config["threads"], authorize=grant)))
    tick = Mock(return_value={"id": work})
    monkeypatch.setattr(app._workbench, "run_worker_tick", tick)

    def run():
        return app.run_worker("Bearer merchant", "publication", store_snapshot=first["store_snapshot"], work_id=work)

    if change == "unchanged":
        assert run() == {"id": work}
        tick.assert_called_once()
        assert tick.call_args.kwargs["context"].store_revision == stores.directory.scope.revision
    else:
        with pytest.raises(PermissionError):
            run()
        tick.assert_not_called()
    assert authorized == [work]
