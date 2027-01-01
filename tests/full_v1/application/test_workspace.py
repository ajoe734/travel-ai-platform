"""商家沿同一受管 WSGI 搜尋與回到原工作，僅以替身提供 PostgreSQL 讀寫。"""
import json
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest

from services.application.threads import create_application
from tests.full_v1.application.test_http_entrypoint import TENANT, call, managed_store
from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult

__all__ = ["managed_store"]
WORK = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
HIDDEN = "ffffffff-ffff-4fff-8fff-ffffffffffff"


@pytest.fixture
def workspace(managed_store, monkeypatch):
    config, db, users = managed_store
    merchant = replace(users["Bearer merchant"], session_id="merchant-session")
    users["Bearer merchant"] = merchant
    users["Bearer other"] = replace(merchant, tenant_id=HIDDEN)
    users["Bearer stranger"] = replace(merchant, actor=dict(merchant.actor, actor_id=HIDDEN))
    users["Bearer reader"] = replace(merchant, capabilities=frozenset({"workbench:read"}))
    repo = config["repository"]
    state = SimpleNamespace(db=db, allowed=True, marking=True, users=users, config=config, reads=[])
    work = {"id": WORK, "tenant_id": TENANT, "case_id": {"tenant_id": TENANT, "id": db.case},
            "work_type": "BOOKING", "objective": "下午茶席", "status": "WAITING_INPUT",
            "waiting_input": {"missing_fields": ["private"]}, "principal": merchant.actor}
    state.work = work
    original = db.execute

    def sql(query, params=()):
        if "FROM tenant WHERE organization_id IS NOT NULL" in query:
            return _FakeResult((TENANT, "PRODUCTION"))
        if "SELECT w.id::text,w.work_type FROM work w" in query:
            assert params == (TENANT,) and "w.tenant_id=%s" in query
            assert "(c.tenant_id,c.id)=(w.tenant_id,w.case_id)" in query
            state.reads.append("scope")
            return _FakeResult(rows=[(WORK, work["work_type"]), (HIDDEN, "BOOKING")])
        if "WITH linked AS" in query:
            state.reads.append("matches")
            assert params["tenant"] == TENANT and params["ids"] == [WORK]
            assert "x.target_tenant_id=x.tenant_id" in query and "l.case_id)=(w.id,w.case_id)" in query
            found = params["ref"] in (None, "Brief-1")
            return _FakeResult(rows=[(WORK, work["work_type"], work["status"], work["objective"], db.today, ["WEB"])]
                               if found else [])
        return original(query, params)

    def authorize(conn, context, wid, action):
        if action == "work.trace":
            state.reads.append(wid)
        return (state.allowed and context.tenant_id == TENANT and wid == WORK
                and (action == "work.trace" or state.marking and action == "work.notification_attention"))

    monkeypatch.setattr(db, "execute", sql)
    monkeypatch.setattr(repo, "short_tx", lambda tenant: nullcontext(db))
    monkeypatch.setattr(repo, "list_works", lambda tenant: [work, dict(work, id=HIDDEN, objective="private")]
                        if tenant == TENANT else [])
    config["threads"] = replace(config["threads"], authorize=authorize)
    state.app = create_application(**config)
    return state


@pytest.mark.parametrize("status", ["RUNNING", "WAITING_DECISION", "FAILED", "COMPLETED"])
def test_search_authorizes_before_reading_matches_without_loading_work_details(workspace, monkeypatch, status):
    workspace.work["status"] = status

    def unexpected(*args, **kwargs):
        pytest.fail("搜尋不應讀取完整工作、任務、嘗試或內部證據")

    repo = workspace.config["repository"]
    for name in ("list_works", "get_work", "get_work_row", "list_tasks_for_work", "list_attempts_for_work", "list_evidence_for_work",
                 "get_decision", "get_draft"):
        monkeypatch.setattr(repo, name, unexpected)
    path = "/v1/search?status=" + status
    response, data, _ = call(workspace.app, "GET", path)
    assert response == 200
    assert [(w["work_id"], w["status"]) for w in data["items"]] == [(WORK, status)]
    assert workspace.reads == ["scope", WORK, HIDDEN, "matches"]
    workspace.reads.clear()
    workspace.allowed = False
    assert call(workspace.app, "GET", path)[1]["items"] == []
    assert workspace.reads == ["scope", WORK, HIDDEN]
    workspace.reads.clear()
    assert call(workspace.app, "GET", path, token="stranger")[0] == 403
    assert call(workspace.app, "GET", path, token="other")[0] == 403
    assert not workspace.reads


