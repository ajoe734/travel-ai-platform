"""旅客原單退款預覽、收據核對、批准條件與 UNKNOWN 原鍵查核（FV1-UI-TRAVELER）。

僅替換 PG 讀寫、身分連結與外部收款來源，實際呼叫 HTTP、Refunds、Aftercare 與 exception_approval。
"""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from psycopg.pq import TransactionStatus

from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from services.aftercare import service as aftercare
from services.application import refunds, traveler
from services.application.http import AuthenticatedContext, StaticSessionResolver, _HttpError
from services.application.threads import ThreadRuntime, create_application
from services.authorization.canonical_json import payload_hash
from services.workbench.errors import VersionConflictError
from services.workbench.repository import PostgresWorkbenchRepository
from tests.full_v1.application.test_http_entrypoint import call


def uid(index):
    return f"00000000-0000-4000-8000-{index:012d}"


TENANT, STAFF, GUEST, WORK, CASE, ORDER, PAYMENT, CONNECTOR, SESSION, PREVIEW, ACTION = map(uid, range(1, 12))
EMPLOYEE = AuthenticatedContext(TENANT, dict(actor_kind="EMPLOYEE", actor_id=STAFF), "MERCHANT_USER",
                                frozenset({"workbench:read", "workbench:write"}), session_id=uid(12))
CUSTOMER = AuthenticatedContext(TENANT, dict(actor_kind="CUSTOMER", actor_id=GUEST), "TRAVELER",
                                frozenset({"traveler:refund:confirm"}), session_id=SESSION)


def original():
    payment = dict(id=PAYMENT, environment="MOCK", collector="original", captured=1800)
    order = dict(tenant_id=TENANT, case_id=CASE, work_id=WORK, order_id=ORDER, payment=payment, revision=1)
    terms = dict(tenant_id=TENANT, order_id=ORDER, operation="REFUND", amount=1800, route=payment,
                 account="original", connector=CONNECTOR, subject=CUSTOMER.actor, item=uid(13),
                 policy_version="v1", expires_at="2030-01-01T00:00:00Z")
    return dict(order=order, source=terms, operation="REFUND", option="FULL", actor=STAFF, decision=None)


@pytest.fixture
def setup():
    conn = Mock()
    conn.info.transaction_status = TransactionStatus.IDLE
    repository = SimpleNamespace(_actor_id=STAFF, short_tx=lambda _: nullcontext(conn),
                                 _connection_factory=lambda: nullcontext(conn))
    threads = ThreadRuntime(None, lambda *_: True, "MOCK")
    route = refunds.RefundRoute(Mock(), Mock(), "MOCK", "original", CONNECTOR)
    service = refunds.Refunds(repository, threads, Mock(return_value=route), Mock())
    return conn, route, service


