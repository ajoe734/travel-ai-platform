"""直接傳遞 fetch 內容至 FV1-APP WSGI 函式，沿用記憶體 repository，無網路服務。"""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from connectors.providers.controlled import (
    ControlledProviderAdapter, ProviderAccount, ProviderAdapterConfig, ProviderTransport,
)
from services.application.connection import provider_binding_evidence_ref
from services.application.threads import create_application
from services.organization.context import ExecutionContext
from services.publication import schedule
from tests.full_v1.application.test_http_entrypoint import ACTOR, NOW, TENANT, app, call, managed_store, proposal
from tests.full_v1.application.test_improvement_operations import prepare_plan
from tests.full_v1.application.test_managed_refunds import refundable
from tests.full_v1.application.test_merchant_connection import ACCOUNT as CONN_ACCOUNT, connection
from tests.full_v1.application.test_merchant_rules import propose, rules, schedule_withdrawal
from tests.full_v1.application.test_merchant_settings import configured_exports, login, merchant, verified_preferences
from tests.full_v1.application.test_recovery_operations import recovery_trace
from tests.full_v1.application.test_store_selection import OTHER, stores
from tests.full_v1.application import test_traveler_complaint as complaint
from tests.full_v1.application.test_traveler_complaint import aftercare, dispute, handling
from tests.full_v1.application.test_traveler_contact import guest
from tests.full_v1.application.test_workspace import WORK, followup, reminders, workspace
from tests.full_v1.workbench import test_timeline_projection as projected
from tests.full_v1_application_views.test_external_result_consistency import CountingChannel, approve
from tests.full_v1_interaction.node_tap import CASES, run_suite

__all__ = ("aftercare", "connection", "dispute", "followup", "guest", "handling", "managed_store",
           "merchant", "refundable", "reminders", "rules", "stores", "workspace")

HERE = Path(__file__).parent
BROWSER_SERVER = HERE.parent / "full_v1_browser/server.mjs"


@pytest.fixture
def publication(monkeypatch):
    """以記憶體工作與模擬排程事件組裝正式排程控制路由，避免依賴未併入的獨立測試檔。"""
    target = app()
    service = target._workbench
    work_id = approve(service, ["WEB"])
    repo = service._repo
    task = next(t for t in repo._tasks.values() if t["kind"] == "ACTION")
    task_id, publication_id = task["id"], str(uuid4())
    task["status"] = "WAITING"
    plan = task["request_snapshot"]
    plan.update(publication_id=publication_id, mode="UPDATE", expires_at="2026-12-21T01:00:00Z")
    task["request_hash"] = schedule.payload_hash(plan)
    row = dict(id=publication_id, tenant_id=TENANT, business_key=task["business_key"], status="PENDING",
               content={"publication_sources": {"tenant_id": TENANT, "work_id": work_id}})
    events = [dict(sequence=7, correlation_id=task_id, control="ACTIVE")]
    repo._control_roles[TENANT, ACTOR["actor_id"]] = "MANAGER"
    ctx = SimpleNamespace(tenant=TENANT, actor=ACTOR["actor_id"], role="MANAGER", conn=object())
    ctx.require = lambda *roles: ExecutionContext.require(ctx, *roles)
    session = SimpleNamespace(command=lambda _: nullcontext(ctx))
    service._store = SimpleNamespace(session=lambda _: nullcontext((session, object())), threads=None, reporting={})
    now = datetime.fromisoformat(NOW)
    monkeypatch.setattr(schedule.approval_repository, "lock_authority", lambda *_: None)
    monkeypatch.setattr(schedule.works, "get_work", lambda _, **kw:
                        dict(tenant_id=TENANT, id=work_id) if kw["tenant_id"] == TENANT and kw["work_id"] == work_id else None)
    monkeypatch.setattr(schedule.tasks, "get_execution_task", lambda _, **kw:
                        dict(task, work_id=work_id) if kw["task_id"] == task_id else None)
    monkeypatch.setattr(schedule.repo, "get_publication_service_version", lambda _, **kw:
                        row if kw["publication_id"] == publication_id else None)
    monkeypatch.setattr(schedule, "target", lambda _: plan)
    monkeypatch.setattr(schedule.repo, "schedule_row", lambda *_: ("PENDING", now, now))
    monkeypatch.setattr(schedule.repo, "last_channel_event", lambda *_: events[-1])
    monkeypatch.setattr(schedule.works, "list_work_events", lambda _, **kw:
                        events if kw["event_type"] == "publication.control" else [])
    monkeypatch.setattr(schedule, "event", lambda *_, **kw:
                        events.append(dict(sequence=events[-1]["sequence"] + 1, correlation_id=task_id, **kw)))
    monkeypatch.setattr(schedule, "detail", lambda *_: {"target": "private"})
    return target, f"/v1/workbench/works/{work_id}", task, ctx, events