def test_search_service_revision_uses_store_access_without_reading_a_draft(workspace, monkeypatch):
    workspace.work["work_type"] = "SERVICE_REVISION"
    workspace.allowed = False
    monkeypatch.setattr(workspace.config["repository"], "get_draft", lambda *_: pytest.fail("搜尋不應讀取草稿"))
    status, data, _ = call(workspace.app, "GET", "/v1/search?q=茶席", token="reader")
    assert status == 200 and [row["work_id"] for row in data["items"]] == [WORK]
    assert workspace.reads == ["scope", HIDDEN, "matches"]


def test_partner_query_preserves_its_projection_and_cannot_use_merchant_search(workspace):
    user = workspace.users["Bearer merchant"]
    workspace.users["Bearer partner"] = replace(user, subject_kind="PARTNER",
        actor=dict(user.actor, actor_kind="PARTNER"), capabilities=frozenset({"workbench:read", "partner:workbench:read"}))
    status, data, _ = call(workspace.app, "POST", "/v1/partner/workbench/query", token="partner", body={"q": "茶席"})
    assert status == 200 and data["items"] == [{"work_id": WORK, "status": "WAITING_INPUT", "objective": "下午茶席"}]
    assert call(workspace.app, "GET", "/v1/search?q=茶席", token="partner")[0] == 403
    assert not workspace.reads


def test_search_intersects_all_filters_and_uses_the_same_permissions_on_return(workspace):
    app = workspace.app
    path = "/v1/search?q=茶席&work_type=BOOKING&status=WAITING_INPUT&date=2026-12-31&channel=WEB&order_ref=Brief-1"
    status, data, _ = call(app, "GET", path)
    assert status == 200
    assert data["items"] == [{"tenant_id": TENANT, "work_id": WORK, "work_type": "BOOKING",
        "status": "WAITING_INPUT", "channels": ["WEB"], "updated_at": workspace.db.today.isoformat(),
        "objective": "下午茶席", "matched_by": ["channel", "date", "order_ref", "q", "status", "work_type"]}]
    assert "private" not in str(data) and "Brief-1" not in str(data)
    assert call(app, "GET", path, token="reader")[1] == data
    assert call(app, "GET", path, token="stranger")[0] == 403
    assert call(app, "GET", path, token="other")[0] == 403
    for old, new in (("茶席", "早餐"), ("WAITING_INPUT", "RUNNING"), ("BOOKING", "IMPROVEMENT"),
                     ("2026-12-31", "2027-01-01"), ("WEB", "LINE"), ("Brief-1", "brief-1"), ("Brief-1", "Brief")):
        assert call(app, "GET", path.replace(old, new))[1]["items"] == []
    assert [w["work_id"] for w in call(app, "GET", "/v1/works")[1]["items"]] == [WORK]
    workspace.allowed = False
    assert call(app, "GET", path)[1]["items"] == []
    assert call(app, "GET", "/v1/works")[1]["items"] == []


@pytest.mark.parametrize("query", ["", "limit=10", "q=+", "date=20261231", "date=2027-02-29", "order_ref=",
                                  "q=test&account=unknown", "status=RUNNING&status=FAILED", "channel=WEB%00"])
def test_search_rejects_broadening_unknown_or_duplicate_filters(workspace, query):
    assert call(workspace.app, "GET", "/v1/search?" + query)[0] == 400


def test_work_lists_do_not_silently_discard_search_conditions(workspace):
    for path in ("/v1/works", "/v1/workbench/home"):
        assert call(workspace.app, "GET", path + "?order_ref=Brief-1")[0] == 400
        assert call(workspace.app, "GET", path + "?limit=1&limit=2")[0] == 400


def test_offline_journey_does_not_bypass_the_workspace_search(workspace):
    merchant = workspace.users["Bearer merchant"]
    workspace.users["Bearer merchant"] = replace(merchant, capabilities=merchant.capabilities | {"journeys:offline"})
    assert call(workspace.app, "GET", "/v1/search?order_ref=Brief-1")[0] == 403
    assert not workspace.reads
    workspace.users["Bearer merchant"] = merchant
    status, page, _ = call(workspace.app, "GET", "/v1/search?order_ref=missing")
    assert status == 200 and page["items"] == []
    status, page, _ = call(workspace.app, "GET", "/v1/search?order_ref=Brief-1&channel=WEB&date=2026-12-31")
    assert status == 200 and [item["work_id"] for item in page["items"]] == [WORK]
    workspace.allowed = False
    assert call(workspace.app, "GET", "/v1/works")[1]["items"] == []


