"""原工作重查及重開客訴。沿用正式身分檢核、客訴狀態轉移與原鍵，僅以記憶體替代資料列。"""
import json
from dataclasses import replace
from datetime import datetime
from unittest.mock import Mock

import pytest

from db.repository import remedy_repository
from services.application.complaints import ComplaintAccess
from services.application.threads import create_application
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.application.test_traveler_contact import guest
from tests.full_v1.authorization.test_identity_link import (
    Authority, END, NOW, TENANT, binding, identity_link, ref,
)

__all__ = ("guest",)
READ, REOPEN = "traveler:complaint:read", "traveler:complaint:reopen"
AFTERCARE = "traveler:aftercare:read"
CID, ORDER, WORK, ACTION = (ref(i)["id"] for i in (53, 9, 14, 54))
DUE = datetime.fromisoformat(END.replace("Z", "+00:00"))
BODY = dict(operation="REOPEN", complaint_id=CID, expected_revision=3, expected_due_at=DUE.isoformat(),
            reason="仍有其他扣款", evidence="對帳單有第二筆記錄", unresolved_items=["核對第二筆"])


@pytest.fixture
def dispute(guest, monkeypatch):
    g = guest
    g.session = replace(g.session, capabilities=g.session.capabilities | {READ, REOPEN})
    g.allowed.update({READ, REOPEN})
    for number, purpose in enumerate((READ, REOPEN)):
        scope = dict(purpose=purpose, identity_grant=ref(90 + number))
        g.scopes[purpose] = dict(binding(resource=53), **scope, environment="PRODUCTION")
        g.grants[purpose] = Authority(dict(identity_link(resource=53), **scope))
    g.deadline, g.bound, g.applied = DUE, True, []
    g.status, g.revision = "RESOLVED", 3
    g.resolution = dict(resolution_reason="第一筆已核對", internal="private-resolution")
    g.event = dict(resolution=g.resolution, actor="private-employee", evidence="private-proof")
    g.remedies = []
    g.progress = {}
    with g.config["threads"].connect() as conn:
        original = conn.execute.side_effect

    def sql(query, params=()):
        result = Mock()
        if "FROM complaint c" in query:
            assert "c.verification_state='VERIFIED'" in query and "x.ref_kind='ORDER'" in query
            assert params[:3] == (TENANT, CID, ref(13)["id"]) and params[4] == WORK
            result.fetchone.return_value = (
                g.status, g.revision, "扣款爭議", "核對差額", g.resolution, g.event) if g.bound and params[3] == ORDER else None
        elif "SELECT a.id::text,g.state" in query:
            assert params == (TENANT, CID, ref(13)["id"], ORDER, WORK)
            result.fetchall.return_value = g.remedies
        elif "SELECT a.state,t.next_run_at,n.state,r.state" in query:
            assert "n.evidence" in query
            result.fetchone.return_value = g.progress[params[1]]
        elif "SELECT current_setting(" in query:
            result.fetchone.return_value = TENANT, "read committed"
        elif "SELECT revision, status, resolution, verification_state FROM complaint" in query:
            assert params == (TENANT, CID)
            result.fetchone.return_value = g.revision, g.status, g.resolution, "VERIFIED"
        elif "event_type='Complaint.REOPENED'" in query:
            result.fetchone.return_value = None
        elif "SELECT id::text, state FROM remedy_action" in query:
            result.fetchall.return_value = []
        elif "SELECT clock_timestamp()" in query:
            result.fetchone.return_value = (datetime.fromisoformat(NOW.replace("Z", "+00:00")),)
        elif "UPDATE complaint SET status=" in query:
            status, resolution, tenant, cid, expected = params
            assert (tenant, cid, expected) == (TENANT, CID, g.revision)
            g.status, g.resolution, g.revision = status, json.loads(resolution) if resolution else None, expected + 1
            result.fetchone.return_value = (g.revision,)
        else:
            return original(query, params)
        return result

    def persist(_, **event):
        assert event["aggregate_id"] == CID and event["tenant_id"] == TENANT
        g.applied.append(event)
        g.event = event["payload"]

    conn.execute.side_effect = sql
    monkeypatch.setattr(remedy_repository, "append_outbox_event", persist)
    g.app = create_application(**g.config, complaint_deadline=lambda *args: g.deadline)
    g.post = lambda body=BODY, key="complaint-1": call(g.app, "POST", f"/v1/journeys/{WORK}/complain", token="guest",
        headers={"HTTP_IDEMPOTENCY_KEY": key}, body=body)[:2]
    return g