def _run_client(initial, dispatch, second=None):
    with subprocess.Popen(["node", HERE / "application.mjs"], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as proc:
        try:
            print(json.dumps(initial), file=proc.stdin, flush=True)
            if second is not None:
                print(json.dumps(second), file=proc.stdin, flush=True)
            for line in proc.stdout:
                token, path, options = json.loads(line)
                headers = {"HTTP_" + key.replace("-", "_").upper(): value
                           for key, value in options.get("headers", {}).items()
                           if key in ("Idempotency-Key", "X-Approval-Nonce", "X-Work-Action", "X-Store-Snapshot")}
                status, data, _ = dispatch(token, options["method"], path,
                                           body=json.loads(options.get("body", "null")), headers=headers)
                print(json.dumps([status, data]), file=proc.stdin, flush=True)
            assert proc.wait(timeout=10) == 0
        finally:
            if proc.poll() is None:
                proc.kill()


def _work_readbacks():
    """同一工作三個時點的 WSGI 唯讀回應。只有模擬 Worker 推進渠道，GET 本身不執行。"""
    target = app()
    service = target._workbench
    channel = CountingChannel()
    service._connector = channel
    work = approve(service, ["WEB", "PARTNER"])
    tasks = {
        task["request_snapshot"]["channel"]: task
        for task in service._repo.list_tasks_for_work(TENANT, work)
        if task["kind"] == "ACTION" and task["operation"] == "publication.update"
    }
    assert set(tasks) == {"WEB", "PARTNER"}
    for channel_name, task in tasks.items():
        assert task["tenant_id"] == TENANT
        assert task["work_id"] == {"tenant_id": TENANT, "id": work}
        assert task["business_key"] == f"publication.update:{work}:{channel_name.lower()}"
    steps = []
    for minute, name in (("04", None), ("05", "WEB"), ("06", "PARTNER")):
        if name:
            channel.advance_review(TENANT, tasks[name]["business_key"], "LIVE_VERIFIED")
        service.run_worker_tick(TENANT, work, f"2026-12-18T01:{minute}:00Z")
        submissions = channel.submissions.copy()
        lookups = channel.lookups.copy()
        paths = ("/v1/context", "/v1/works", f"/v1/workbench/works/{work}/status")
        step = {}
        for path in paths:
            status, data, _ = call(target, "GET", path)
            assert status == 200
            step[path] = data
        assert channel.submissions == submissions
        assert channel.lookups == lookups
        steps.append(step)
    assert sum(channel.submissions.values()) == 2
    return steps


def test_application_client(publication):
    target = app()
    target._workbench._repo._control_roles[TENANT, ACTOR["actor_id"]] = "OPERATOR"
    manager, _, _, _, events = publication

    # 只替換資料庫端的通知讀取，工作身分、路由、搜尋與工作內容仍走 WSGI 和正式領域服務。
    def notices(context, detail):
        tenant, work = context.tenant_id, detail["work_id"]
        assert tenant == TENANT and target._workbench.get_work_status(tenant, work)["work_id"] == work
        return [dict(notification_id="n1", slot="CHANGE", required=False, due_at=None, status="ACCEPTED",
                     next_action="WAIT", read=False, attempts={"a1": "ACCEPTED"}, receipts={"r": ["a1", "ACCEPTED"]},
                     quarantined=[], unlinked=[])]

    target._workspace = SimpleNamespace(visible=lambda ctx, home, _: home(ctx.tenant_id), notifications=notices)

    def dispatch(token, method, path, **options):
        # 兩個隔離的記憶體情境共用正式入口。第二個情境沿用排程交易測試的店長帳號。
        active = target
        if token == "manager":
            active, token = manager, "merchant"
        return call(active, method, path, token=token, **options)

    _run_client(proposal(), dispatch, second=_work_readbacks())
    assert [event["control"] for event in events] == ["ACTIVE", "PAUSED", "ACTIVE", "STOPPED"]


@pytest.mark.parametrize("mode", ["success", "expired", "lost", "revoked", "logout", "401-propose", "401-draft"])
def test_store_switch_round_trip(stores, monkeypatch, mode):
    from db.repository.full_v1 import store_transaction

    repo = stores.config["repository"]
    monkeypatch.setattr(repo, "short_tx", lambda tenant: store_transaction(stores.db, tenant_id=tenant,
                        actor_id=ACTOR["actor_id"]))
    monkeypatch.setattr(repo, "list_proposal_cases", lambda tenant, actor: [
        {"case_id": stores.db.case, "label": "海行案件"}] if tenant == TENANT and actor == ACTOR else [])
    monkeypatch.setattr(repo, "list_works", lambda tenant: [dict(id=WORK, tenant_id=tenant,
        case_id={"tenant_id": tenant, "id": stores.db.case}, work_type="SERVICE_REVISION",
        objective="海行工作" if tenant == TENANT else "山海工作", status="WAITING_DECISION")])
    selections = []
    proposals = []
    home_reads = 0

    def dispatch(token, method, path, **options):
        nonlocal home_reads
        assert token == "merchant"
        selecting = method == "POST" and path == "/v1/context"
        if len(selections) == 2 and method == "GET" and path == "/v1/context":
            stores.sign_in()
        if selecting:
            assert set(options["body"]) == {"selection_id"}
            selections.append(options["body"]["selection_id"])
            if mode == "expired" and len(selections) == 1:
                stores.time = 120
            if mode == "revoked":
                del stores.roles[TENANT]
        if not (path == "/v1/context" and method == "GET"):
            assert len(options["headers"]["HTTP_X_STORE_SNAPSHOT"]) == 64
        if method == "POST" and path == "/v1/workbench/works":
            proposals.append(options["headers"]["HTTP_IDEMPOTENCY_KEY"])
            # 模擬建立請求失聯。選店、失效及重驗均由正式 WSGI 與 StoreSelection 處理。
            return 504, {}, {}
        if len(selections) == 2 and path == "/v1/workbench/home":
            home_reads += 1  # 切回 A 的總覽、交代表單、返回或查核
        if mode.startswith("401-") and home_reads == 3 and path == "/v1/workbench/home":
            del stores.users["Bearer merchant"]
            result = call(stores.target, method, path, token=token, **options)
            assert result[0] == 401
            return result
        result = call(stores.target, method, path, token=token, **options)
        if selecting and mode == "lost" and len(selections) == 1:
            assert result[0] == 200
            return 504, {}, {}
        return result

    _run_client({"scenario": "store-switch", "mode": mode, "caseId": stores.db.case,
                 "proposal": dict(proposal(), case_id=stores.db.case)}, dispatch)
    assert len(proposals) == (1 if mode in ("logout", "401-propose") else 0)
    assert len(selections) == len(set(selections)) == {"expired": 3, "revoked": 1}.get(mode, 2)
    assert [scope.principal.tenant_id for scope in stores.selected] == ([] if mode == "revoked" else [OTHER, TENANT])


def test_search_filters_return_only_authorized_work(workspace):
    def dispatch(token, method, path, **options):
        assert token == "reader" and method == "GET"
        return call(workspace.app, method, path, token=token, **options)

    _run_client({"scenario": "search", "work": WORK}, dispatch)


@pytest.mark.parametrize("mode", ["success", "lost", "unaccepted", "read-only", "stale", "updated", "revoked"])
def test_personal_attention_round_trip(reminders, mode):
    attempts = []

    def dispatch(token, method, path, **options):
        if method == "POST":
            assert path == reminders.path and token == "merchant"
            assert set(options["body"]) == {"notification_id", "if_match_version", "action"}
            attempts.append((options["headers"]["HTTP_IDEMPOTENCY_KEY"], options["body"]))
            if mode == "unaccepted" and len(attempts) == 1:
                return 504, {}, {}
            if mode == "revoked":
                reminders.marking = False
            if mode in ("stale", "updated"):
                reminders.notice.update(status="ACCEPTED", next_action="WAIT", attempts={"trial": "ACCEPTED"})
                if mode == "updated":
                    return 504, {}, {}
        result = call(reminders.app, method, path, token=token, **options)
        if mode == "lost" and method == "POST" and len(attempts) == 1:
            return 504, {}, {}
        return result

    _run_client({"scenario": "attention", "work": WORK, "nid": reminders.notice["notification_id"],
                 "mode": mode}, dispatch)
    if mode == "unaccepted":
        assert attempts.pop(0) == attempts[0]
    rejected = mode in ("stale", "updated", "revoked")
    actions = [] if mode == "read-only" else ["snooze"] if rejected else ["snooze", "mark-read"]
    assert [body["action"] for _, body in attempts] == actions
    assert [e["payload"]["action"] for e in reminders.events] == ([] if rejected else actions)
    assert not reminders.notice["read"] and reminders.work["status"] == "WAITING_INPUT"


@pytest.mark.parametrize("lost", [False, True])
def test_merchant_follow_up_then_explicitly_resolves_the_original_complaint(handling, lost):
    command = "/v1/journeys/" + complaint.WORK + "/complain"
    sent, calls = [], []

    def dispatch(token, method, path, **options):
        assert token == "merchant"
        calls.append(path)
        if method == "POST":
            assert path == command
            sent.append((options["headers"]["HTTP_IDEMPOTENCY_KEY"], options["body"]))
        response = call(handling.app, method, path, token=token, **options)
        if method == "POST" and lost:
            assert response[0] == 200
            return 504, {}, {}
        return response

    _run_client(dict(scenario="complaint-merchant", work=complaint.WORK, now=complaint.NOW), dispatch)
    assert [body for key, body in sent] == [complaint.FOLLOW, complaint.RESOLVE]
    assert sent[0][0] and sent[1][0] and sent[0][0] != sent[1][0]
    assert calls == ["/v1/context", handling.path, command, handling.path, command, handling.path]
    assert [e["event_type"] for e in handling.applied] == ["Complaint.WAITING_CUSTOMER", "Complaint.RESOLVED"]


def test_traveler_contact(guest):
    work = guest.work["id"]
    original = "/v1/traveler/works/" + work
    requests = []

    def dispatch(token, method, path, **options):
        assert token == "guest"
        if method == "POST":
            assert path == original + "/human" and options["body"] == {"expected_epoch": 3}
            assert options["headers"]["HTTP_IDEMPOTENCY_KEY"]
        else:
            assert path in ("/v1/context", original)
        requests.append(path)
        return call(guest.app, method, path, token=token, **options)

    _run_client(dict(scenario="contact", work=work, now="2026-12-15T14:00:00+08:00"), dispatch)
    assert requests == ["/v1/context", original, original + "/human", original]
    assert [event.kind for event in guest.events] == ["REQUEST"]


@pytest.mark.parametrize("lost", [False, True])
def test_traveler_reopens_on_the_same_verified_order(dispute, lost):
    original = "/v1/traveler/works/" + complaint.WORK
    command = "/v1/journeys/" + complaint.WORK + "/complain"
    requests = []

    def dispatch(token, method, path, **options):
        assert token == "guest"
        if method == "POST":
            assert path == command and options["body"] == complaint.BODY
            assert options["headers"]["HTTP_IDEMPOTENCY_KEY"]
        requests.append(path)
        result = call(dispute.app, method, path, token=token, **options)
        if method == "POST" and lost:
            assert result[0] == 200
            return 504, {}, {}
        return result

    _run_client(dict(scenario="complaint", work=complaint.WORK, now=complaint.NOW), dispatch)
    assert requests == ["/v1/context", original, command, original]
    assert len(dispute.applied) == 1 and not dispute.events
    assert dispute.status == "REOPENED" and dispute.revision == 4


def test_traveler_rechecks_authorized_aftercare_in_the_original_order(aftercare):
    original = "/v1/traveler/works/" + complaint.WORK
    requests = []

    def dispatch(token, method, path, **options):
        assert token == "guest" and method == "GET"
        requests.append(path)
        result = call(aftercare.app, method, path, token=token, **options)
        if requests == ["/v1/context", original]:
            aftercare.authorized.remove(next(iter(aftercare.progress)))
        return result

    _run_client(dict(scenario="aftercare", work=complaint.WORK, now=complaint.NOW), dispatch)
    assert requests == ["/v1/context", original, original]
    assert not aftercare.events and not aftercare.applied


def test_traveler_consents_to_original_refund_after_merchant_review(refundable):
    state = refundable
    state.plan["decision"] = {"reason": "OVER_LIMIT"}
    state.approved = False
    path = "/v1/traveler/works/" + state.work
    status, order = state.view()
    assert status == 200 and "refund_preview" not in order
    state.approved = True
    requests = []

    def dispatch(token, method, target, **options):
        assert token == "guest"
        if target.endswith("/confirm"):
            assert set(options["body"]) == {"id", "revision", "payload_hash", "option"}
            assert options["body"]["option"] == "accept"
            assert options["headers"]["HTTP_X_APPROVAL_NONCE"] and options["headers"]["HTTP_IDEMPOTENCY_KEY"]
        requests.append(target)
        return call(state.app, method, target, token=token, **options)

    _run_client(dict(scenario="refund", work=state.work, now="2028-01-01T00:00:00Z"), dispatch)
    preview = state.view()[1]["refund_preview"]
    base = f"/v1/refunds/{preview['id']}/"
    assert requests == ["/v1/context", path, base + "challenge", base + "confirm", path]
    assert preview["consent_status"] == "ACCEPTED" and len(state.receipts) == 3
    state.route.provider.submit.assert_not_called()
    state.route.provider.lookup.assert_not_called()


def test_traveler_consents_to_revised_agency_package(monkeypatch):
    from tests.full_v1.application.test_booking import PACKAGE_NOW, WORK as PKG_WORK, build_package_harness

    state = build_package_harness(monkeypatch, offline=False)
    read_path = "/v1/traveler/works/" + PKG_WORK
    base = f"/v1/bookings/{PKG_WORK}/"
    challenge_path, confirm_path = base + "challenge", base + "confirm"
    requests, confirms = [], []
    revised = False

    def dispatch(token, method, target, **options):
        nonlocal revised
        assert token == "guest"
        requests.append(target)
        if target == confirm_path:
            headers = options.get("headers", {})
            assert set(options["body"]) == {"id", "revision", "payload_hash", "option"}
            assert options["body"]["option"] == "accept"
            assert headers.get("HTTP_X_APPROVAL_NONCE") and headers.get("HTTP_IDEMPOTENCY_KEY")
            confirms.append((headers["HTTP_X_APPROVAL_NONCE"], headers["HTTP_IDEMPOTENCY_KEY"], options["body"]))
        if not revised and len(confirms) == 1 and target == read_path and requests.count(read_path) == 3:
            state.revise_v2()
            revised = True
        return call(state.app, method, target, token=token, **options)

    _run_client(dict(scenario="package", work=PKG_WORK, now=PACKAGE_NOW.isoformat()), dispatch)
    assert requests == [
        "/v1/context", read_path, challenge_path, confirm_path, read_path,
        read_path, challenge_path, confirm_path, read_path,
    ]
    assert len(confirms) == 2
    assert confirms[0][0] != confirms[1][0]
    assert confirms[0][1] != confirms[1][1]
    assert len(state.approvals) == 2 and len(state.consents) == 2
    assert [c["target_revision"] for c in state.consents] == [1, 2]
    assert [c["target_hash"] for c in state.consents] == [confirms[0][2]["payload_hash"], confirms[1][2]["payload_hash"]]


@pytest.fixture
def traveler_chat(monkeypatch):
    from tests.full_v1.application.test_traveler_conversation import chat as make_chat
    return make_chat.__wrapped__(monkeypatch)


def test_traveler_conversation_python_to_node_round_trip(traveler_chat):
    chat = traveler_chat
    from tests.full_v1.application.test_traveler_conversation import NOW as CHAT_NOW

    base = f"/v1/traveler/works/{chat.work_id}"
    sent = []
    lost_ask = False

    def dispatch(token, method, path, **options):
        nonlocal lost_ask
        assert token == "guest"
        sent.append((method, path))
        status, data, headers = call(chat.app, method, path, token=token, **options)
        if method == "POST" and path.startswith(base + "/") and status == 200:
            chat.sync_revisions()
            if path == base + "/ask" and not lost_ask:
                lost_ask = True
                return 504, {}, {}
        return status, data, headers

    _run_client(dict(scenario="traveler-conversation", work=chat.work_id, now=CHAT_NOW), dispatch)
    assert lost_ask is True
    assert len(chat.events) == 5
    post_paths = [p for m, p in sent if m == "POST"]
    assert post_paths == [f"{base}/ask", f"{base}/correct", f"{base}/attach", f"{base}/resume"]


def test_traveler_verify_python_to_node_round_trip(traveler_chat):
    chat = traveler_chat
    from dataclasses import replace
    from services.application.traveler import CONTACT_VERIFY
    from tests.full_v1.application.test_traveler_conversation import CHALLENGE_ID, NOW as CHAT_NOW
    from tests.full_v1.authorization.test_identity_link import END, TENANT, ref

    READ = "traveler:work:read"
    # 初始撤銷連結，且僅具 CONTACT_VERIFY 能力；不換分身、不在 dispatch 塞 READ。
    chat.grants[READ].link["revoked_at"] = CHAT_NOW
    chat.session = replace(chat.session, capabilities=frozenset({CONTACT_VERIFY}))
    verified = False
    rechecked_after_open = False

    def verifier(c, ctx, *, challenge_id, code, key):
        nonlocal verified
        if code != "654321":
            return dict(status="FAILED")
        verified = True
        challenge = dict(
            schema_version="1.1", tenant_id=TENANT,
            challenge=ref(55) | {"id": challenge_id},
            conversation=ref(3), channel_identity=ref(5), subject=ref(4),
            method="OTP", issued_at=CHAT_NOW, verified_at=CHAT_NOW,
            expires_at=END, evidence_ref=ref(8),
        )
        expected = dict(conversation=ref(3), channel_identity=ref(5), subject=ref(4))
        # 由 verifier 建立／恢復有效連結並更新該旅客實際授權
        chat.grants[READ].link["revoked_at"] = None
        chat.grants[READ].link["challenge"] = challenge
        chat.grants[READ].link["identity"]["proof"] = challenge["evidence_ref"]
        chat.session = replace(chat.session, capabilities=frozenset({READ, CONTACT_VERIFY}))
        return dict(status="VERIFIED", challenge=challenge, expected=expected, work_id=chat.work_id)

    chat.verifier = verifier

    def dispatch(token, method, path, **options):
        nonlocal rechecked_after_open
        assert token == "guest"
        if method == "GET" and path == f"/v1/traveler/works/{chat.work_id}":
            if rechecked_after_open:
                chat.grants[READ].link["revoked_at"] = CHAT_NOW
            else:
                rechecked_after_open = True
        return call(chat.app, method, path, token=token, **options)

    _run_client(dict(scenario="traveler-verify", challengeId=CHALLENGE_ID, work=chat.work_id, now=CHAT_NOW), dispatch)
    assert verified is True and rechecked_after_open is True


def test_traveler_verify_interrupted_response_recovers_via_context(traveler_chat):
    chat = traveler_chat
    from dataclasses import replace
    from services.application.traveler import CONTACT_VERIFY
    from tests.full_v1.application.test_traveler_conversation import CHALLENGE_ID, NOW as CHAT_NOW
    from tests.full_v1.authorization.test_identity_link import END, TENANT, ref

    READ = "traveler:work:read"
    chat.grants[READ].link["revoked_at"] = CHAT_NOW
    chat.session = replace(chat.session, capabilities=frozenset({CONTACT_VERIFY}))
    dropped = False

    def verifier(c, ctx, *, challenge_id, code, key):
        challenge = dict(
            schema_version="1.1", tenant_id=TENANT,
            challenge=ref(55) | {"id": challenge_id},
            conversation=ref(3), channel_identity=ref(5), subject=ref(4),
            method="OTP", issued_at=CHAT_NOW, verified_at=CHAT_NOW,
            expires_at=END, evidence_ref=ref(8),
        )
        expected = dict(conversation=ref(3), channel_identity=ref(5), subject=ref(4))
        chat.grants[READ].link["revoked_at"] = None
        chat.grants[READ].link["challenge"] = challenge
        chat.grants[READ].link["identity"]["proof"] = challenge["evidence_ref"]
        chat.session = replace(chat.session, capabilities=frozenset({READ, CONTACT_VERIFY}))
        return dict(status="VERIFIED", challenge=challenge, expected=expected, work_id=chat.work_id)

    chat.verifier = verifier

    def dispatch(token, method, path, **options):
        nonlocal dropped
        assert token == "guest"
        status, data, headers = call(chat.app, method, path, token=token, **options)
        if method == "POST" and path == "/v1/traveler/verify" and status == 200 and not dropped:
            dropped = True
            return 504, {}, {}
        return status, data, headers

    _run_client(
        dict(scenario="traveler-verify-interrupted", challengeId=CHALLENGE_ID, work=chat.work_id, now=CHAT_NOW),
        dispatch,
    )
    assert dropped is True


@pytest.mark.parametrize(("role", "writable"), [
    ("MANAGER", True), ("MANAGER", False), ("OPERATOR", True), ("VIEWER", True),
])
def test_merchant_authorized_views(connection, role, writable):
    config, db, users, _ = connection
    db.role = role
    if not writable:
        users["Bearer merchant"] = replace(users["Bearer merchant"], capabilities=frozenset({"workbench:read"}))
    target = create_application(**config, member_login=login)

    def dispatch(token, method, path, **options):
        assert token == "merchant"
        if method == "POST":
            assert role == "MANAGER" and writable and options["headers"]["HTTP_IDEMPOTENCY_KEY"]
        result = call(target, method, path, token=token, **options)
        if path == "/v1/connection/pause" and result[0] == 200:
            db.pending = [("UNKNOWN", 1)]
        elif path == "/v1/connection" and db.pending:
            db.pending = []
        return result

    _run_client(dict(scenario="merchant", role=role, writable=writable, now=db.today.isoformat()), dispatch)
    if role == "MANAGER" and writable:
        assert [event[2] for event in db.events] == ["MEMBER", "MEMBER"]
        assert db.audit == ["PAUSE_PUBLICATION", "RESUME_PUBLICATION"]
    else:
        assert db.events == [] and db.audit == []


@pytest.mark.parametrize("mode", ["setup", "sync", "readonly", "denied"])
def test_merchant_onboarding(merchant, monkeypatch, mode):
    config, db, users = merchant
    if mode == "readonly":
        users["Bearer merchant"] = replace(users["Bearer merchant"], capabilities=frozenset({"workbench:read"}))
    elif mode == "denied":
        db.role = "OPERATOR"
    execute = db.execute

    def query(sql, params=()):
        if "FROM ragflow_document_sync" in sql:
            from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult
            return _FakeResult(rows=[])
        if "AND action='REHEARSE'" in sql:
            from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult, _unwrap
            tenant, channel = params
            rows = [(r[2], db.today, _unwrap(r[5])) for r in db.revisions
                    if r[0] == tenant and r[1] == channel and r[4] == "REHEARSE"]
            return _FakeResult(rows=sorted(rows, key=lambda row: row[0]))
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    target = create_application(**config)
    changes = []

    def dispatch(token, method, path, **options):
        assert token == "merchant"
        if path != "/v1/context":
            assert mode != "denied" and path.startswith("/v1/onboarding")
        if method == "POST":
            body = options["body"]
            assert path == "/v1/onboarding/commands" and set(body) == {"action", "channel", "expected_revision", "args"}
            assert options["headers"]["HTTP_IDEMPOTENCY_KEY"]
            changes.append(body["action"])
        return call(target, method, path, token=token, **options)

    _run_client(dict(scenario="onboarding", mode=mode), dispatch)
    if mode == "setup":
        assert changes == ["START", "CONFIRM_VERTICAL", "UNDERSTAND", "CONFIRM", *(["ADVANCE"] * 4), "REHEARSE"]
        assert [row[4] for row in db.revisions] == changes
        # 直呼未配置受管來源與舊版號須拒絕。
        for action in ("SOURCE", "RECONCILE_SOURCE"):
            st, err, _ = call(target, "POST", "/v1/onboarding/commands", token="merchant",
                              body=dict(action=action, channel="DIRECT", expected_revision=9, args={}))
            assert (st, err["code"]) == (422, "CAPABILITY_UNAVAILABLE")
        st, err, _ = call(target, "POST", "/v1/onboarding/commands", token="merchant",
                          body=dict(action="ADVANCE", channel="DIRECT", expected_revision=0, args={}))
        assert (st, err["code"]) == (400, "INVALID_REQUEST")
        # 驗證純自訂業態省略 work 時，後端併入草案欄位與補問；未組裝題庫前單獨測試。
        st, created, _ = call(target, "POST", "/v1/onboarding/commands", token="merchant",
                              body=dict(action="START", channel="WEB", expected_revision=0,
                                        args=dict(services=["dive"], description="潛水裝備與桌位")))
        assert st == 200 and created["revision"] == 1
        st, web_view, _ = call(target, "GET", "/v1/onboarding?channel=WEB", token="merchant")
        assert st == 200
        assert {"equipment", "table_availability"} <= set(web_view["work"])
        q_fields = {q["field"] for q in web_view["questions_to_ask"]}
        assert {"equipment", "table_availability"} <= q_fields
    elif mode == "sync":
        assert changes == ["START", "START", "CONFIRM_VERTICAL", "SYNC_VERTICAL"]
        assert [row[4] for row in db.revisions] == changes
    else:
        assert db.revisions == changes == []


@pytest.mark.parametrize("mode", ["matrix", "source-registered"])
def test_merchant_onboarding_custom_vertical_start_matrix(merchant, monkeypatch, mode):
    from services.onboarding.progress import ReadState, Scope, Source
    from services.onboarding.service import Onboarding
    from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult, _unwrap

    config, db, _ = merchant
    execute = db.execute

    def query(sql, params=()):
        if "FROM ragflow_document_sync" in sql:
            return _FakeResult(rows=[])
        if "AND action='REHEARSE'" in sql:
            tenant, channel = params
            rows = [(r[2], db.today, _unwrap(r[5])) for r in db.revisions
                    if r[0] == tenant and r[1] == channel and r[4] == "REHEARSE"]
            return _FakeResult(rows=sorted(rows, key=lambda row: row[0]))
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    if mode == "source-registered":
        reg = Source(
            Scope(TENANT, TENANT), "reg-dive-doc", "v1", db.today.isoformat(),
            "DIRECT", ReadState.READ, ("instructor", "seller"), (),
        )
        config = dict(config, onboarding=Onboarding({}, source_resolver=lambda *_: (reg,)))
    target = create_application(**config)
    changes = []

    def dispatch(token, method, path, **options):
        assert token == "merchant"
        if method == "POST":
            body = options["body"]
            assert path == "/v1/onboarding/commands"
            assert options["headers"]["HTTP_IDEMPOTENCY_KEY"]
            changes.append((body["channel"], body["action"], body["args"].get("work")))
        return call(target, method, path, token=token, **options)

    _run_client(dict(scenario="onboarding", mode=mode), dispatch)
    if mode == "matrix":
        assert changes == [
            ("DIRECT", "START", ["faq"]),
            ("LINE", "START", ["faq"]),
            ("DIRECT", "CONFIRM_VERTICAL", None),
            ("WEB", "START", ["faq"]),
            ("EMAIL", "START", ["faq"]),
        ]
        # 明確指定未包含於已確認版本的欄位，後端仍須回 400 且不建立新版本。
        st, err, _ = call(
            target, "POST", "/v1/onboarding/commands", token="merchant",
            body=dict(
                action="START", channel="OTA", expected_revision=0,
                args=dict(services=["dive"], work=["faq", "certification"], description="潛水證照"),
            ),
        )
        assert (st, err["code"]) == (400, "INVALID_REQUEST")
        st, ota_view, _ = call(target, "GET", "/v1/onboarding?channel=OTA", token="merchant")
        assert st == 200 and ota_view["revision"] == 0
    else:
        assert changes == [("DIRECT", "START", ["faq"])]
        st, view, _ = call(target, "GET", "/v1/onboarding?channel=DIRECT", token="merchant")
        assert st == 200
        assert view["work"] == ["faq", "equipment", "instructor", "seller"]
        assert set(view["verticals"]["dive"]["clarification_fields"]) == {"equipment", "instructor", "seller"}


def test_merchant_onboarding_store_switch_revocation_and_lost_response(stores, monkeypatch):
    from db.repository.full_v1 import store_transaction
    from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult

    repo = stores.config["repository"]
    monkeypatch.setattr(repo, "short_tx", lambda tenant: store_transaction(stores.db, tenant_id=tenant,
                        actor_id=ACTOR["actor_id"]))
    monkeypatch.setattr(repo, "list_proposal_cases", lambda tenant, actor: [])
    monkeypatch.setattr(repo, "list_works", lambda tenant: [])
    db = stores.db
    execute = db.execute

    def query(sql, params=()):
        if "FROM ragflow_document_sync" in sql:
            return _FakeResult(rows=[])
        if "AND action='REHEARSE'" in sql:
            return _FakeResult(rows=[])
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    lost = False
    posts = []
    onboard_reads = 0

    def dispatch(token, method, path, **options):
        nonlocal lost, onboard_reads
        assert token == "merchant"
        if not (path == "/v1/context" and method == "GET"):
            assert len(options["headers"]["HTTP_X_STORE_SNAPSHOT"]) == 64
        if path == "/v1/onboarding/commands" and method == "POST":
            posts.append((options["headers"]["HTTP_IDEMPOTENCY_KEY"], options["body"]))
            if not lost:
                lost = True
                return 504, {}, {}
        if path == "/v1/onboarding?channel=DIRECT" and method == "GET":
            onboard_reads += 1
            if onboard_reads == 6:
                del stores.roles[TENANT]
        return call(stores.target, method, path, token=token, **options)

    _run_client(dict(scenario="onboarding-switch-revoke", now=NOW), dispatch)
    assert lost and len(posts) == 2 and posts[0] == posts[1]
    assert [scope.principal.tenant_id for scope in stores.selected] == [OTHER, TENANT]


def test_merchant_connection_rebind_and_lost_response_round_trip(connection):
    config, db, _, base_connector = connection
    checked = db.today - timedelta(minutes=3)
    ts = checked.isoformat()
    transport = Mock(spec=ProviderTransport)

    def make_adapter(provider, doc):
        acct = ProviderAccount(TENANT, TENANT, CONN_ACCOUNT, "production", "v1", "api-1", ts)
        ref = provider_binding_evidence_ref(provider, doc, proof_ref="plain")
        caps = {op: replace(base_connector.describe_capability(op),
                            verification=replace(base_connector.describe_capability(op).verification,
                                                 checked_at=ts, sandbox_evidence=ref))
                for op in ("publication.update", "publication.read")}
        cfg = ProviderAdapterConfig(provider, acct, selected=True, official_api_document_ref=doc)
        return ControlledProviderAdapter(cfg, caps, transport=transport)

    config["onboarding"].connectors[CONN_ACCOUNT] = make_adapter("provider-a", "doc-a")
    db.evidence = {op: (checked, provider_binding_evidence_ref("provider-a", "doc-a", proof_ref="plain"))
                   for op in ("publication.read", "publication.update")}
    target = create_application(**config, member_login=login)
    pauses = []
    lost = False

    def dispatch(token, method, path, **options):
        nonlocal lost
        assert token == "merchant"
        if path == "/v1/connection/pause":
            pauses.append(options["headers"]["HTTP_IDEMPOTENCY_KEY"])
            if not lost:
                lost = True
                return 504, {}, {}
        if path == "/v1/connection/renew":
            config["onboarding"].connectors[CONN_ACCOUNT] = make_adapter("provider-a", "doc-b")
        return call(target, method, path, token=token, **options)

    _run_client(dict(scenario="connection-rebind", now=db.today.isoformat()), dispatch)
    assert lost and len(pauses) == 2 and pauses[0] == pauses[1]
    assert db.audit == ["PAUSE_PUBLICATION"]


@pytest.mark.parametrize("scheduled", [False, True])
def test_merchant_reviews_current_grant_and_remaining_allowance(rules, scheduled):
    target, db, _, authority = rules

    def dispatch(token, method, path, **options):
        result = call(target, method, path, token=token, **options)
        if path == "/v1/rules/preview":
            assert result[0] == 200 and result[1]["coverage"] == "SINGLE_EFFECTIVE_RULE"
        if path == "/v1/rules/save" and result[0] == 200:
            db.consumed = 1
            if scheduled:
                schedule_withdrawal(db, authority, next(iter(db.approvals)))
        return result

    _run_client(dict(scenario="rules", now=db.today.isoformat(), scheduled=scheduled), dispatch)
    assert len(db.approvals) == len(db.revoked) == len(db.decisions) == 1
    [approval_id] = db.approvals
    assert set(db.controls) == set(db.revoked) == {approval_id}
    expected = [(1, "PAUSE")] if scheduled else [(1, "PAUSE"), (2, "RESUME")]
    assert [(c["sequence"], c["action"]) for c in db.controls[approval_id]] == expected


def test_merchant_rules_overlapping_preview_and_stale_save(rules):
    target, db, _, authority = rules
    _, listing, _ = call(target, "GET", "/v1/rules")
    v1_draft, = listing["rules"]
    _, v1_preview, _ = call(target, "POST", "/v1/rules/preview", body=dict(
        rule=v1_draft["rule"], expected_version=v1_draft["version"]), headers={"HTTP_IDEMPOTENCY_KEY": "p1"})
    status, saved, _ = call(target, "POST", "/v1/rules/save", body=dict(
        rule=v1_preview["rule"], expected_version=v1_preview["version"],
        revision=v1_preview["revision"], payload_hash=v1_preview["payload_hash"]),
        headers={"HTTP_IDEMPOTENCY_KEY": "s1", "HTTP_X_APPROVAL_NONCE": v1_preview["nonce"]})
    assert status == 200
    v2_expiry = (db.today + timedelta(hours=4)).isoformat()
    v2_payload = dict(
        v1_draft["conditions"],
        root_business_key="policy:" + str(uuid4()),
        service_or_policy_version="availability-v2",
        expires_at=v2_expiry,
        manifest_items=[dict(v1_draft["conditions"]["manifest_items"][0], expires_at=v2_expiry)],
    )
    propose(db, authority, v2_payload, db.today)

    def dispatch(token, method, path, **options):
        assert token == "merchant"
        if path == "/v1/rules/save":
            schedule_withdrawal(db, authority, saved["approval_id"])
        return call(target, method, path, token=token, **options)

    _run_client(dict(scenario="rules-overlap", now=db.today.isoformat()), dispatch)
    assert len(db.approvals) == 1


def test_merchant_rules_conflict_pause_restores_sibling_rule_round_trip(rules):
    from services.authorization.repository import PostgresAuthorizationRepository
    from services.authorization.service import AuthorizationService

    target, db, _, authority = rules
    _, listing, _ = call(target, "GET", "/v1/rules")
    r1_draft, = listing["rules"]
    r1_id = r1_draft["rule"]
    r2_payload = dict(r1_draft["conditions"], root_business_key="policy:" + str(uuid4()))
    r2_id = propose(db, authority, r2_payload, db.today)["id"]
    repo = PostgresAuthorizationRepository(db, tenant_id=TENANT, authority=authority)
    svc = AuthorizationService(repo)
    for rid, key in ((r1_id, "conflict-a1"), (r2_id, "conflict-a2")):
        decision = repo.get_decision_latest(TENANT, rid)
        nonce = repo.issue_nonce(TENANT, rid, decision["revision"], decision["payload_hash"])
        svc.approve_decision(
            tenant_id=TENANT, decision_id=rid, expected_revision=decision["revision"], nonce_id=nonce,
            selected_option_id=decision["display_payload"]["approval_option_id"], approved_by=ACTOR,
            verified_actor_ref="session:seed", scope_manifest=decision["display_payload"]["manifest_items"],
            approved_at=db.today.isoformat(), idempotency_key="seed:" + key,
        )
    status, initial, _ = call(target, "GET", "/v1/rules")
    assert status == 200
    assert [(r["status"], r["actions"]) for r in initial["rules"]] == [
        ("CONFLICT", ["pause", "withdraw"]), ("CONFLICT", ["pause", "withdraw"]),
    ]

    def dispatch(token, method, path, **options):
        assert token == "merchant"
        return call(target, method, path, token=token, **options)

    _run_client(dict(scenario="rules-conflict", now=db.today.isoformat(), first=r1_id, second=r2_id), dispatch)
    assert len(db.approvals) == 2 and db.revoked == {}
    assert {aid: [(c["sequence"], c["action"]) for c in db.controls[aid]] for aid in db.approvals} == {
        aid: [(1, "PAUSE")] for aid in db.approvals
    }


def test_merchant_export_checks_source_and_displays_only_current_reference(merchant):
    target, db = configured_exports(merchant)

    def dispatch(token, method, path, **options):
        result = call(target, method, path, token=token, **options)
        if path == "/v1/settings" and db.events:
            db.consent[0] = (*db.consent[0][:-1], False)
            db.billing[1][1]["amount_minor_units"] = -400
        return result

    _run_client(dict(scenario="settings", now=db.today.isoformat()), dispatch)
    assert [item[2] for item in db.events] == ["EXPORT"]


@pytest.mark.parametrize("mode", ["own", "stale", "unverified"])
def test_merchant_notification_preference(merchant, monkeypatch, mode):
    target, db, _ = verified_preferences(merchant, monkeypatch)
    if mode == "unverified":
        db.contacts.clear()
    posts = []

    def dispatch(token, method, path, **options):
        assert token == "merchant"
        if method == "POST":
            assert mode != "unverified" and path == "/v1/settings/notifications"
            assert options["headers"]["HTTP_IDEMPOTENCY_KEY"]
            assert set(options["body"]) == {"expected_version", "change"}
            posts.append(options["body"]["change"])
            if mode == "stale":
                db.contacts.clear()
        result = call(target, method, path, token=token, **options)
        if mode == "stale" and method == "POST":
            assert result[0] == 409
        return result

    _run_client(dict(scenario="settings", preference=mode, now=db.today.isoformat()), dispatch)
    if mode == "own":
        assert posts == ["WITHDRAWN", "GRANTED"]
        assert [row[2] for row in db.events] == ["NOTIFICATION_GRANTED", "NOTIFICATION_WITHDRAWN"]
    else:
        assert posts == (["WITHDRAWN"] if mode == "stale" else []) and db.events == []


def test_merchant_three_groups_store_switch_and_revocation_round_trip(stores, monkeypatch):
    from db.repository.full_v1 import store_transaction
    from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult

    repo = stores.config["repository"]
    monkeypatch.setattr(repo, "short_tx", lambda tenant: store_transaction(stores.db, tenant_id=tenant,
                        actor_id=ACTOR["actor_id"]))
    monkeypatch.setattr(repo, "list_proposal_cases", lambda tenant, actor: [])
    monkeypatch.setattr(repo, "list_works", lambda tenant: [])
    db = stores.db
    execute = db.execute

    def query(sql, params=()):
        if "FROM source_account a" in sql:
            return _FakeResult(rows=[])
        return execute(sql, params)

    monkeypatch.setattr(db, "execute", query)
    conn_reads = 0

    def dispatch(token, method, path, **options):
        nonlocal conn_reads
        assert token == "merchant"
        if not (path == "/v1/context" and method == "GET"):
            assert len(options["headers"]["HTTP_X_STORE_SNAPSHOT"]) == 64
        if path == "/v1/connection" and method == "GET":
            conn_reads += 1
            if conn_reads == 4:
                del stores.roles[TENANT]
        return call(stores.target, method, path, token=token, **options)

    _run_client(dict(scenario="merchant-switch-revoke", now=NOW), dispatch)
    assert conn_reads == 4
    assert [scope.principal.tenant_id for scope in stores.selected] == [OTHER, TENANT]


@pytest.mark.parametrize("suite", CASES)
def test_node_suite(suite, capsys):
    """四套 Node 測試的現行版入口。案例全數收集且全部通過才算通過。"""
    run = run_suite(suite)
    with capsys.disabled():
        print(f"\n{suite}: {run.counts}")
    assert run.failures == {}


def _assert_same_shape(actual, expected, path):
    """逐層比對鍵。任一側目前是 None 的欄位沒有內層可比。"""
    if isinstance(actual, dict) and isinstance(expected, dict):
        assert set(actual) == set(expected), path
        for key in actual:
            _assert_same_shape(actual[key], expected[key], f"{path}.{key}")


def test_browser_fixture_matches_projection():
    """瀏覽器測試的合成 timeline 必須與正式投影同鍵，不得自創或漏掉欄位。"""
    script = ("const { Scenario } = await import(process.argv[1]);"
              "console.log(JSON.stringify(new Scenario().timeline()))")
    actual = json.loads(subprocess.run(["node", "--input-type=module", "-e", script, BROWSER_SERVER.as_uri()],
                                       capture_output=True, text=True, timeout=30, check=True).stdout)
    p = projected
    expected = p.project_workbench_timeline(
        p.make_mixed_thread_11(), viewer=p.full_operator(), environment="MOCK", now=p.NOW,
        lease=p.make_lease(state="HUMAN_ACTIVE", owner=p.ref(53), handoff_attempt=p.ref(901),
                           accepted_evidence=p.ref(902), connected_evidence=p.ref(903)),
        identity_link=p.make_identity_link(), active_case=p.ref(2), active_work=p.ref(73),
        recording_access=[p.valid_recording()])

    _assert_same_shape(actual, expected, "timeline")
    for kind, group in (("channel_type", "sessions"), ("event_type", "events"), ("operation", "operations")):
        samples = {}
        for item in expected[group]:
            samples.setdefault(item[kind], []).append(item)
        assert actual[group]
        for item in actual[group]:
            for sample in samples[item[kind]]:
                _assert_same_shape(item, sample, f"{group}.{item[kind]}")
            for link in item.get("evidence_links", ()):
                current = [link for sample in samples[item[kind]] for link in sample["evidence_links"]
                           if link["schema_version"] == "1.1"]
                _assert_same_shape(link, current[0], "evidence_link")


@pytest.mark.parametrize("index_state", ["PENDING", "LAGGING"])
def test_merchant_unindexed_withdraw_lost_response_preserves_check(merchant, monkeypatch, index_state):
    from tests.full_v1.application.test_merchant_knowledge import START, WRITE, knowledge

    config, h = knowledge(merchant, monkeypatch)
    target = create_application(**config)
    assert call(target, "POST", WRITE, body=START)[0] == 200
    doc_key = (h.tenant, h.source, h.target["revision"])
    h.db.doc_syncs[doc_key]["index_state"] = index_state
    h.db.doc_syncs[doc_key]["revoked_at"] = None
    phase = {"step": 0}

    def dispatch(token, method, path, **options):
        assert token == "merchant"
        if method == "POST" and path == "/v1/onboarding/commands":
            action = options["body"]["action"]
            if action == "WITHDRAW_SOURCE" and phase["step"] == 0:
                phase["step"] = 1
                return 503, {"code": "UNAVAILABLE"}, None
            result = call(target, method, path, token=token, **options)
            if action == "REPLAY_SOURCE" and phase["step"] == 1:
                assert result[0] == 200 and result[1]["source"]["status"] == "NOT_ELIGIBLE", result
                phase["step"] = 2
                # 模擬遠端/另一端已完成撤回並寫入 DELETED，再由 check-source 核實。
                h.db.doc_syncs[doc_key]["index_state"] = "DELETED"
                h.db.doc_syncs[doc_key]["revoked_at"] = merchant[1].today
                return result
            return result
        return call(target, method, path, token=token, **options)

    _run_client(dict(scenario="unindexed-withdraw-lost", index_state=index_state), dispatch)
    assert phase["step"] == 2


def test_browser_fixture_work_status_matches_formal_keys(followup):
    """合成工作詳情須與 Application._work() 的受管追蹤回應同鍵。"""
    followup.work["work_type"] = "BOOKING"
    status, formal, _ = call(followup.app, "GET", f"/v1/workbench/works/{WORK}/status")
    assert status == 200 and formal["work_id"] == WORK and formal["work_type"] == "BOOKING"
    script = (
        "const { Scenario, ID } = await import(process.argv[1]);"
        "console.log(JSON.stringify(new Scenario().respond('GET', `/v1/workbench/works/${ID.work}/status`).json));"
    )
    actual = json.loads(subprocess.run(["node", "--input-type=module", "-e", script, BROWSER_SERVER.as_uri()],
                                       capture_output=True, text=True, timeout=30, check=True).stdout)
    _assert_same_shape(actual, formal, "work.status")


def _support_trace(managed_store, monkeypatch, *, with_source=True):
    from services.application import recovery
    from tests.full_v1.application.test_merchant_connection import ACCOUNT
    from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult

    config, db, users = managed_store
    users["Bearer merchant"] = replace(users["Bearer merchant"], session_id=str(uuid4()))
    task, work, fee_id = str(uuid4()), str(uuid4()), str(uuid4())
    config = dict(config, threads=replace(config["threads"], authorize=lambda c, u, w, action: w == work and action == "work.trace"))
    target = create_application(**config)
    original = db.execute
    snapshot = {"quote": {"inventory_source": {"account": {"id": ACCOUNT}}}} if with_source else {}
    row = dict(id=task, work_id=work, tenant_id=TENANT, operation="booking.create", status="UNKNOWN",
               business_key="private", request_hash="a" * 64, request_snapshot=snapshot, revision=4, kind="ACTION",
               lease_until=None, next_run_at=None, deadline=None)
    monkeypatch.setattr(recovery, "recovery_backlog", lambda c, tenant_id: [
        dict(tenant_id=TENANT, work_id=work, task_id=task, operation="booking.create", status="UNKNOWN",
             deadline=db.today.isoformat())])
    monkeypatch.setattr(recovery, "get_execution_task", lambda c, tenant_id, task_id: row if task_id == task else None)
    monkeypatch.setattr(recovery, "assemble_trace", lambda c, tenant_id, task_id: dict(
        task_id=task, work_id=work, operation="booking.create", business_key="private", task_status="UNKNOWN",
        attempt_observations=[dict(attempt_no=1, attempt_kind="DISPATCH", observation_sequence=1,
                                   outcome="UNKNOWN", observed_at=db.today.isoformat())]) if task_id == task else None)

    def sql(query, params=()):
        if "FROM tenant WHERE organization_id IS NOT NULL" in query:
            return _FakeResult((TENANT, config["threads"].environment))
        if "SELECT 1 FROM store_membership m" in query:
            return _FakeResult((1,))
        if "FROM business_fee_charge" in query:
            return _FakeResult(rows=[(fee_id, "WORK_COMPLETED", "9007199254740993", "TWD", "iso4217-TWD")])
        return original(query, params)

    monkeypatch.setattr(db, "execute", sql)
    return target, db, task, work, (ACCOUNT if with_source else None)


def _support_ticket(managed_store, monkeypatch, *, checked_at=True):
    from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult

    config, db, users = managed_store
    ticket, log, execute = str(uuid4()), [], db.execute
    support = replace(users["Bearer merchant"], subject_kind="SUPPORT", session_id=str(uuid4()),
                      capabilities=frozenset({"support.inspect"}))
    users["Bearer service"] = support

    def sql(query, params=()):
        if "SELECT support_action" in query:
            if params[0] != ticket or "EXIT" in log:
                raise PermissionError
            log.append(params[1])
            stamp = db.today.isoformat() if checked_at else None
            return _FakeResult((dict(channel="OTA", checked_at=stamp, internal="hidden"),))
        return execute(query, params)

    monkeypatch.setattr(db, "execute", sql)
    target = create_application(**config)
    return target, db, ticket, log


def _reporting_period(managed_store, monkeypatch, active, *, same_currency=False):
    from db.repository import insight_repository
    from services.application.store import ReportingScope
    from services.insights import FxRate
    from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult

    config, db, _ = managed_store
    stamp = datetime.fromisoformat("2026-12-29T07:00:00+00:00")
    currency, scale = ("TWD", "partner-TWD") if same_currency else ("EUR", "iso-EUR")
    rate = FxRate(currency, scale, "TWD", "iso-TWD", "2.5", "quoted:1", "2026-12-01T00:00:00Z",
                  "2027-01-10T00:00:00Z" if active else db.today.isoformat())
    reporting = {TENANT: ReportingScope(db.case, "Asia/Taipei", "TWD", "iso-TWD", (rate,))}
    target = create_application(**dict(config, reporting=reporting))
    data = dict(orders=[], payments=[], refunds=[], attributions=[], settlements=[], costs=[])
    for currency, unit, amount in [("TWD", "iso-TWD", 20), (currency, scale, 31)]:
        oid = str(uuid4())
        data["orders"].append(dict(id=oid, created_at=stamp))
        data["payments"].append(dict(id=str(uuid4()), order_id=oid, currency=currency, currency_scale_ref=unit,
                                     captured_amount_minor_units=amount, created_at=stamp))
    data["costs"].append(dict(id=str(uuid4()), order_id=oid, cost_kind="fulfillment", cost_status="INCOMPLETE",
        amount_minor_units=None, currency=None, currency_scale_ref=None, occurred_at=stamp, outcome="FAILED",
        manual_remediation=True, evidence={"channel": "OTA", "thread_id": "private"}))
    orders = Mock(return_value=data)
    work = Mock(return_value=[
        dict(id=str(uuid4()), status="COMPLETED", created_at=t, principal={"actor_kind": "AI_AGENT"},
             completion_record={}, has_human_reply=True, has_verified_evidence=True,
             timing_payload=dict(external_wait_minutes=30, human_handling_minutes=3))
        for t in (stamp, db.today)])
    monkeypatch.setattr(insight_repository, "read_improvement_order_rows", orders)
    monkeypatch.setattr(insight_repository, "read_improvement_work_rows", work)
    monkeypatch.setattr(insight_repository, "read_improvement_case_rows", Mock(return_value=[]))
    original = db.execute

    def sql(query, params=()):
        if "FROM change_proposal p" in query:
            return _FakeResult(rows=[])
        return original(query, params)

    monkeypatch.setattr(db, "execute", sql)
    return target, db, rate, orders, work


@pytest.mark.parametrize("mode", ["assign", "readonly", "expired", "timeout", "advanced", "replay", "lagged"])
def test_improvement_views(merchant, monkeypatch, mode):
    _, db, _ = merchant
    target = create_application(**prepare_plan(merchant, monkeypatch))
    if mode == "readonly":
        db.role = "OPERATOR"

    earlier = None

    def dispatch(token, method, path, **options):
        nonlocal earlier
        assert token == "merchant"
        if method == "POST":
            assert mode != "readonly" and path == "/v1/metrics/plan"
            assert set(options["body"]) == {"option_id", "option_version", "objective"}
            if mode == "expired":
                db.access += 1
            if mode == "replay":
                from db.repository import insight_repository
                prior = call(target, method, path, token=token, body=options["body"],
                             headers={"HTTP_IDEMPOTENCY_KEY": "prior"})[1]
                work = db.works[prior["work_id"]]
                work["status"] = "CANCELLED"
                insight_repository.lock_launch_idempotency.return_value = (
                    insight_repository.record_launch_idempotency.call_args.kwargs)
                monkeypatch.setattr(insight_repository, "read_proposal_execution_state",
                    lambda conn, tenant_id, proposal_id: dict(work=work, proposal=db.proposals[proposal_id],
                        authorizations=[], tasks=[], decisions=list(db.decisions.values())))
        result = call(target, method, path, token=token, **options)
        if mode == "lagged" and path == "/v1/metrics":
            if not db.works:
                earlier = result
            elif earlier is not None:
                stale, earlier = earlier, None
                return stale
        if mode == "advanced" and method == "POST":
            assert result[1]["status"] == "WAITING_DECISION"
            db.works[result[1]["work_id"]]["status"] = "CANCELLED"
        return result

    _run_client(dict(scenario="improvement", mode=mode, now=db.today.isoformat()), dispatch)
    assert len(db.works) == len(db.proposals) == len(db.decisions) == int(
        mode in ("assign", "timeout", "advanced", "replay", "lagged"))
    if db.works:
        assert next(iter(db.works.values()))["objective"] == "減少旅客接送疑問"


@pytest.mark.parametrize("operation,mode,action,final", [
    ("booking.create", "normal", "reconcile", "DONE"),
    ("aftercare.refund", "normal", "reconcile", "WAITING"),
    ("publication.update", "normal", "reconcile", "DONE"),
    ("notification.send", "normal", "resend", "WAITING"),
    ("notification.send", "lagged", "resend", "WAITING"),
    ("notification.send", "timeout", "resend", "WAITING"),
    ("notification.send", "unknown", "reconcile", "UNKNOWN"),
    ("notification.send", "revoked", None, "FAILED"),
])
def test_original_operation_controls(connection, monkeypatch, operation, mode, action, final):
    target, db, task, _ = recovery_trace(connection[:3], monkeypatch, operation)
    previous = None
    if mode == "revoked":
        db.authorized = False
    if mode == "unknown":
        db.resent, db.operation["status"] = "RECONCILE", "UNKNOWN"

    def dispatch(token, method, path, **options):
        nonlocal previous
        assert token == "merchant"
        if method == "POST":
            assert action and path == "/v1/support/" + action
            assert options["body"] == {"task_id": task, "expected_revision": 4}
        result = call(target, method, path, token=token, **options)
        if mode == "lagged" and path == "/v1/support?task_id=" + task:
            if not db.effects:
                previous = result
            elif previous is not None:
                assert previous[1]["revision"] < result[1]["revision"]
                stale, previous = previous, None
                return stale
        return result

    _run_client(dict(scenario="recovery", mode=mode, action=action, final=final), dispatch)
    assert db.effects == ([] if mode in ("revoked", "unknown") else [(action, task, db.operation["business_key"])])
    assert len(db.audit) == int(mode != "revoked")


@pytest.mark.parametrize("scenario", [
    "metrics", "separate", "scale", "source-failed", "trace", "trace-no-source", "ticket", "ticket-unchecked",
])
def test_operational_views(managed_store, monkeypatch, scenario):
    initial = dict(scenario=scenario)
    if scenario in ("ticket", "ticket-unchecked"):
        target, _, initial["ticket"], log = _support_ticket(
            managed_store, monkeypatch, checked_at=scenario == "ticket")
    elif scenario in ("trace", "trace-no-source"):
        target, _, _, _, initial["account"] = _support_trace(
            managed_store, monkeypatch, with_source=scenario == "trace")
    else:
        target, _, _, orders, _ = _reporting_period(managed_store, monkeypatch, scenario != "separate",
                                                    same_currency=scenario == "scale")
        if scenario == "source-failed":
            orders.side_effect = TimeoutError
        elif scenario == "metrics":
            from db.repository import insight_repository

            cases = [
                dict(id=state, created_at=datetime.fromisoformat(stamp), channels=["OTA"],
                     next_step={"topic": topic, "resolution_state": state})
                for stamp, state, topic in (
                    ("2026-12-28T16:00:00Z", "RESOLVED", "接送"),
                    ("2026-12-31T15:59:59Z", "UNKNOWN", "接送"),
                    ("2026-12-31T16:00:00Z", "UNRESOLVED", "區間外"),
                )
            ]
            monkeypatch.setattr(insight_repository, "read_improvement_case_rows", Mock(return_value=cases))

    def dispatch(token, method, path, **options):
        assert token == ("service" if scenario in ("ticket", "ticket-unchecked") else "merchant")
        if method == "POST":
            assert scenario in ("ticket", "ticket-unchecked") and path == "/v1/support/inspect"
            assert options["body"] == {"approval_id": initial["ticket"]}
        return call(target, method, path, token=token, **options)

    _run_client(initial, dispatch)
    if scenario in ("ticket", "ticket-unchecked"):
        assert log == ["ENTER", "INSPECT", "EXIT"]


def test_booking_work_detail_displays_fees_and_scale(followup, monkeypatch):
    from tests.full_v1.onboarding.test_dynamic_vertical import _FakeResult

    followup.work["work_type"] = "BOOKING"
    fee_id = str(uuid4())
    fees = [dict(id=fee_id, usage_kind="WORK_COMPLETED", amount_minor_units="9007199254740993",
                 currency="TWD", currency_scale_ref="iso4217-TWD")]
    base_trace = followup.app._work_trace
    monkeypatch.setattr(followup.app, "_work_trace",
                        lambda context, work_id, **kw: dict(base_trace(context, work_id, **kw), fees=fees))
    original = followup.db.execute

    def sql(query, params=()):
        if "FROM escalation" in query:
            return _FakeResult(rows=[])
        return original(query, params)

    monkeypatch.setattr(followup.db, "execute", sql)

    def dispatch(token, method, path, **options):
        assert token == "merchant"
        return call(followup.app, method, path, token=token, **options)

    _run_client(dict(scenario="booking-fees", work=WORK), dispatch)