def test_list_checks_access_before_projecting_a_restricted_work(workspace, monkeypatch):
    workspace.work["status"] = "RUNNING"
    workspace.allowed = False

    def unexpected(*args, **kwargs):
        pytest.fail("不應向無權讀取的工作查詢詳情")

    monkeypatch.setattr(workspace.app._workbench, "get_work_status", unexpected)
    assert call(workspace.app, "GET", "/v1/works")[1]["items"] == []


@pytest.mark.parametrize("query", ["source=notification&source=thread",
                                   "expires_at=2020-01-01T00:00:00Z&expires_at=2099-01-01T00:00:00Z",
                                   "work_id=other"])
def test_link_does_not_silently_replace_scope_or_expiry(query):
    from tests.full_v1.application.test_http_entrypoint import app, proposal

    target = app()
    status, work, _ = call(target, "POST", "/v1/workbench/works", body=proposal())
    assert status == 201
    path = f"/v1/links/work/{work['id']}"
    status, problem, _ = call(target, "GET", path + "?" + query)
    assert status == 400 and problem["code"] == "INVALID_REQUEST" and "work" not in problem
    assert call(target, "GET", path + "?source=notification")[1]["work"]["work_id"] == work["id"]


@pytest.fixture
def followup(workspace, monkeypatch):
    state, db, repo = workspace, workspace.db, workspace.config["repository"]
    state.work.update(work_type="VOICE_TRANSFER_FOLLOWUP", status="RUNNING",
                      objective="接續原案並確認旅客收到回覆", waiting_input=None)
    state.session = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    state.voice_status, state.transfer_status, state.provider = "ACTIVE", "FAILED", None
    state.owner = {"actor_kind": "AI_AGENT", "actor_id": "private-owner"}
    state.work["principal"] = state.owner
    state.owner_revision = 2
    state.snapshot = dict(case_id=db.case, session_id=state.session, transfer_id=WORK, case_type="BOOKING",
                          demand_revision=1, owner_revision=2, next_step={"summary": "private-request"},
                          responsible=state.owner, provider_result_ref=None, reason="NO_ON_DUTY",
                          reply_plan={"mode": "IN_SESSION_ONLY"})
    original = db.execute

    def sql(query, params=()):
        assert query.lstrip().startswith("SELECT")
        if "FROM voice_transfer t" in query:
            assert params == (TENANT, WORK)
            return _FakeResult((state.session, db.case, state.transfer_status, state.provider, "BOOKING", "OPEN", 1,
                                state.work["principal"], state.session, WORK, db.today))
        if "SELECT w.status, e.payload" in query:
            assert params == (TENANT, WORK)
            state.reads.append("snapshot")
            return _FakeResult(("RUNNING", state.snapshot) if state.snapshot else None)
        if "FROM work w JOIN case_record c" in query:
            assert params == (TENANT, WORK)
            return _FakeResult((db.case, "RUNNING", 1, state.owner_revision, state.owner,
                                state.work["objective"], state.work["work_type"]))
        if query.startswith("SELECT to_jsonb(item)"):
            assert params == {"tenant": TENANT, "case": db.case, "work": WORK}
            return _FakeResult(rows=[({"id": state.session, "status": state.voice_status},)]
                               if "FROM voice_session" in query else [])
        if "FROM thread_case" in query:
            return _FakeResult(rows=[])
        return original(query, params)

    monkeypatch.setattr(db, "execute", sql)
    monkeypatch.setattr(repo, "get_work_row", lambda t, wid: state.work if (t, wid) == (TENANT, WORK) else None)
    for name in ("list_tasks_for_work", "list_work_events", "list_evidence_for_work", "list_attempts_for_work"):
        monkeypatch.setattr(repo, name, lambda *a, **kw: [])
    monkeypatch.setattr(repo, "work_control_role", lambda *a: db.role)
    state.paths = [f"/v1/journeys/{WORK}/trace", f"/v1/workbench/works/{WORK}/status"]
    return state


@pytest.mark.parametrize("path", [f"/v1/links/work/{WORK}?source=notification",
                                   f"/v1/works/{WORK}/notifications", f"/v1/workbench/works/{WORK}/status"])