def test_read_and_reopen_same_complaint_once_without_marking_remedies_complete(dispute):
    g = dispute
    status, data = g.get()
    assert status == 200
    assert data["complaint"] == dict(id=CID, order_id=ORDER, revision=3, status="RESOLVED", claim="扣款爭議",
        expectation="核對差額", resolution_reason="第一筆已核對", channel="WEB", remedies=[],
        available_actions=["reopen"], reopen_due_at=DUE.isoformat())
    assert "private-" not in json.dumps(data)
    receipt = g.post()
    assert receipt == (200, dict(complaint_id=CID, revision=4, status="REOPENED"))
    assert g.post() == receipt and len(g.applied) == 1
    assert g.post(dict(BODY, reason="不同原因"))[0] == 400
    assert g.post(key="second-key")[0] == 409
    assert g.applied[0]["event_type"] == "Complaint.REOPENED"
    assert g.event["evidence"] == BODY["evidence"] and g.event["expected_revision"] == 3
    current = g.get()[1]["complaint"]
    assert current["status"] == "REOPENED" and current["revision"] == 4
    assert current["previous_resolution"] == "第一筆已核對" and current["reason"] == BODY["reason"]
    assert current["due_at"] == DUE.isoformat() and current["unresolved_items"] == BODY["unresolved_items"]
    assert current["available_actions"] == [] and "resolution_reason" not in current
    assert "evidence" not in current and "private-" not in json.dumps(current)
    assert not g.events


@pytest.mark.parametrize("denied", ["read", "action", "order", "expired", "channel", "closed", "grant", "subject"])
def test_grants_and_active_channel_must_bind_the_same_claim(dispute, denied):
    g = dispute
    if denied == "read":
        g.session = replace(g.session, capabilities=g.session.capabilities - {READ})
    elif denied == "action":
        g.allowed.remove(READ)
    elif denied == "order":
        g.bound = False
    elif denied == "expired":
        g.grants[READ].now = END
    elif denied == "channel":
        g.channel = "VOICE"
    elif denied == "closed":
        g.active = False
    elif denied == "grant":
        g.scopes[READ]["resource"] = ref(99)
    else:
        g.scopes[READ]["subject"] = ref(99)
    status, data = g.get()
    assert status == 200 and data["order_ref"] == ORDER and "complaint" not in data
    assert g.post()[0] == 403 and not g.applied


@pytest.mark.parametrize("denied", ["policy", "date", "status", "permission", "revoked", "grant", "canary", "ability"])
def test_read_alone_cannot_reopen(dispute, denied):
    g = dispute
    if denied == "policy":
        g.app = create_application(**g.config)
    elif denied == "date":
        g.deadline = datetime.fromisoformat(NOW.replace("Z", "+00:00"))
    elif denied == "status":
        g.status, g.resolution, g.event = "WAITING_CUSTOMER", None, dict(unresolved_items=["待核對"], due_at=END)
    elif denied == "permission":
        g.allowed.remove(REOPEN)
    elif denied == "revoked":
        g.grants[REOPEN].link["revoked_at"] = NOW
    elif denied == "grant":
        g.scopes[REOPEN]["resource"] = ref(45)
    elif denied == "canary":
        g.canary = False
    else:
        g.session = replace(g.session, capabilities=g.session.capabilities - {REOPEN})
    assert g.get()[1]["complaint"]["available_actions"] == []
    assert g.post()[0] in {403, 409, 422} and not g.applied


