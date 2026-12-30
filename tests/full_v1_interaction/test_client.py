"""直接傳遞 fetch 內容至 FV1-APP WSGI 函式，沿用記憶體 repository，無網路服務。"""
from contextlib import nullcontext
from datetime import datetime
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
from uuid import uuid4

import pytest

from services.organization.context import ExecutionContext
from services.publication import schedule
from tests.full_v1.application.test_http_entrypoint import ACTOR, NOW, TENANT, app, call, managed_store, proposal
from tests.full_v1.application.test_managed_refunds import refundable
from tests.full_v1.application.test_store_selection import OTHER, stores
from tests.full_v1.application import test_traveler_complaint as complaint
from tests.full_v1.application.test_traveler_complaint import aftercare, dispute, handling
from tests.full_v1.application.test_traveler_contact import guest
from tests.full_v1.application.test_workspace import WORK, followup, reminders, workspace
from tests.full_v1.workbench import test_timeline_projection as projected
from tests.full_v1_application_views.test_external_result_consistency import CountingChannel, approve
from tests.full_v1_interaction.node_tap import CASES, run_suite

__all__ = ("aftercare", "dispute", "followup", "guest", "handling", "managed_store",
           "refundable", "reminders", "stores", "workspace")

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