def test_revoked_trace_does_not_read_attempts_or_evidence(followup, monkeypatch, path):
    followup.allowed = False
    reads = []
    repo = followup.config["repository"]
    # 走正式 PostgresWorkbenchRepository，連同內部預先載入的查詢一起監測。
    monkeypatch.delattr(repo, "get_work_row")
    row = dict(followup.work, case_id=followup.db.case, completion_contract_version="1.0",
               completion_conditions=[], revision=1, created_at=followup.db.today, updated_at=followup.db.today)
    monkeypatch.setattr("db.repository.work_repository.get_work", lambda conn, **args: row)
    for name in ("execution_repository.list_tasks_for_work", "work_repository.list_completion_evidence",
                 "work_repository.list_escalations_for_work"):
        monkeypatch.setattr("db.repository." + name, lambda *a, name=name, **kw: reads.append(name) or [])
    for method in ("list_tasks_for_work", "list_attempts_for_work", "list_evidence_for_work", "list_work_events"):
        monkeypatch.setattr(repo, method, lambda *args, name=method, **kwargs: reads.append(name) or [])
    status, error, _ = call(followup.app, "GET", path)
    assert status == 403 and error["code"] == "SCOPE_DENIED" and "private" not in str(error)
    assert reads == []


def test_failed_transfer_is_read_only_and_bound_to_the_original_call(followup):
    state = followup
    for path in state.paths:
        status, view, _ = call(state.app, "GET", path, token="reader")
        assert status == 200 and not view["completed"]
        assert view["transfer_followup"] == dict(
            tenant_id=TENANT, case_id=state.db.case, work_id=WORK, session_id=state.session,
            reason="NO_ON_DUTY", responsible_kind="AI_AGENT", mode="IN_SESSION_ONLY", next_action="ORIGINAL_CALL")
        assert "private" not in str(view)
    state.voice_status = "CLOSED"
    assert call(state.app, "GET", state.paths[1])[1]["transfer_followup"]["next_action"] == "WAIT_FOR_RECONTACT"
    state.owner_revision += 1
    state.owner = {"actor_kind": "EMPLOYEE", "actor_id": "private-staff"}
    view = call(state.app, "GET", state.paths[0])[1]
    assert view["transfer_followup"]["next_action"] == "RECHECK_CASE"
    assert view["transfer_followup"]["responsible_kind"] == "AI_AGENT"
    assert view["owner"] == {"actor_kind": "EMPLOYEE"} and "private" not in str(view)
    state.transfer_status = "CONNECTED"
    assert call(state.app, "GET", state.paths[0])[1]["transfer_followup"] == {"next_action": "RECHECK"}


@pytest.mark.parametrize("mode", ["CALLBACK", "MESSAGE"])
def test_transfer_arrangement_is_historical_and_requires_fresh_permission(followup, mode):
    state = followup
    state.provider = "private-provider"
    plan = dict(mode=mode, grant_ref="private-grant", contact_ref="private-contact",
                expires_at="2027-01-01T01:00:01+08:00")
    state.snapshot.update(reason="TRANSFER_FAILED", provider_result_ref=state.provider, reply_plan=plan)

    def read():
        status, view, _ = call(state.app, "GET", state.paths[1], token="reader")
        assert status == 200 and not view["completed"] and "private" not in str(view)
        assert "expires_at" not in str(view) and "grant_ref" not in str(view)
        return view["transfer_followup"]

    result = read()
    assert result["reason"] == "TRANSFER_FAILED" and result["mode"] == mode
    assert result["next_action"] == "RECHECK_PERMISSION"
    plan["expires_at"] = "2027-01-01T01:00:00+08:00"
    assert read() == dict(result, next_action="EXPIRED")
    original = state.snapshot.copy()
    for field in ("case_id", "session_id", "transfer_id", "responsible", "next_step", "provider_result_ref", "reply_plan"):
        state.snapshot = {k: v for k, v in original.items() if k != field}
        assert read() == {"next_action": "RECHECK"}
    state.snapshot = original
    for field, invalid in (("grant_ref", ""), ("contact_ref", None), ("expires_at", "2027-01-01T01:00:01"),
                           ("mode", "private-mode")):
        state.snapshot["reply_plan"] = {**plan, field: invalid}
        assert read() == {"next_action": "RECHECK"}
    state.snapshot = None
    assert read() == {"next_action": "RECHECK"}