@pytest.mark.parametrize("change", [dict(order_id=ORDER), dict(expected_revision=True), dict(reason=" "),
    dict(evidence=""), dict(complaint_id=ref(19)["id"]), dict(operation="RESOLVE"), dict(unresolved_items=[]),
    dict(expected_revision=1), dict(expected_due_at=NOW), dict(unresolved_items=["x", "x"])])
def test_stale_complaint_or_changed_target_is_rejected(dispute, change):
    assert dispute.post(dict(BODY, **change))[0] in {400, 403, 409}
    assert not dispute.applied


def test_revoked_reopen_never_returns_old_receipt(dispute):
    assert dispute.post()[0] == 200
    dispute.allowed.remove(REOPEN)
    assert dispute.post()[0] == 403
    assert len(dispute.applied) == 1


def test_complaint_access_never_provides_remedy_authority(dispute):
    access = ComplaintAccess(dispute.session, dispute.config["threads"], ref(10)["id"], CID)
    with pytest.raises(PermissionError):
        access.current(None, dispute.session.actor, ORDER, "REFUND", "FULL")
    with pytest.raises(PermissionError):
        access.consent_ref(None, dispute.session.actor, "digest")
    with pytest.raises(PermissionError):
        access.confirmation(TENANT, "proof")


def test_independent_remedy_refund_credit_and_notice(dispute):
    g = dispute
    g.status, g.resolution, g.event = "RESOLVING", None, dict(due_at=END, unresolved_items=["匯差"])
    credit = ref(55)["id"]
    g.remedies = [(ACTION, None), (credit, "ACTIVE")]
    assert g.get()[1]["complaint"]["remedies"] == []
    threads = g.config["threads"]
    original = threads.authorize

    def authorize(conn, context, target, purpose):
        if purpose == "AFTERCARE_STATUS":
            return context == g.session and target in {ACTION, credit}
        return original(conn, context, target, purpose)

    g.config["threads"] = replace(threads, authorize=authorize)
    g.app = create_application(**g.config)
    for action, operation, delivery, refund in ((ACTION, "REFUND", "FAILED", "SUCCEEDED"),
                                                 (credit, "CREDIT_GRANT", "DELIVERED", None)):
        plan = dict(operation=operation, source=dict(owner="private-owner"))
        g.progress[action] = ("SUCCEEDED", None, delivery, refund, plan, False, {"receipt": "private-proof"})
    view = g.get()[1]["complaint"]
    assert view["status"] == "RESOLVING" and "resolution_reason" not in view
    assert view["unresolved_items"] == ["匯差"]
    assert view["remedies"] == [
        dict(operation="REFUND", state="SUCCEEDED", delivery="FAILED", refund="SUCCEEDED", next_run_at=None),
        dict(operation="CREDIT_GRANT", state="SUCCEEDED", delivery="DELIVERED", refund=None, next_run_at=None,
             credit="ACTIVE"),
    ]
    assert "private-" not in json.dumps(view) and not g.applied