@pytest.fixture
def refundable(monkeypatch):
    """已收款的訂位及同案售後。僅替換 PG 讀寫、身分連結與原付款權威來源。"""
    conn, plan, booking = Mock(), original(), uid(20)
    plan["order"].update(currency="EUR", scale="iso4217-EUR")
    plan["order"]["payment"].update(transaction="private-transaction")
    plan["source"].update(fee=0)
    work = dict(tenant_id=TENANT, id=booking, case_id=CASE, principal=CUSTOMER.actor,
                work_type="BOOKING", status="COMPLETED", revision=4)
    session = replace(CUSTOMER, capabilities=CUSTOMER.capabilities | {"traveler:work:read"})
    state = SimpleNamespace(work=booking, plan=plan, receipts={}, active=True, captured=True, approved=True,
                            matched=True, changed=False,
                            route=refunds.RefundRoute(Mock(), Mock(), "MOCK", "original", CONNECTOR))

    def sql(query, params):
        row = Mock()
        if "FROM work_context" in query:
            row.fetchall.return_value = [(ORDER, "CONFIRMED", "CONFIRMED", "CAPTURED", False)]
        elif "JOIN refund r" in query:
            row.fetchall.return_value = []
        elif "FROM remedy_preview p" in query:
            row.fetchall.return_value = [(PREVIEW, plan, payload_hash(plan))]
            row.fetchone.return_value = plan, payload_hash(plan)
        elif "FROM order_record" in query:
            assert "private-transaction" in params
            row.fetchone.return_value = (1,) if state.captured else None
        elif "FROM idempotency_key_record" in query:
            row.fetchone.return_value = state.receipts.get(params)
        elif "INSERT INTO idempotency_key_record" in query:
            state.receipts[params[:4]] = (params[4], params[5].obj)
        elif "pg_advisory_xact_lock" not in query:
            pytest.fail(query)
        return row

    def check(conn, context, link, environment, *, work, case, principal, resource, purposes):
        if (case != CASE or principal != context.actor or resource != ORDER or
                (work, purposes) not in ((booking, {"traveler:work:read"}), (WORK, {"REFUND"})) or
                (work == WORK and not state.matched)):
            raise PermissionError
        return uid(40), SESSION

    conn.execute.side_effect = sql
    monkeypatch.setattr(traveler.work_repository, "get_work", lambda *_args, **_kw: work)
    monkeypatch.setattr(traveler, "check_traveler_binding", check)
    monkeypatch.setattr(refunds, "check_traveler_binding", check)
    monkeypatch.setattr(traveler.text, "load_text_thread_state", lambda *a, **kw: dict(sessions=[
        dict(session=dict(id=SESSION), conversation=dict(id=uid(41)), status="ACTIVE" if state.active else "CLOSED")],
        conversations=[dict(conversation=dict(id=uid(41)), channel_type="WEB")]))
    monkeypatch.setattr(refunds, "clock", lambda _: datetime(2028, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(refunds, "unchanged", lambda *_: not state.changed)
    monkeypatch.setattr(refunds, "approved", lambda *_: state.approved)
    repository = PostgresWorkbenchRepository(lambda: nullcontext(conn), actor_id=STAFF)
    monkeypatch.setattr(repository, "short_tx", lambda tenant: nullcontext(conn))
    state.app = create_application(
        sessions=StaticSessionResolver({"guest": session, "read": replace(session, capabilities={"traveler:work:read"})}),
        repository=repository, connector=OtaDelayedPublicationMock(), environment="MOCK",
        threads=ThreadRuntime(repository._connection_factory, lambda *_: True, "MOCK"),
        traveler_binding=lambda *_, purpose: dict(work_revision=4, purpose=purpose, conversation=dict(id=uid(41))),
        refund_source=lambda *args: state.route)
    state.view = lambda token="guest": call(state.app, "GET", "/v1/traveler/works/" + booking, token=token)[:2]
    return state


def test_traveler_rechecks_original_refund_without_issuing_a_nonce_on_read(refundable):
    state = refundable
    status, data = state.view()
    assert status == 200
    expected = dict(id=PREVIEW, order_id=ORDER, revision=1, amount=1800, fee=0, currency="EUR",
                    currency_scale_ref="iso4217-EUR", expires_at="2030-01-01T00:00:00Z",
                    payload_hash=payload_hash(state.plan), route="original", consent_status="PENDING")
    assert data["refund_preview"] == expected
    assert "refund_preview" not in state.view("read")[1]
    assert not state.receipts
    state.route.provider.submit.assert_not_called()
    state.route.provider.lookup.assert_not_called()


@pytest.mark.parametrize("invalid", ["active", "captured", "approved", "matched", "changed"])
def test_ineligible_refund_cannot_hide_the_separately_authorized_order(refundable, invalid):
    state = refundable
    if invalid == "approved":
        state.plan["decision"] = {"options": ["APPROVE_EXCEPTION", "KEEP_ORIGINAL"]}
    setattr(state, invalid, False if invalid != "changed" else True)
    status, data = state.view()
    assert status == 200 and data["order_ref"] == ORDER and "refund_preview" not in data


def test_worker_reloads_original_key_for_lookup_only(setup, monkeypatch):
    conn, route, service = setup
    plan = original()
    command = dict(id=ACTION, operation="REFUND", plan=plan, hash=payload_hash(plan),
                   key=aftercare.operation_key(plan["order"], "REFUND", plan["source"]))
    conn.execute.return_value.fetchall.return_value = [(PREVIEW, dict(binding_hash="verified"), ACTION, plan)]
    monkeypatch.setattr(refunds, "require_store_session", Mock())
    monkeypatch.setattr(refunds.full_v1, "store_transaction", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(aftercare.Aftercare, "reconcile", lambda self, c, tenant_id, action: (
        self._check_lookup(c, command, "UNKNOWN", "WAITING_EXTERNAL"),
        route.provider.lookup(command),
    ))
    route.provider.lookup.return_value = {"state": "PENDING"}
    assert service.consume(TENANT, context=EMPLOYEE) == 1
    restarted = refunds.Refunds(service.repository, service.threads, service.source, service.binding)
    assert restarted.consume(TENANT, context=EMPLOYEE) == 1
    assert [c.args[0]["key"] for c in route.provider.lookup.call_args_list] == [command["key"]] * 2
    route.provider.submit.assert_not_called()
    route.authority.current.assert_not_called()
    service.binding.assert_not_called()
    command["key"] = "substituted"
    with pytest.raises(PermissionError):
        service.consume(TENANT, context=EMPLOYEE)
    assert route.provider.lookup.call_count == 2


def _accepted(plan):
    return dict(tenant_id=TENANT, case_id={"tenant_id": TENANT, "id": CASE}, subject=CUSTOMER.actor,
                target_type="RemedyPreview", target_id=PREVIEW, target_revision=1,
                target_hash=payload_hash(plan), purpose="REFUND", confirmation_nonce_id=uid(80),
                evidence_ref=uid(81), issued_at="2028-01-01T00:00:00+00:00",
                expires_at=plan["source"]["expires_at"], method="TEXT_CONFIRMATION",
                response="EXPLICIT_ACCEPT", binding_hash="verified")


@pytest.mark.parametrize("change", [
    None, {"evidence_ref": " "}, {"tenant_id": uid(75)}, {"case_id": {"id": uid(76), "tenant_id": TENANT}},
    {"purpose": "CREDIT"}, {"target_type": "Quote"}, {"target_hash": "changed"}, {"target_id": uid(77)},
    {"target_revision": True}, {"subject": EMPLOYEE.actor}, {"response": "DECLINED"},
    {"confirmation_nonce_id": None}, {"issued_at": "invalid"}, {"expires_at": "2099-01-01T00:00:00Z"},
])
def test_damaged_consent_cannot_confirm_show_or_dispatch_a_refund(setup, monkeypatch, change):
    conn, route, service = setup
    plan = original()
    plan["order"].update(currency="EUR", scale="iso4217-EUR")
    plan["source"].update(fee=0)
    proof = {} if change is None else dict(_accepted(plan), **change)
    body = dict(id=PREVIEW, revision=1, payload_hash=payload_hash(plan), option="accept")
    nonce, key = uid(80), "same"
    conn.execute.return_value.fetchone.return_value = (payload_hash([body, nonce, key]), proof)
    review = refunds._Review(service, conn, CUSTOMER, PREVIEW, route.authority, plan, payload_hash(plan), "verified")
    monkeypatch.setattr(refunds, "clock", lambda _: datetime(2028, 1, 2, tzinfo=timezone.utc))
    monkeypatch.setattr(refunds, "unchanged", lambda *_: True)
    for step, request in (("summary", {}), ("confirm", body)):
        with pytest.raises(PermissionError):
            review.traveler(step, request, nonce, key)

    conn.execute.return_value.fetchall.return_value = [(PREVIEW, proof, None, plan)]
    monkeypatch.setattr(refunds, "require_store_session", Mock())
    monkeypatch.setattr(refunds.full_v1, "store_transaction", lambda *_args, **_kwargs: nullcontext())
    claim = Mock()
    monkeypatch.setattr(aftercare.Aftercare, "_claim", claim)
    assert service.consume(TENANT, context=EMPLOYEE) == 0
    claim.assert_not_called()
    route.provider.submit.assert_not_called()
    route.provider.lookup.assert_not_called()
    assert all("INSERT" not in query.args[0] for query in conn.execute.call_args_list)


@pytest.mark.parametrize("withdrawn", ["approval", "grant", None])
def test_dispatch_rechecks_after_waiting_for_claim_locks(setup, monkeypatch, withdrawn):
    conn, route, service = setup
    plan = dict(original(), decision={"reason": "OVER_LIMIT"})
    command = dict(id=ACTION, operation="REFUND", plan=plan, hash=payload_hash(plan),
                   key=aftercare.operation_key(plan["order"], "REFUND", plan["source"]))
    rows = [(PREVIEW, _accepted(plan), None, plan)]
    conn.execute.return_value.fetchall.return_value = rows
    monkeypatch.setattr(refunds, "require_store_session", Mock())
    monkeypatch.setattr(refunds.full_v1, "store_transaction", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(aftercare.Aftercare, "_claim", lambda *_: (command, ("attempt",)))
    monkeypatch.setattr(aftercare, "finish", lambda *_: {"state": "UNKNOWN"})
    monkeypatch.setattr(aftercare, "project_remedy", Mock())
    monkeypatch.setattr(refunds, "approved", Mock(side_effect=[True, withdrawn != "approval"]))
    monkeypatch.setattr(service, "_check", Mock(return_value="changed" if withdrawn == "grant" else "verified"))
    assert service.consume(TENANT, context=EMPLOYEE) == (0 if withdrawn else 1)
    if withdrawn:
        route.provider.submit.assert_not_called()
    else:
        route.provider.submit.assert_called_once_with(command)
    route.provider.lookup.assert_not_called()


@pytest.mark.parametrize("problem", [None, "no-decision", "no-approval", "other-item", "no-actor",
                                     "blank-verification", "role-withdrawn", "revoked"])
def test_refund_confirmation_needs_an_effective_approval_for_this_item(monkeypatch, problem):
    plan = dict(original(), decision={"options": ["APPROVE_EXCEPTION", "KEEP_ORIGINAL"]})
    digest = payload_hash(plan)
    current = dict(
        decision_type="AFTERCARE_EXCEPTION",
        work_id=dict(tenant_id=TENANT, id=WORK),
        target_revision=1,
        payload_hash=digest,
        display_payload=plan,
        requested_role="MERCHANT",
        options=[dict(option_id=o, description=refunds.OPTIONS[o]) for o in plan["decision"]["options"]],
        expires_at=plan["source"]["expires_at"],
        revision=2,
        selected_option_id="APPROVE_EXCEPTION",
        status="APPROVED",
    )
    monkeypatch.setattr(refunds.PostgresAuthorizationRepository, "get_decision_latest",
                        lambda _self, _tenant, _id: None if problem == "no-decision" else current)
    active = Mock(return_value=problem != "revoked")
    monkeypatch.setattr(aftercare.approvals, "approval_is_effective", active)
    now = datetime.fromisoformat("2028-01-01T00:00:00+00:00")
    source = Mock()
    source.permits.return_value = problem != "role-withdrawn"
    actor = {} if problem == "no-actor" else dict(EMPLOYEE.actor)
    verification = " " if problem == "blank-verification" else "manager-proof"
    item = uid(14) if problem == "other-item" else plan["source"]["item"]
    approval = (uid(15), now, None, actor, verification, [{"item_id": item}])
    conn = Mock()
    conn.execute.return_value.fetchone.side_effect = [(now,), None if problem == "no-approval" else approval]
    assert refunds.approved(conn, TENANT, source, PREVIEW, plan, digest) is (problem is None)
    if problem == "no-decision":
        conn.execute.assert_not_called()
    else:
        _, (tenant, target, saved_hash, policy, revision, payload) = conn.execute.call_args.args
        assert (tenant, target, saved_hash, policy, revision, payload.obj) == (
            TENANT, PREVIEW, digest, "v1", 2, plan)
    if problem in (None, "role-withdrawn", "revoked"):
        source.permits.assert_called_once_with(conn, actor, "retain_approval", ("manager-proof", PREVIEW, item))
    else:
        source.permits.assert_not_called()
    if problem in (None, "revoked"):
        active.assert_called_once_with(conn, tenant_id=TENANT, approval_id=uid(15), now=now.isoformat())
    else:
        active.assert_not_called()