def test_transfer_trace_revalidates_actor_scope_and_event_binding(followup):
    state = followup
    for path in state.paths:
        assert call(state.app, "GET", path, token="stranger")[0] == 403
        assert call(state.app, "GET", path, token="other")[0] == (404 if path.endswith("/status") else 403)
        state.allowed = False
        assert call(state.app, "GET", path)[0] == 403
        state.allowed = True
    assert "snapshot" not in state.reads
    original = state.snapshot
    for field in ("tenant_id", "case_id", "session_id", "transfer_id", "work_id"):
        state.snapshot = {**original, field: HIDDEN}
        for path in state.paths:
            status, denied, _ = call(state.app, "GET", path)
            assert status == 403 and HIDDEN not in str(denied) and "private" not in str(denied)
    state.work["work_type"] = "BOOKING"
    state.reads.clear()
    assert "transfer_followup" not in call(state.app, "GET", state.paths[0])[1]
    assert "snapshot" not in state.reads


@pytest.fixture
def reminders(workspace, monkeypatch):
    state, db, repo = workspace, workspace.db, workspace.config["repository"]
    state.events, state.keys = [], {}
    state.notice = {"notification_id": "33333333-3333-4333-8333-333333333333",
        "slot": "PRE_TRIP", "due_at": "2099-01-01T15:00:00Z", "required": False, "status": "PENDING",
        "read": False, "next_action": "SCHEDULED", "attempts": {}, "receipts": {}, "unlinked": [], "quarantined": []}
    state.path = f"/v1/works/{WORK}/notifications"
    original = db.execute

    def sql(query, params=()):
        if "SELECT 1 FROM store_membership" in query and "ANY(%s)" in query:
            assert "to_jsonb(m)->>'store_role'=ANY(%s)" in query
            return _FakeResult((1,) if params[:2] == (TENANT, repo._actor_id) and db.role in params[2] else None)
        if "SELECT DISTINCT ON (correlation_id)" in query:
            assert params == (TENANT, WORK, "work.notification_attention", repo._actor_id)
            latest = {e["correlation_id"]: e["payload"] for e in state.events
                      if e["payload"]["actor_id"] == repo._actor_id}
            return _FakeResult(rows=list(latest.items()))
        if "SELECT request_hash,response_snapshot FROM idempotency_key_record" in query:
            return _FakeResult(state.keys.get(params))
        if "INSERT INTO idempotency_key_record" in query:
            assert params[:4] not in state.keys
            state.keys[params[:4]] = params[4], json.loads(params[5])
            return _FakeResult()
        if "FROM thread_case" in query:
            return _FakeResult(rows=[])
        return original(query, params)

    def notes(conn, *, tenant_id, work_id):
        assert (tenant_id, work_id) == (TENANT, WORK)
        return [deepcopy(state.notice)]

    monkeypatch.setattr(db, "execute", sql)
    monkeypatch.setattr(repo, "get_work_row", lambda t, wid: state.work if (t, wid) == (TENANT, WORK) else None)
    for name in ("list_tasks_for_work", "list_work_events", "list_evidence_for_work", "list_attempts_for_work"):
        monkeypatch.setattr(repo, name, lambda *a, **kw: [])
    monkeypatch.setattr(repo, "work_control_role", lambda *a: db.role)
    monkeypatch.setattr("services.application.journey.trace", lambda c, t, w: {
        "work_id": w, "case_id": db.case, "work_type": "BOOKING", "work_status": state.work["status"]})
    monkeypatch.setattr("services.application.workspace.notification_center", notes)
    monkeypatch.setattr("db.repository.work_repository.append_work_event", lambda c, **e: state.events.append(e))
    state.get = lambda token="merchant": call(state.app, "GET", state.path, token=token)[1]["items"][0]

    def mark(note, action, *, token="merchant", key="mark", **extra):
        body = {"action": action, "notification_id": note["notification_id"],
                "if_match_version": note["attention"]["version"], **extra}
        return call(state.app, "POST", state.path, token=token, body=body,
                    headers={"HTTP_IDEMPOTENCY_KEY": key})[:2]

    state.mark = mark
    return state