@pytest.fixture
def aftercare(dispute):
    """同一原單的獨立異動，未授權的工作和客訴不能藉此讀取。"""
    g = dispute
    g.session = replace(g.session, capabilities=frozenset({"traveler:work:read", AFTERCARE}))
    scope = dict(purpose=AFTERCARE, identity_grant=ref(105))
    g.scopes[AFTERCARE] = dict(binding(resource=9), **scope, environment="PRODUCTION")
    g.grants[AFTERCARE] = Authority(dict(identity_link(resource=9), **scope))
    g.allowed = {AFTERCARE}
    g.work["status"] = "COMPLETED"
    g.active = False  # 查詢已發生的操作不接管或重開原會話。
    g.authorized = set()
    for number, (operation, status, notice) in enumerate((
            ("RESCHEDULE", "SUCCEEDED", "FAILED"), ("CANCEL", "UNKNOWN", None),
            ("RESEND", "FAILED", "FAILED"), ("IN_TRIP", "SUCCEEDED", "DELIVERED"))):
        action = ref(120 + number)["id"]
        plan = dict(operation=operation, source=dict(owner="private-owner", content_ref="private-voucher"))
        due = DUE if status == "UNKNOWN" else None
        proof = {"receipt": "private-proof"} if notice == "DELIVERED" else None
        g.progress[action] = (status, due, notice, None, plan, False, proof)
        g.authorized.add(action)
    threads = g.config["threads"]
    with threads.connect() as conn:
        original = conn.execute.side_effect

    def sql(query, params=()):
        if "FROM remedy_action a" in query and "a.complaint_id IS NULL" in query:
            assert "p.complaint_id IS NULL" in query and "p.order_id=%s" in query and "p.case_id=%s" in query
            assert "w.principal" in query and "t.request_snapshot" in query
            assert (TENANT, g.work["case_id"], ORDER) == params[:3]
            return Mock(fetchall=lambda: [(k,) for k in g.progress])
        return original(query, params)

    def authorize(conn, context, target, action):
        if action == "AFTERCARE_STATUS":
            return context == g.session and target in g.authorized
        return threads.authorize(conn, context, target, action)

    conn.execute.side_effect = sql
    g.config["threads"] = replace(threads, authorize=authorize)
    g.app = create_application(**g.config)
    return g


def test_original_order_separates_changes_and_notification_from_complaints(aftercare):
    g = aftercare
    status, data = g.get()
    assert status == 200 and data["status"] == "COMPLETED" and "complaint" not in data and "contact" not in data
    assert data["order"]["aftercare"] == [
        dict(operation="RESCHEDULE", state="SUCCEEDED", delivery="FAILED", next_run_at=None),
        dict(operation="CANCEL", state="UNKNOWN", delivery=None, next_run_at=DUE.isoformat()),
        dict(operation="RESEND", state="FAILED", delivery="FAILED", next_run_at=None),
        dict(operation="IN_TRIP", state="SUCCEEDED", delivery="DELIVERED", next_run_at=None),
    ]
    assert "private-" not in json.dumps(data)
    g.authorized.remove(ref(120)["id"])
    assert [r["operation"] for r in g.get()[1]["order"]["aftercare"]] == ["CANCEL", "RESEND", "IN_TRIP"]
    assert not g.applied and not g.events


@pytest.mark.parametrize("evidence", [None, {}, "invalid"])
def test_unproven_delivery_keeps_the_original_aftercare_result(aftercare, evidence):
    g = aftercare
    action = ref(123)["id"]
    g.progress[action] = (*g.progress[action][:-1], evidence)
    status, data = g.get()
    assert status == 200 and action in g.authorized
    assert data["order"]["aftercare"][-1] == dict(operation="IN_TRIP", state="SUCCEEDED", delivery=None,
                                                 next_run_at=None)
    assert not g.applied and not g.events


def test_service_and_complaint_access_are_independent(aftercare):
    g = aftercare
    g.active = True
    g.allowed.add(READ)
    g.session = replace(g.session, capabilities=g.session.capabilities | {READ})
    data = g.get()[1]
    assert data["complaint"]["remedies"] == [] and len(data["order"]["aftercare"]) == 4
    g.allowed.remove(READ)
    data = g.get()[1]
    assert "complaint" not in data and len(data["order"]["aftercare"]) == 4
    g.allowed = {READ}
    data = g.get()[1]
    assert data["complaint"]["id"] == CID and "aftercare" not in data["order"]


@pytest.mark.parametrize("deny", ["capability", "grant", "order", "work", "kind", "expired", "revoked", "channel", "action"])
def test_order_read_never_authorizes_unrelated_aftercare(aftercare, deny):
    g = aftercare
    if deny == "capability":
        g.session = replace(g.session, capabilities=frozenset({"traveler:work:read"}))
    elif deny == "grant":
        g.scopes.pop(AFTERCARE)
    elif deny == "order":
        g.scopes[AFTERCARE].update(resource=ref(77))
    elif deny == "work":
        g.scopes[AFTERCARE].update(work=ref(77))
    elif deny == "kind":
        g.work.update(work_type="SERVICE_REVISION")
    elif deny == "expired":
        g.grants[AFTERCARE].link.update(expires_at=NOW)
    elif deny == "revoked":
        g.grants[AFTERCARE].link.update(revoked_at=NOW)
    elif deny == "channel":
        g.allowed.clear()
    elif deny == "action":
        g.authorized.clear()
    status, data = g.get()
    assert status == 200 and data["order_ref"] == ORDER and "aftercare" not in data["order"]
    assert not g.events and not g.applied


FOLLOW = dict(operation="FOLLOW_UP", order_id=ORDER, complaint_id=CID, expected_revision=3,
              expected_due_at=DUE.isoformat(), waiting_for_customer=True, unresolved_items=["核對匯差"])
RESOLVE = dict(operation="RESOLVE", order_id=ORDER, complaint_id=CID, expected_revision=4,
               resolution_reason="已逐筆說明匯差", cleared_items=["核對匯差"])


@pytest.fixture
def handling(dispute, monkeypatch):
    """同份當事人主線，但商家登入、查閱、跟催與結案都是不同的授權。"""
    from contextlib import nullcontext
    from psycopg.pq import TransactionStatus

    g = dispute
    staff = ref(50)["id"]
    g.guest = g.session
    g.session = replace(g.session, subject_kind="MERCHANT_USER", actor=dict(actor_kind="EMPLOYEE", actor_id=staff),
        capabilities=frozenset({"workbench:read", "workbench:write"}), session_id=ref(49)["id"])
    g.role, g.status, g.resolution, g.event = "MANAGER", "CHECKING", None, {"evidence": "private"}
    g.blocker = None
    g.trace_refunds = []
    g.allowed = {"complaint.read", "complaint.follow_up", "complaint.resolve"}
    for number, purpose in enumerate(sorted(g.allowed)):
        scope = dict(purpose=purpose, identity_grant=ref(100 + number))
        g.scopes[purpose] = dict(binding(resource=53), **scope, environment="PRODUCTION")
        g.grants[purpose] = Authority(dict(identity_link(resource=53), **scope))

    def authorize(conn, context, target, action):
        return (target == WORK and action == "work.trace") or (target in (ref(10)["id"], CID) and action in g.allowed)

    repo = g.config["repository"]
    g.config["threads"] = replace(g.config["threads"], authorize=authorize)
    case = g.work["case_id"]
    work = dict(g.work, case_id=ref(13), objective="客訴處理")
    monkeypatch.setattr(repo, "get_work", lambda _, wid: work if wid == WORK else None)
    monkeypatch.setattr(repo, "get_work_row", lambda _, wid: work if wid == WORK else None)
    for name in ("list_tasks_for_work", "list_work_events", "list_evidence_for_work", "list_attempts_for_work"):
        monkeypatch.setattr(repo, name, lambda *a, **kw: [])
    monkeypatch.setattr(repo, "work_control_role", lambda *a: g.role)
    with g.config["threads"].connect() as conn:
        conn.info.transaction_status = TransactionStatus.IDLE
        conn.transaction.side_effect = nullcontext
        original = conn.execute.side_effect

    def sql(query, params=()):
        result = Mock()
        if query.startswith("SELECT to_jsonb(item)"):
            if "FROM complaint" in query:
                return [(dict(id=CID, order_id=ORDER, status=g.status, verification_state="VERIFIED"),)]
            if "FROM refund r" in query:
                assert params == {"tenant": TENANT, "case": case, "work": WORK}
                return [(dict(row, notification_evidence=proof) if "n.evidence" in query else dict(row),)
                        for row, proof in g.trace_refunds]
            return []
        if query.startswith("SELECT set_config"):
            return result
        if "FROM store_membership" in query:
            result.fetchone.return_value = (1,) if params[:2] == (TENANT, staff) and g.role in params[2] else None
        elif "SELECT w.case_id,w.status" in query:
            result.fetchone.return_value = case, g.work["status"], 3, 1, {}, "客訴處理", "BOOKING"
        elif "FROM thread_case" in query or "LEFT JOIN operation_schedule" in query:
            result.fetchall.return_value = []
        elif "SELECT id::text, state FROM remedy_action" in query:
            result.fetchall.return_value = [(ACTION, "PENDING" if g.blocker == "remedy" else "SUCCEEDED")]
        elif "SELECT remedy_action_id::text, state FROM refund" in query:
            result.fetchall.return_value = [(ACTION, "UNKNOWN")] if g.blocker == "refund" else []
        elif "FROM remedy_notification n" in query and "FOR UPDATE OF n" in query:
            assert params == (TENANT, CID)
            notification, proof = {
                "missing_notice": (None, None),
                "missing_evidence": ("DELIVERED", None),
                "delivery": ("PENDING", {"receipt": "accepted"}),
            }.get(g.blocker, ("DELIVERED", {"receipt": "private-notice"}))
            state = "PENDING" if g.blocker == "remedy" else "SUCCEEDED"
            result.fetchall.return_value = [(ACTION, state, "aftercare.refund", notification, proof)]
        else:
            return original(query, params)
        return result

    conn.execute.side_effect = sql
    g.app = create_application(**g.config, complaint_deadline=lambda *args: g.deadline)
    g.path = f"/v1/workbench/works/{WORK}/status"
    g.inspect = lambda: call(g.app, "GET", g.path, token="merchant")[:2]
    g.change = lambda body, key="follow-1": call(g.app, "POST", f"/v1/journeys/{WORK}/complain", token="merchant",
        headers={"HTTP_IDEMPOTENCY_KEY": key}, body=body)[:2]
    return g