def test_personal_markers_do_not_change_work_or_channel_results(reminders):
    state = reminders
    original = deepcopy(state.notice)
    note = state.get()
    assert not state.events and note["attention"]["available_actions"] == ["mark-read", "snooze"]
    snoozed = state.mark(note, "snooze")
    assert snoozed[0] == 200 and state.mark(note, "snooze") == snoozed
    assert state.mark(note, "mark-read")[0] == 400
    assert state.mark(note, "snooze", key="new") == snoozed and len(state.events) == 1
    state.app = create_application(**state.config)
    current = state.get()
    assert current["attention"]["state"] == "SNOOZED" and current["attention"]["until"] == original["due_at"]
    assert state.mark(current, "mark-read", key="read")[0] == 200
    assert state.get()["attention"]["state"] == "READ" and not state.get()["read"]
    assert state.notice == original and state.work["status"] == "WAITING_INPUT"
    assert len(state.events) == 2
    assert all((e["event_type"], e["tenant_id"], e["work_id"], e["correlation_id"]) ==
               ("work.notification_attention", TENANT, WORK, note["notification_id"]) for e in state.events)
    state.notice.update(status="ACCEPTED", next_action="WAIT", attempts={"trial": "ACCEPTED"})
    assert state.get()["attention"]["state"] == "UNREAD"
    assert state.mark(note, "mark-read", key="read")[0] == 409
    assert len(state.events) == 2


def test_snoozed_reminder_reappears_at_due_time(reminders):
    state = reminders
    assert state.mark(state.get(), "snooze")[0] == 200
    assert state.get()["attention"]["state"] == "SNOOZED"
    state.db.today = datetime.fromisoformat(state.notice["due_at"])
    due = state.get()["attention"]
    assert due["state"] == "UNREAD" and due["until"] is None and due["available_actions"] == ["mark-read"]
    assert len(state.events) == 1 and not state.notice["read"] and state.work["status"] == "WAITING_INPUT"


def test_markers_isolate_employees_and_require_current_authority(reminders):
    state = reminders
    note = state.get()
    assert state.get("reader")["attention"]["available_actions"] == []
    assert state.mark(note, "mark-read", token="reader")[0] == 403
    assert state.mark(note, "mark-read", token="other")[0] == 404
    assert state.mark(note, "mark-read", token="stranger")[0] == 403
    assert state.mark(note, "mark-read", key="")[0] == 400
    assert state.mark(note, "mark-read", if_match_version="broken")[0] == 400
    assert state.mark(note, "mark-read", notification_id=HIDDEN)[0] == 404
    assert state.mark(note, "snooze", until="2099-01-01T15:01:00Z")[0] == 400
    assert state.mark(note, "mark-read")[0] == 200
    state.marking = False
    assert state.mark(note, "mark-read")[0] == 403
    state.marking = True
    state.db.role = "VIEWER"
    assert state.mark(note, "mark-read")[0] == 403
    state.db.role = "OPERATOR"
    # 同工作另一個合法登入者的個人註記與版本不可交換。
    state.config["repository"]._actor_id = HIDDEN
    state.app = create_application(**state.config)
    other = state.get("stranger")
    assert other["attention"]["state"] == "UNREAD"
    assert state.mark(note, "mark-read", token="stranger")[0] == 409
    assert state.mark(other, "mark-read", token="stranger")[0] == 200
    assert len(state.events) == 2


@pytest.mark.parametrize("change", [{"required": True}, {"due_at": None}, {"due_at": "2020-01-01T00:00:00Z"},
                                    {"next_action": "RECONCILE"}, {"status": "FAILED"}, {"unlinked": ["pending"]}])
def test_snooze_never_postpones_required_due_or_unresolved_delivery(reminders, change):
    reminders.notice.update(change)
    note = reminders.get()
    assert note["attention"]["available_actions"] == ["mark-read"]
    assert reminders.mark(note, "snooze")[0] == 409
    assert not reminders.events and not reminders.keys


def test_journey_trace_excludes_personal_notification_attention_events(monkeypatch):
    from datetime import timezone
    from services.application import journey

    queries = []

    class _StubConn:
        def execute(self, sql, args=None):
            queries.append(sql)

            class _Res:
                def fetchone(self):
                    if "FROM work w" in sql:
                        return (WORK, "RUNNING", 1, 1, {"actor_kind": "EMPLOYEE", "actor_id": HIDDEN}, "obj", "BOOKING")
                    return (datetime(2026, 12, 20, tzinfo=timezone.utc),)

                def __iter__(self):
                    if "FROM work_event" in sql:
                        assert "work.notification_attention" in sql
                        return iter([({"sequence": 1, "event_type": "work.created", "schema_version": "1.0", "correlation_id": None},)])
                    return iter([])

            return _Res()

    monkeypatch.setattr(journey.ops_repository, "recovery_backlog", lambda conn, tenant_id: [])
    view = journey.trace(_StubConn(), TENANT, WORK)
    event_queries = [q for q in queries if "FROM work_event" in q]
    assert len(event_queries) == 1 and "event_type<>'work.notification_attention'" in event_queries[0]
    assert [e["event_type"] for e in view["events"]] == ["work.created"]