@pytest.mark.parametrize("notice, proof, expected", [
    (None, None, None),
    ("PENDING", {"accepted": "private"}, "PENDING"),
    ("FAILED", None, "FAILED"),
    ("DELIVERED", None, None),
    ("DELIVERED", {}, None),
    ("DELIVERED", True, None),
    ("DELIVERED", "private", None),
    ("DELIVERED", ["private"], None),
    ("DELIVERED", {"receipt": "private"}, "DELIVERED"),
])
def test_journey_refund_keeps_result_and_only_reports_proven_delivery(handling, notice, proof, expected):
    g = handling
    refund = {"id": ACTION, "payment_id": ref(55)["id"], "state": "SUCCEEDED",
              "currency": "EUR", "amount_minor_units": 250}
    waiting = dict(refund, id=ref(56)["id"], state="UNKNOWN", notification=None)
    g.trace_refunds = [(dict(refund, notification=notice), proof), (waiting, None)]
    for path in (f"/v1/journeys/{WORK}/trace", g.path):
        status, view, _ = call(g.app, "GET", path, token="merchant")
        assert status == 200
        assert view["refunds"] == [dict(refund, notification=expected), waiting]
        assert "private" not in json.dumps(view)
    assert not g.applied


def test_follow_up_requires_an_explicit_resolution(handling):
    g = handling
    status, work = g.inspect()
    assert status == 200 and "private" not in json.dumps(work)
    trace = call(g.app, "GET", f"/v1/journeys/{WORK}/trace", token="merchant")[1]
    assert trace["complaints"] == [dict(id=CID, order_id=ORDER, status="CHECKING", verification_state="VERIFIED")]
    card, = work["complaints"]
    assert (card["work_id"], card["tenant_id"], card["order_id"]) == (WORK, TENANT, ORDER)
    assert card["available_actions"] == ["follow-up", "resolve"] and card["follow_up_due_at"] == DUE.isoformat()
    response = g.change(FOLLOW)
    assert response == (200, dict(complaint_id=CID, status="WAITING_CUSTOMER", revision=4))
    assert g.change(FOLLOW) == response and len(g.applied) == 1
    assert g.change(dict(FOLLOW, unresolved_items=["other"]))[0] == 400
    card, = g.inspect()[1]["complaints"]
    assert card["unresolved_items"] == ["核對匯差"] and card["status"] == "WAITING_CUSTOMER"
    assert g.change(dict(RESOLVE, cleared_items=[]), "close")[0] == 409
    assert g.change(dict(RESOLVE, expected_revision=3), "close")[0] == 409
    response = g.change(RESOLVE, "close")
    assert response == (200, dict(complaint_id=CID, status="RESOLVED", revision=5))
    assert g.change(RESOLVE, "close") == response and len(g.applied) == 2
    assert "customer_responded" not in g.event["resolution"]
    card, = g.inspect()[1]["complaints"]
    assert card["available_actions"] == [] and card["resolution_reason"] == RESOLVE["resolution_reason"]
    g.role = "OPERATOR"
    assert g.change(RESOLVE, "close")[0] == 403


@pytest.mark.parametrize("blocker", ["remedy", "refund", "delivery", "missing_notice", "missing_evidence"])
def test_pending_aftercare_stops_resolution_on_reread_and_execution(handling, blocker):
    g = handling
    assert g.change(FOLLOW)[0] == 200
    g.blocker = blocker
    card, = g.inspect()[1]["complaints"]
    assert card["available_actions"] == ["follow-up"] and card["pending_remedies"] is True
    assert g.change(RESOLVE, "close")[0] == 409
    assert g.status == "WAITING_CUSTOMER" and len(g.applied) == 1


@pytest.mark.parametrize("denied", ["read", "grant", "order", "active", "role", "write", "actor", "due", "config", "canary"])
def test_merchant_cannot_infer_complaint_authority_from_work(handling, denied):
    g = handling
    if denied == "read":
        g.allowed.remove("complaint.read")
    elif denied == "grant":
        g.grants["complaint.follow_up"].now = END
    elif denied == "order":
        g.bound = False
    elif denied == "active":
        g.active = False
    elif denied == "role":
        g.role = "VIEWER"
    elif denied == "write":
        g.session = replace(g.session, capabilities=frozenset({"workbench:read"}))
    elif denied == "actor":
        g.scopes["complaint.read"]["subject"] = ref(39)
    elif denied == "due":
        g.deadline = datetime.fromisoformat(NOW.replace("Z", "+00:00"))
    elif denied == "config":
        g.app = create_application(**g.config)
    else:
        g.canary = False
    status, data = g.inspect()
    assert status == 200 and all("follow-up" not in c["available_actions"] for c in data["complaints"])
    if denied in {"read", "order", "active", "role", "actor"}:
        assert not data["complaints"]
        assert not call(g.app, "GET", f"/v1/journeys/{WORK}/trace", token="merchant")[1]["complaints"]
    assert g.change(FOLLOW)[0] in {403, 409, 422}
    assert not g.applied


def test_merchant_cannot_redirect_updates_or_reopen_for_the_guest(handling):
    g = handling
    for change in [dict(order_id=ref(45)["id"]), dict(complaint_id=ref(55)["id"]), dict(amount=1),
                   dict(expected_due_at=NOW), dict(waiting_for_customer=1), dict(unresolved_items=[])]:
        assert g.change(dict(FOLLOW, **change))[0] in {400, 403, 409}
    assert g.change(BODY)[0] in {400, 403}
    assert not g.applied
    g.role = "OPERATOR"
    assert g.inspect()[1]["complaints"][0]["available_actions"] == ["follow-up"]
    assert g.change(FOLLOW)[0] == 200
    assert g.change(RESOLVE, "close")[0] == 403 and len(g.applied) == 1
