"""正式 app_role、工作歸屬、原單與旅客會話授權，僅登入與商家資料為合成。"""
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

import pytest

from db.repository import conversation_repository, db, full_v1, work_repository
from db.repository.full_v1 import thread_scope
from connectors.mocks.ota_delayed_publication import OtaDelayedPublicationMock
from services.aftercare.complaints import Complaints
from services.aftercare.service import Aftercare
from services.application.http import AuthenticatedContext, StaticSessionResolver
from services.application.threads import ThreadRuntime, create_application
from services.workbench.repository import PostgresWorkbenchRepository
from tests.db.full_v1_aftercare.test_application import Source
from tests.db.full_v1_application.test_application_postgres import _call
from tests.db.full_v1_authorization.test_identity_link_reader import END, _event, _prepared, _room, ref, scenario, uid

__all__ = ["scenario", "attach_booking_channel", "grant_for_work"]


def grant_for_work(conn, link, binding, *, work, resource, purpose):
    """同一位旅客另行授權指定工作、用途及原單。版本取自該次交易。"""
    tenant = binding["tenant_id"]
    current = dict(link, identity_grant=ref(tenant, uid()), purpose=purpose, resource=ref(tenant, resource),
                   challenge=dict(link["challenge"], challenge=ref(tenant, uid())))
    thread_scope.issue_grant(conn, current, session_id=binding["session"]["id"])
    row = work_repository.get_work(conn, tenant_id=tenant, work_id=work)
    assert row["principal"] == {"actor_kind": "CUSTOMER", "actor_id": binding["subject"]["id"]}
    return dict(binding, purpose=purpose, work=ref(tenant, work), work_revision=row["revision"],
                identity_grant=current["identity_grant"], resource=current["resource"])


@pytest.mark.parametrize("has_order", [True, False])
def test_traveler_work_needs_current_grant_for_this_store_and_principal(conn, scenario, app_database_url, has_order):
    actor, north, south = scenario
    tenant = north["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        link, binding = _prepared(conn, north)
        customer = dict(actor_kind="CUSTOMER", actor_id=binding["subject"]["id"])
        work_id = binding["work"]["id"]
        work_repository.create_work(conn, tenant_id=tenant, work_id=work_id, case_id=north["case"],
            work_type="BOOKING", objective="商家內部資料", completion_contract_version="v1",
            completion_conditions=[], principal=customer)
        if has_order:
            work_repository.create_work_context(conn, tenant_id=tenant, context_id=uid(),
                work_id=work_id, ref_kind="ORDER", target_id=north["order"], purpose="原訂單")

    session_id = binding["session"]["id"]
    session = AuthenticatedContext(tenant, customer, "TRAVELER", frozenset({"traveler:work:read"}),
                                   session_id=session_id)
    sessions = StaticSessionResolver(dict(
        guest=session, other=replace(session, actor=dict(customer, actor_id=uid())),
        south=replace(session, tenant_id=south["store"]), switched=replace(session, session_id=uid())))
    repo = PostgresWorkbenchRepository(lambda: db.connect(app_database_url), actor_id=actor)
    app = create_application(sessions=sessions, repository=repo, threads=None, environment="MOCK",
                             traveler_binding=lambda *_, purpose: binding if purpose == "traveler:work:read" else None, connector=OtaDelayedPublicationMock())
    path = "/v1/traveler/works/" + work_id
    # 原 BOOK 權限不能讀取旅客工作，單改目錄上的用途也不行。
    assert _call(app, path, "guest")[0] == 403
    binding.update(purpose="traveler:work:read", resource=ref(tenant, north["order"] if has_order else work_id))
    assert _call(app, path, "guest")[0] == 403
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        binding = grant_for_work(conn, link, binding, work=work_id, resource=binding["resource"]["id"],
                                 purpose="traveler:work:read")

    expected = dict(status="RUNNING", work_id=work_id, next_step="請依通知接續",
                    order_ref=north["order"] if has_order else None)
    if has_order:
        expected["order"] = dict(status="CONFIRMED", supplier_booking_status="CONFIRMED",
                                 payment_status="CAPTURED", refunds=[])
    assert _call(app, path, "guest") == (200, expected)
    assert _call(app, path, "other")[0] == 404
    assert _call(app, path, "south")[0] == 404
    assert _call(app, path, "switched")[0] == 403
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        full_v1.append_identity(conn, dict(link["identity"], status="REVOKED", revision=2,
                                           revocation=ref(tenant, uid())), case_id=north["case"])
    assert _call(app, path, "guest")[0] == 403


def _active_booking(conn, north):
    tenant = north["store"]
    link, binding = _prepared(conn, north)
    customer = dict(actor_kind="CUSTOMER", actor_id=binding["subject"]["id"])
    work, session, thread = (binding[key]["id"] for key in ("work", "session", "thread"))
    work_repository.create_work(conn, tenant_id=tenant, work_id=work, case_id=north["case"],
        work_type="BOOKING", objective="商家內部", completion_contract_version="v1",
        completion_conditions=[], principal=customer)
    attach_booking_channel(conn, north, binding, customer)
    return link, binding, customer, work, session, thread


def attach_booking_channel(conn, north, binding, customer):
    tenant = north["store"]
    session, thread = binding["session"]["id"], binding["thread"]["id"]
    account = conn.execute("SELECT account_id FROM channel_session WHERE tenant_id=%s AND id=%s",
                           (tenant, session)).fetchone()[0]
    event = _event(north, session=session, grant=binding["identity_grant"])
    event["actor"] = customer
    assert conversation_repository.append_event(conn, thread_id=thread, account_id=account,
        expected_revision=0, event=event) == "CREATED"
    thread_scope.append_lease(conn, dict(schema_version="1.1", tenant_id=tenant, thread=binding["thread"],
        owner=binding["owner"], owner_epoch=1, state="AI_ACTIVE", expires_at=END, handoff_attempt=None,
        accepted_evidence=None, connected_evidence=None), expected_epoch=0)


@pytest.mark.parametrize("blocked", [None, "other_session", "archived"])
def test_contact_requires_active_single_session_and_independent_work_grants(
        conn, scenario, app_database_url, blocked):
    actor, north, _ = scenario
    tenant = north["store"]
    scope = dict(tenant_id=tenant, actor_id=actor)
    read, contact, human = "traveler:work:read", "traveler:contact:read", "traveler:contact:human"
    with full_v1.store_transaction(conn, **scope):
        link, binding, customer, work, session, thread = _active_booking(conn, north)
        grants = {purpose: grant_for_work(conn, link, binding, work=work, resource=work, purpose=purpose)
                  for purpose in (read, contact)}
        if blocked == "other_session":
            _room(conn, north, thread=thread)
        elif blocked == "archived":
            conn.execute("UPDATE case_record SET status='ARCHIVED' WHERE tenant_id=%s AND id=%s",
                         (tenant, north["case"]))

    context = AuthenticatedContext(tenant, customer, "TRAVELER", frozenset({read, contact, human}), session_id=session)
    staff = AuthenticatedContext(tenant, dict(actor_kind="EMPLOYEE", actor_id=actor), "MERCHANT_USER",
                                 frozenset({"workbench:read", "workbench:write"}), session_id=uid())

    def connect():
        return db.connect(app_database_url)

    def authorize(conn, ctx, target, op):
        return target == thread and ((ctx == context and op in (contact, human)) or (ctx == staff and op == "claim"))

    def claims(conn, ctx, event):
        proof = dict(thread=event.thread, attempt=event.attempt, actor=event.actor, expected_epoch=2,
                     accepted=ref(tenant, uid()), connected=ref(tenant, uid()), outcome="CLAIMED")
        return "INBOX", proof["accepted"], proof["connected"], lambda *_: proof

    app = create_application(sessions=StaticSessionResolver({"guest": context, "staff": staff}), environment="MOCK",
        repository=PostgresWorkbenchRepository(connect, actor_id=actor), connector=OtaDelayedPublicationMock(),
        threads=ThreadRuntime(connect, authorize, "MOCK", claims=claims),
        traveler_binding=lambda *_, purpose: grants.get(purpose))
    path = "/v1/traveler/works/" + work

    def request(key):
        return _call(app, path + "/human", "guest", method="POST", body={"expected_epoch": 1},
                     headers={"HTTP_IDEMPOTENCY_KEY": key})

    assert request("first")[0] == 403
    with full_v1.store_transaction(conn, **scope):
        grants[human] = grant_for_work(conn, link, binding, work=work, resource=work, purpose=human)
    status, view = _call(app, path, "guest")
    assert status == 200
    if blocked:
        assert "contact" not in view and request("first")[0] == 403
        return
    assert view["contact"] == dict(status="AI_ACTIVE", owner_epoch=1, channel="WEB", available_actions=["human"])
    assert request("first") == request("first") == (200, dict(work_id=work, status="HUMAN_REQUESTED", owner_epoch=2))
    assert request("other")[0] == 409
    assert _call(app, path, "guest")[1]["contact"]["status"] == "HUMAN_REQUESTED"
    with full_v1.store_transaction(conn, **scope):
        assert conn.execute("""SELECT payload->>'kind',payload->'actor'->>'id' FROM outbox_event
            WHERE tenant_id=%s AND aggregate_id=%s AND event_type='Thread.LeaseEvent'""",
            (tenant, thread)).fetchall() == [("REQUEST", customer["actor_id"])]
    claim = "/v1/threads/" + thread + "/claim"
    action = dict(method="POST", body={"expected_epoch": 2}, headers={"HTTP_IDEMPOTENCY_KEY": uid()})
    assert _call(app, claim, "guest", **action)[0] == 403
    assert _call(app, claim, "staff", **action)[0] == 200
    assert _call(app, path, "guest")[1]["contact"]["status"] == "HUMAN_ACTIVE"
    with full_v1.store_transaction(conn, **scope):
        full_v1.append_identity(conn, dict(link["identity"], status="REVOKED", revision=2,
                                          revocation=ref(tenant, uid())), case_id=north["case"])
    assert request("first")[0] == 403


@pytest.mark.parametrize("operation,mismatch", [
    ("RESCHEDULE", None), ("CANCEL", None), ("RESEND", None),
    ("RESCHEDULE", "subject"), ("RESCHEDULE", "work"),
])
def test_original_order_only_reads_authorized_changes_for_the_same_traveler(
        conn, scenario, app_database_url, operation, mismatch):
    actor, north, _ = scenario
    tenant, order = north["store"], north["order"]
    read, progress = "traveler:work:read", "traveler:aftercare:read"
    allowed = set()

    class StoreAftercare(Aftercare):
        def _transaction(self, conn, tenant_id):
            return full_v1.store_transaction(conn, tenant_id=tenant_id, actor_id=actor)

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        link, binding, customer, work, session, thread = _active_booking(conn, north)
        work_repository.create_work_context(conn, tenant_id=tenant, context_id=uid(), work_id=work,
            ref_kind="ORDER", target_id=order, purpose="成交訂單")
        grants = {p: grant_for_work(conn, link, binding, work=work, resource=order, purpose=p)
                  for p in (read, progress)}
        other, service_work = dict(customer, actor_id=uid()), uid()
        work_repository.create_work(conn, tenant_id=tenant, work_id=service_work, case_id=north["case"],
            work_type="BOOKING", objective="原訂單售後", completion_contract_version="v1",
            completion_conditions=[], principal=other if mismatch == "work" else customer)
        owner, = conn.execute("SELECT current_owner->>'actor_id' FROM case_record WHERE tenant_id=%s AND id=%s",
                              (tenant, north["case"])).fetchone()
        source = Source(owner, conn)
        source.subject = other if mismatch == "subject" else customer
        source.changes.update(amount=0, available=True, new_slot="later", original_price=1800, new_price=1800,
            due_at="2020-01-01T00:00:00Z", purpose="SERVICE", channel="direct", content_ref="private-voucher",
            ticket=dict(issued=True, voucher_ref="private-voucher", allowed=[operation], state="UNUSED",
                        issuer_evidence="private-issuer"))
        source.replies = ["TIMEOUT", "SUCCEEDED"]
        service = StoreAftercare(source, source)
        source.approved = service.preview(conn, actor=owner, order_id=order, work_id=service_work,
                                          operation=operation, option="standard")

    context = AuthenticatedContext(tenant, customer, "TRAVELER", frozenset(grants), session_id=session)

    def authorize(tx, ctx, resource, action):
        return ctx == context and ((action == progress and resource == thread) or
                                   (action == "AFTERCARE_STATUS" and resource in allowed))

    def connect():
        return db.connect(app_database_url)

    app = create_application(sessions=StaticSessionResolver(dict(guest=context)), environment="MOCK",
        repository=PostgresWorkbenchRepository(connect, actor_id=actor), connector=OtaDelayedPublicationMock(),
        threads=ThreadRuntime(connect, authorize, "MOCK"), traveler_binding=lambda *_, purpose: grants.get(purpose))

    def view():
        status, data = _call(app, "/v1/traveler/works/" + work, "guest")
        assert status == 200 and data["order_ref"] == order and "private-" not in str(data)
        return data["order"]

    result = service.execute(conn, tenant_id=tenant, actor=owner, preview=source.approved["id"])
    assert result["state"] == "UNKNOWN"
    assert "aftercare" not in view()
    allowed.add(result["id"])
    if mismatch:
        assert "aftercare" not in view()
        assert [op for op, _ in source.calls] == ["submit"]
        return
    item, = view()["aftercare"]
    assert item["state"] == "UNKNOWN" and item["next_run_at"] and item["delivery"] is None
    assert service.reconcile(conn, tenant_id=tenant, action=result["id"])["state"] == "SUCCEEDED"
    current = view()
    assert current["aftercare"] == [dict(operation=operation, state="SUCCEEDED", next_run_at=None,
        delivery="DELIVERED" if operation == "RESEND" else "PENDING")]
    assert current["status"] == ("CANCELLED" if operation == "CANCEL" else "CONFIRMED")
    allowed.clear()
    assert "aftercare" not in view()
    assert [op for op, _ in source.calls] == ["submit", "lookup"] and len({k for _, k in source.calls}) == 1


def test_complaint_grant_rejects_other_resources_cases_and_stores(conn, scenario):
    from db.repository import case_repository

    actor, north, south = scenario
    staff = {"actor_kind": "EMPLOYEE", "actor_id": actor}
    case, another_case, local, foreign, unrelated = north["case"], uid(), uid(), uid(), uid()

    def intake(target, cid):
        service = Complaints(SimpleNamespace(permits=lambda tx, who, op, resource:
            who == staff and op == "INTAKE" and resource == target))
        service.intake(conn, actor=staff, case_id=target, complaint_id=cid,
                       claim="請協助", category="行程", expectation="查明原因", source="TEXT")

    # 另一店刻意沿用相同案件識別，仍不可授權給本店。
    for tenant, target, cid in ((south["store"], case, foreign), (north["store"], another_case, unrelated)):
        with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
            case_repository.create_case(conn, tenant_id=tenant, case_id=target, case_type="BOOKING",
                                        demand_revision=1, current_owner=staff, next_step={"summary": "核對行程"})
            intake(target, cid)

    with full_v1.store_transaction(conn, tenant_id=north["store"], actor_id=actor):
        link, binding, _, work, session, _ = _active_booking(conn, north)
        intake(case, local)
        for target in (case, work, north["order"], foreign, unrelated):
            with pytest.raises(PermissionError, match="resource"):
                grant_for_work(conn, link, binding, work=work, resource=target, purpose="complaint.read")
        for purpose in ("BOOK", "traveler:work:read", "complaint.delete"):
            with pytest.raises(PermissionError, match="resource"):
                grant_for_work(conn, link, binding, work=work, resource=local, purpose=purpose)
        grant_for_work(conn, link, binding, work=work, resource=local, purpose="complaint.read")
        full_v1.append_identity(conn, dict(link["identity"], status="REVOKED", revision=2,
                                           revocation=ref(north["store"], uid())), case_id=case)
        with pytest.raises(PermissionError, match="identity link"):
            grant_for_work(conn, link, binding, work=work, resource=local, purpose="complaint.resolve")
        assert conn.execute("""SELECT purpose,resource_id::text FROM session_grant
            WHERE tenant_id=%s AND session_id=%s AND purpose<>'BOOK'""",
            (north["store"], session)).fetchall() == [("complaint.read", local)]


def test_only_the_granted_verified_complaint_can_reopen_on_the_original_order(
        conn, scenario, app_database_url):
    actor, north, south = scenario
    tenant, order, case, complaint = north["store"], north["order"], north["case"], uid()
    scope = dict(tenant_id=tenant, actor_id=actor)
    read, detail, reopen = "traveler:work:read", "traveler:complaint:read", "traveler:complaint:reopen"
    staff = dict(actor_kind="EMPLOYEE", actor_id=actor)
    service = Complaints(SimpleNamespace(permits=lambda tx, who, purpose, target:
        who == staff and {"INTAKE": case, "VERIFY": (complaint, order), "RESOLVE": complaint}.get(purpose) == target))
    with full_v1.store_transaction(conn, **scope):
        link, binding, customer, work, session, thread = _active_booking(conn, north)
        work_repository.create_work_context(conn, tenant_id=tenant, context_id=uid(), work_id=work,
            ref_kind="ORDER", target_id=order, purpose="客訴原單")
        with pytest.raises(PermissionError, match="resource"):
            grant_for_work(conn, link, binding, work=work, resource=complaint, purpose=detail)
        service.intake(conn, actor=staff, case_id=case, complaint_id=complaint,
            claim="金額有出入", category="扣款", expectation="請核對", source="TEXT")
        grants = {p: grant_for_work(conn, link, binding, work=work, resource=target, purpose=p)
                  for p, target in ((read, order), (detail, complaint), (reopen, complaint))}

    def connect():
        return db.connect(app_database_url)

    context = AuthenticatedContext(tenant, customer, "TRAVELER", frozenset(grants), session_id=session)
    sessions = StaticSessionResolver(dict(guest=context, other=replace(context, tenant_id=south["store"])))

    def application():
        return create_application(sessions=sessions, environment="MOCK",
            repository=PostgresWorkbenchRepository(connect, actor_id=actor), connector=OtaDelayedPublicationMock(),
            threads=ThreadRuntime(connect, lambda _, ctx, tid, purpose:
                ctx == context and tid == thread and purpose in {detail, reopen}, "MOCK"),
            traveler_binding=lambda *_, purpose: grants.get(purpose),
            complaint_deadline=lambda *_: datetime.fromisoformat(END.replace("Z", "+00:00")))

    app = application()
    path = "/v1/traveler/works/" + work

    def post(current, body, key="original-reopen"):
        return _call(current, "/v1/journeys/" + work + "/complain", "guest", method="POST", body=body,
                     headers={"HTTP_IDEMPOTENCY_KEY": key})

    assert _call(app, path, "other")[0] in {403, 404}
    assert "complaint" not in _call(app, path, "guest")[1]
    with full_v1.store_transaction(conn, **scope):
        service.investigate(conn, actor=staff, complaint_id=complaint, expected_revision=1,
            order_id=order, merchant_statement="internal", facts=[], evidence="private-proof")
        service.transition(conn, actor=staff, complaint_id=complaint, operation="RESOLVE",
            expected_revision=2, resolution_reason="第一筆已核對", unresolved_items=[], customer_responded=True)
    status, data = _call(app, path, "guest")
    assert status == 200 and data["order_ref"] == order
    item = data["complaint"]
    assert item["status"] == "RESOLVED" and item["available_actions"] == ["reopen"]
    assert "internal" not in str(data) and "private-proof" not in str(data)
    body = dict(operation="REOPEN", complaint_id=item["id"], expected_revision=item["revision"],
                expected_due_at=item["reopen_due_at"], reason="另有扣款", evidence="第二筆明細",
                unresolved_items=["重複請款"])
    # 只更改目錄宣告，不能把原單的 grant 變成客訴查閱權，也不能用查閱權重開。
    original_read = grants[detail]
    grants[detail] = dict(original_read, identity_grant=grants[read]["identity_grant"])
    assert "complaint" not in _call(app, path, "guest")[1]
    assert post(app, body)[0] == 403
    grants[detail] = original_read
    original_reopen = grants[reopen]
    grants[reopen] = dict(original_reopen, identity_grant=grants[detail]["identity_grant"])
    assert _call(app, path, "guest")[1]["complaint"]["available_actions"] == []
    assert post(app, body)[0] == 403
    grants[reopen] = original_reopen
    assert post(app, dict(body, complaint_id=uid()))[0] == 403
    receipt = post(app, body)
    assert receipt == (200, dict(complaint_id=complaint, status="REOPENED", revision=4))
    assert post(application(), body) == receipt
    assert post(app, body, "another-key")[0] == 409
    updated = _call(app, path, "guest")[1]["complaint"]
    assert updated["status"] == "REOPENED" and updated["previous_resolution"] == "第一筆已核對"
    assert updated["unresolved_items"] == ["重複請款"] and not updated["available_actions"]
    with full_v1.store_transaction(conn, **scope):
        assert conn.execute("""SELECT status,revision,resolution FROM complaint
            WHERE tenant_id=%s AND id=%s""", (tenant, complaint)).fetchone() == ("REOPENED", 4, None)
        assert conn.execute("""SELECT sequence,payload->>'evidence' FROM outbox_event
            WHERE tenant_id=%s AND aggregate_id=%s AND event_type='Complaint.REOPENED'""",
            (tenant, complaint)).fetchall() == [(4, "第二筆明細")]


def test_traveler_conversation_messages_content_rls_and_verify_pg(conn, scenario, app_database_url, admin_database_url):
    """app_role + RLS：單一旅客驗身前 403、錯碼與無連結仍拒絕、正碼建立並讀回 identity_link/grant 後可讀本人工作；
    受管補件保留 EvidenceLink 與 internal 可見性；TRAVELER_SELF_REVIEW 與 CASE_REVIEW 隔離；撤銷後再拒絕。"""
    from hashlib import sha256
    from connectors.messaging.text import VerifiedTextAttachment
    from tests.db.full_v1_application.test_thread_content_pg import _authorize_event, _revoke_consent
    from services.application import traveler as traveler_mod
    from services.application.traveler import (
        CONTACT_MESSAGE, CONTACT_READ, CONTACT_VERIFY, ManagedTravelerAttachment,
        TRAVELER_CONTENT_PURPOSE, establish_verified_link,
    )

    assert not hasattr(traveler_mod, "ATTACHMENT_MEDIA_KINDS")

    actor, north, south = scenario
    tenant, case = north["store"], north["case"]
    scope = dict(tenant_id=tenant, actor_id=actor)
    read = "traveler:work:read"
    msg_1, msg_2, msg_3, msg_4, msg_5, msg_6 = (uid() for _ in range(6))
    challenge_id = uid()
    att_booking = uid()
    att_inquiry = uid()
    att_complaint = uid()
    att_other_user = uid()
    att_other_tenant = uid()
    att_wrong_scope = uid()
    att_other_case = uid()
    att_other_work = uid()
    att_historical = uid()
    att_identity_proof = uid()
    att_payment_proof = uid()
    att_bad_purpose_list = uid()
    att_bad_purpose_dict = uid()
    att_bad_visibility_list = uid()
    att_bad_visibility_mismatch = uid()
    att_missing = uid()

    with full_v1.store_transaction(conn, **scope):
        link, binding, customer, work, session, thread = _active_booking(conn, north)
        # 撤銷初始設定連結，確保單一旅客從未連結狀態開始驗身（不換預授權分身）。
        full_v1.append_identity(
            conn, dict(link["identity"], status="REVOKED", revision=2, revocation=ref(tenant, uid())),
            case_id=case,
        )

    def connect():
        return db.connect(app_database_url)

    def make_att(
        att_id, *, subject_id, purpose, visibility, media_kind="DOCUMENT", label="附件",
        tenant_id=tenant, case_id=case, work_id=work, scope_id=None, usage="ACTIVE",
    ):
        return ManagedTravelerAttachment(
            tenant_id=tenant_id, case_id=case_id, work_id=work_id, subject_id=subject_id, label=label,
            attachment=VerifiedTextAttachment(
                attachment_id=att_id,
                source_id=uid(),
                scope_id=tenant_id if scope_id is None else scope_id,
                evidence_ref_id=uid(),
                external_ref=f"upload:{att_id[:8]}",
                source_revision="v1",
                observed_at=END.replace("2099", "2026"),
                purpose=purpose,
                visibility=visibility,
                retention="RETAINED",
                payload_hash=sha256(att_id.encode("utf-8")).hexdigest(),
                media_kind=media_kind,
                content_ref_id=uid(),
                usage=usage,
            ),
        )

    bad_purpose_list_item = make_att(
        att_bad_purpose_list, subject_id=customer["actor_id"], purpose="BOOKING_DOCUMENT",
        visibility="internal", label="異常用途陣列",
    )
    object.__setattr__(bad_purpose_list_item.attachment, "purpose", [])
    bad_purpose_dict_item = make_att(
        att_bad_purpose_dict, subject_id=customer["actor_id"], purpose="BOOKING_DOCUMENT",
        visibility="internal", label="異常用途物件",
    )
    object.__setattr__(bad_purpose_dict_item.attachment, "purpose", {})
    bad_visibility_list_item = make_att(
        att_bad_visibility_list, subject_id=customer["actor_id"], purpose="BOOKING_DOCUMENT",
        visibility="internal", label="異常可見性陣列",
    )
    object.__setattr__(bad_visibility_list_item.attachment, "visibility", [])
    bad_visibility_mismatch_item = make_att(
        att_bad_visibility_mismatch, subject_id=customer["actor_id"], purpose="INQUIRY_ATTACHMENT",
        visibility="traveler_visible", label="可見性不符",
    )
    object.__setattr__(bad_visibility_mismatch_item.attachment, "purpose", "BOOKING_DOCUMENT")

    attachment_items = [
        make_att(att_booking, subject_id=customer["actor_id"], purpose="BOOKING_DOCUMENT",
                 visibility="internal", label="護照影本"),
        make_att(att_inquiry, subject_id=customer["actor_id"], purpose="INQUIRY_ATTACHMENT",
                 visibility="traveler_visible", label="行程補充"),
        make_att(att_complaint, subject_id=customer["actor_id"], purpose="COMPLAINT_EVIDENCE",
                 visibility="restricted", label="扣款截圖"),
        make_att(att_other_user, subject_id=uid(), purpose="INQUIRY_ATTACHMENT",
                 visibility="traveler_visible", label="他人文件"),
        make_att(att_other_tenant, subject_id=customer["actor_id"], tenant_id=south["store"],
                 purpose="BOOKING_DOCUMENT", visibility="internal", label="他店文件"),
        make_att(att_wrong_scope, subject_id=customer["actor_id"], scope_id=south["store"],
                 purpose="BOOKING_DOCUMENT", visibility="internal", label="跨店範圍"),
        make_att(att_other_case, subject_id=customer["actor_id"], case_id=uid(),
                 purpose="BOOKING_DOCUMENT", visibility="internal", label="他案文件"),
        make_att(att_other_work, subject_id=customer["actor_id"], work_id=uid(),
                 purpose="BOOKING_DOCUMENT", visibility="internal", label="他工作文件"),
        make_att(att_historical, subject_id=customer["actor_id"], usage="HISTORICAL_ONLY",
                 purpose="BOOKING_DOCUMENT", visibility="internal", label="歷史附件"),
        make_att(att_identity_proof, subject_id=customer["actor_id"], purpose="IDENTITY_PROOF",
                 visibility="restricted", label="身分證件"),
        make_att(att_payment_proof, subject_id=customer["actor_id"], purpose="PAYMENT_PROOF",
                 visibility="restricted", label="付款證明"),
        bad_purpose_list_item,
        bad_purpose_dict_item,
        bad_visibility_list_item,
        bad_visibility_mismatch_item,
    ]

    class AttachmentDirectory:
        def list_available(self, tx, ctx, *, work_id, case_id):
            return [*attachment_items, {"attachment_id": uid()}]

        def resolve(self, tx, ctx, *, work_id, case_id, attachment_id):
            return next(
                (i for i in attachment_items
                 if isinstance(i, ManagedTravelerAttachment) and i.attachment.attachment_id == attachment_id),
                None,
            )

    grants = {}
    state = dict(
        link=None, fake_unlinked_verify=False,
        readback_fail_after_write=False, subject_mismatch_after_write=False,
    )

    def sync_thread_rev():
        with full_v1.store_transaction(conn, **scope):
            rev, = conn.execute(
                "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                (tenant, thread),
            ).fetchone()
        for g in grants.values():
            g["thread_revision"] = rev

    def current_guest_caps():
        caps = {CONTACT_VERIFY}
        if read in grants:
            caps.add(read)
        if CONTACT_READ in grants:
            caps.add(CONTACT_READ)
        if CONTACT_MESSAGE in grants:
            caps.add(CONTACT_MESSAGE)
        return frozenset(caps)

    class DynamicSessions(StaticSessionResolver):
        def __init__(self):
            super().__init__({})

        def resolve(self, authorization):
            if authorization == "Bearer guest":
                return AuthenticatedContext(tenant, customer, "TRAVELER", current_guest_caps(), session_id=session)
            if authorization == "Bearer other":
                return AuthenticatedContext(south["store"], customer, "TRAVELER", current_guest_caps(), session_id=session)
            return None

    def verifier(tx, ctx, *, challenge_id: str, code: str, key: str):
        if code != "654321":
            return dict(status="FAILED")
        now_iso = tx.execute("SELECT clock_timestamp()").fetchone()[0].isoformat()
        challenge = dict(
            schema_version="1.1",
            tenant_id=tenant,
            challenge=ref(tenant, challenge_id),
            conversation=binding["conversation"],
            channel_identity=binding["channel_identity"],
            subject=binding["subject"],
            method="OTP",
            issued_at=now_iso,
            verified_at=now_iso,
            expires_at=END,
            evidence_ref=ref(tenant, uid()),
        )
        expected = dict(
            conversation=binding["conversation"],
            channel_identity=binding["channel_identity"],
            subject=binding["subject"],
        )
        if state["fake_unlinked_verify"]:
            return dict(status="VERIFIED", challenge=challenge, expected=expected, work_id=work)
        new_link_id = uid()
        primary_link, issued = establish_verified_link(
            tx, tenant_id=tenant, environment="MOCK", case_id=case, work_id=work,
            thread_id=thread, session_id=session,
            conversation_id=binding["conversation"]["id"],
            channel_identity_id=binding["channel_identity"]["id"],
            subject_id=binding["subject"]["id"],
            link_id=new_link_id,
            challenge=challenge,
            grants={read: work, CONTACT_READ: work, CONTACT_MESSAGE: work},
            expires_at=END,
        )
        if state["readback_fail_after_write"]:
            # 刻意不暴露 grants[read] 使讀回失敗，verify_identity 必須回滾已寫入的連結與授權
            return dict(status="VERIFIED", challenge=primary_link["challenge"], expected=expected, work_id=work)
        if state["subject_mismatch_after_write"]:
            other_expected = dict(expected, subject=ref(tenant, uid()))
            return dict(status="VERIFIED", challenge=primary_link["challenge"], expected=other_expected, work_id=work)
        state["link"] = primary_link
        grants.update(issued)
        return dict(status="VERIFIED", challenge=primary_link["challenge"], expected=expected, work_id=work)

    threads = ThreadRuntime(
        connect,
        lambda _, ctx, tid, purpose: (
            ctx.tenant_id == tenant and ctx.actor == customer and ctx.session_id == session
            and tid == thread and purpose in {CONTACT_READ, CONTACT_MESSAGE}
        ),
        "MOCK",
        retain_until=lambda *_: datetime.fromisoformat(END.replace("Z", "+00:00")),
    )
    app = create_application(
        sessions=DynamicSessions(), environment="MOCK",
        repository=PostgresWorkbenchRepository(connect, actor_id=actor),
        connector=OtaDelayedPublicationMock(),
        threads=threads,
        traveler_binding=lambda *_, purpose: grants.get(purpose),
        traveler_verifier=verifier,
        traveler_attachments=AttachmentDirectory(),
    )
    base = f"/v1/traveler/works/{work}"

    # 1. 同一旅客驗身前：GET/ask 皆 403；錯碼仍 403；未寫入連結的假 VERIFIED 仍被讀回拒收
    assert _call(app, base, "guest")[0] == 403
    assert _call(app, f"{base}/ask", "guest", method="POST", body=dict(message="hi"),
                 headers={"HTTP_IDEMPOTENCY_KEY": uid()})[0] == 403
    assert _call(app, "/v1/traveler/verify", "guest", method="POST",
                 body=dict(challenge_id=challenge_id, code="000000"),
                 headers={"HTTP_IDEMPOTENCY_KEY": "v-fail"}) == (
        200, dict(status="FAILED", challenge_id=challenge_id),
    )
    assert _call(app, base, "guest")[0] == 403

    state["fake_unlinked_verify"] = True
    st_fake, res_fake = _call(app, "/v1/traveler/verify", "guest", method="POST",
                              body=dict(challenge_id=challenge_id, code="654321"),
                              headers={"HTTP_IDEMPOTENCY_KEY": "v-fake"})
    assert st_fake == 200 and res_fake == dict(status="FAILED", challenge_id=challenge_id)
    assert _call(app, base, "guest")[0] == 403
    state["fake_unlinked_verify"] = False

    # F10: verifier 寫入後讀回失敗／主體不符，交易必須回滾，identity_link 與 session_grant 筆數不變
    def verify_counts():
        with full_v1.store_transaction(conn, **scope):
            return (
                conn.execute("SELECT count(*) FROM identity_link WHERE tenant_id=%s", (tenant,)).fetchone()[0],
                conn.execute("SELECT count(*) FROM session_grant WHERE tenant_id=%s", (tenant,)).fetchone()[0],
            )

    counts_before = verify_counts()
    state["readback_fail_after_write"] = True
    st_rb, res_rb = _call(app, "/v1/traveler/verify", "guest", method="POST",
                          body=dict(challenge_id=challenge_id, code="654321"),
                          headers={"HTTP_IDEMPOTENCY_KEY": "v-rb-fail"})
    assert (st_rb, res_rb) == (200, dict(status="FAILED", challenge_id=challenge_id))
    assert verify_counts() == counts_before
    state["readback_fail_after_write"] = False

    state["subject_mismatch_after_write"] = True
    st_mm, res_mm = _call(app, "/v1/traveler/verify", "guest", method="POST",
                          body=dict(challenge_id=challenge_id, code="654321"),
                          headers={"HTTP_IDEMPOTENCY_KEY": "v-subj-mm"})
    assert (st_mm, res_mm) == (200, dict(status="MISMATCH", challenge_id=challenge_id))
    assert verify_counts() == counts_before
    state["subject_mismatch_after_write"] = False

    # 2. 正碼驗身於同一交易建立並讀回 identity_link / session_grant，同一旅客立即可讀本人工作
    from services.application.traveler import derived_grant_challenge_id
    st, v_res = _call(app, "/v1/traveler/verify", "guest", method="POST",
                      body=dict(challenge_id=challenge_id, code="654321"),
                      headers={"HTTP_IDEMPOTENCY_KEY": "v-ok"})
    assert st == 200 and v_res["status"] == "VERIFIED" and v_res["work_id"] == work
    with full_v1.store_transaction(conn, **scope):
        assert conn.execute(
            "SELECT status, revision FROM identity_link WHERE tenant_id=%s AND id=%s ORDER BY revision DESC LIMIT 1",
            (tenant, state["link"]["identity"]["link"]["id"]),
        ).fetchone() == ("VERIFIED", 1)
        grant_challenges = dict(conn.execute(
            "SELECT purpose, challenge_id::text FROM session_grant WHERE tenant_id=%s AND link_id=%s",
            (tenant, state["link"]["identity"]["link"]["id"]),
        ).fetchall())
        assert grant_challenges == {
            read: challenge_id,
            CONTACT_READ: derived_grant_challenge_id(tenant, challenge_id, CONTACT_READ),
            CONTACT_MESSAGE: derived_grant_challenge_id(tenant, challenge_id, CONTACT_MESSAGE),
        }
    counts_after_ok = verify_counts()
    # F11: 同一挑戰重送須回可判讀 VERIFIED，不得 500 也不得建立第二份連結或授權
    st_re, v_re = _call(app, "/v1/traveler/verify", "guest", method="POST",
                        body=dict(challenge_id=challenge_id, code="654321"),
                        headers={"HTTP_IDEMPOTENCY_KEY": "v-ok-replay"})
    assert st_re == 200 and v_re["status"] == "VERIFIED" and v_re["work_id"] == work
    assert v_re["verified_at"] == v_res["verified_at"]
    assert verify_counts() == counts_after_ok
    st_get, view = _call(app, base, "guest")
    assert st_get == 200 and [a["attachment_id"] for a in view["contact"]["attachments"]] == [
        att_booking, att_inquiry, att_complaint,
    ]

    # 3. 提問、NUL 400、同鍵重播、同鍵異內容衝突隔離
    ask_body = dict(message="請問含機場接送嗎？")
    assert _call(app, f"{base}/ask", "guest", method="POST", body=dict(message="hi\x00x"),
                 headers={"HTTP_IDEMPOTENCY_KEY": uid()})[0] == 400
    st, ask_res = _call(app, f"{base}/ask", "guest", method="POST", body=ask_body,
                        headers={"HTTP_IDEMPOTENCY_KEY": msg_1})
    assert st == 200 and ask_res == dict(
        work_id=work, event_id=msg_1, action="ask", outcome="CREATED", channel="WEB",
    )
    sync_thread_rev()
    st_dup, dup_res = _call(app, f"{base}/ask", "guest", method="POST", body=ask_body,
                            headers={"HTTP_IDEMPOTENCY_KEY": msg_1})
    assert st_dup == 200 and dup_res["outcome"] == "DUPLICATE"
    st_conf, _ = _call(app, f"{base}/ask", "guest", method="POST", body=dict(message="異內容"),
                       headers={"HTTP_IDEMPOTENCY_KEY": msg_1})
    assert st_conf == 409
    with full_v1.store_transaction(conn, **scope):
        assert conn.execute(
            "SELECT count(*) FROM inbox_event_conflict WHERE tenant_id=%s", (tenant,),
        ).fetchone()[0] == 1

    # 4. 更正、受管補件（非法 purpose 型別/值回 400 零寫入；拒絕查無／他人／跨租戶／異常資料／用途不符回 403 零寫入；
    #    三種合法用途可讀回、同鍵重播 DUPLICATE、同鍵異內容 409）與接續
    def attach_db_counts():
        with full_v1.store_transaction(conn, **scope):
            return (
                conn.execute(
                    "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                    (tenant, thread),
                ).fetchone()[0],
                conn.execute("SELECT count(*) FROM evidence_link WHERE tenant_id=%s", (tenant,)).fetchone()[0],
                conn.execute("SELECT count(*) FROM inbox_event WHERE tenant_id=%s", (tenant,)).fetchone()[0],
                conn.execute("SELECT count(*) FROM inbox_event_conflict WHERE tenant_id=%s", (tenant,)).fetchone()[0],
            )

    counts_before_attach = attach_db_counts()
    for bad_purpose in (
        [], ["BOOKING_DOCUMENT"], {}, {"purpose": "BOOKING_DOCUMENT"},
        None, True, False, 0, 1, 1.5, "", "   ",
        "IDENTITY_PROOF", "PAYMENT_PROOF", "MARKETING", "booking_document",
    ):
        st_bad, err_bad = _call(
            app, f"{base}/attach", "guest", method="POST",
            body=dict(attachment_id=att_booking, purpose=bad_purpose, note="同行護照說明"),
            headers={"HTTP_IDEMPOTENCY_KEY": uid()},
        )
        assert st_bad == 400 and err_bad["code"] == "INVALID_REQUEST", (bad_purpose, st_bad, err_bad)
        assert attach_db_counts() == counts_before_attach, bad_purpose

    for rejected_att_id, rejected_purpose in (
        (att_missing, "BOOKING_DOCUMENT"),
        (att_other_user, "INQUIRY_ATTACHMENT"),
        (att_other_tenant, "BOOKING_DOCUMENT"),
        (att_wrong_scope, "BOOKING_DOCUMENT"),
        (att_other_case, "BOOKING_DOCUMENT"),
        (att_other_work, "BOOKING_DOCUMENT"),
        (att_historical, "BOOKING_DOCUMENT"),
        (att_booking, "COMPLAINT_EVIDENCE"),
        (att_identity_proof, "BOOKING_DOCUMENT"),
        (att_payment_proof, "BOOKING_DOCUMENT"),
        (att_bad_purpose_list, "BOOKING_DOCUMENT"),
        (att_bad_purpose_dict, "BOOKING_DOCUMENT"),
        (att_bad_visibility_list, "BOOKING_DOCUMENT"),
        (att_bad_visibility_mismatch, "BOOKING_DOCUMENT"),
    ):
        st_rej, err_rej = _call(
            app, f"{base}/attach", "guest", method="POST",
            body=dict(attachment_id=rejected_att_id, purpose=rejected_purpose, note="x"),
            headers={"HTTP_IDEMPOTENCY_KEY": uid()},
        )
        assert st_rej == 403 and err_rej["code"] == "SCOPE_DENIED", (rejected_att_id, rejected_purpose, st_rej)
        assert attach_db_counts() == counts_before_attach, (rejected_att_id, rejected_purpose)

    st_corr, res_corr = _call(app, f"{base}/correct", "guest", method="POST",
                              body=dict(correction="改為 4 人入住"),
                              headers={"HTTP_IDEMPOTENCY_KEY": msg_2})
    assert st_corr == 200 and res_corr["outcome"] == "CREATED"
    sync_thread_rev()
    counts_after_correct = attach_db_counts()

    booking_body = dict(attachment_id=att_booking, purpose="BOOKING_DOCUMENT", note="同行護照說明")
    st_bk, res_bk = _call(app, f"{base}/attach", "guest", method="POST", body=booking_body,
                          headers={"HTTP_IDEMPOTENCY_KEY": msg_3})
    assert st_bk == 200 and res_bk == dict(
        work_id=work, event_id=msg_3, action="attach", outcome="CREATED", channel="WEB",
    )
    sync_thread_rev()
    counts_after_msg3 = attach_db_counts()
    assert counts_after_msg3 == (
        counts_after_correct[0] + 1,
        counts_after_correct[1] + 1,
        counts_after_correct[2] + 1,
        counts_after_correct[3],
    )

    with full_v1.store_transaction(conn, **scope):
        ev_vis, ev_links = conn.execute(
            "SELECT visibility, envelope->'evidence_links' FROM conversation_event WHERE tenant_id=%s AND id=%s",
            (tenant, msg_3),
        ).fetchone()
        assert ev_vis == "internal" and len(ev_links) == 1
        assert ev_links[0]["schema_version"] == "1.1"
        assert ev_links[0]["visibility"] == "internal"
        assert ev_links[0]["source"]["purpose"] == "BOOKING_DOCUMENT"
        assert ev_links[0]["payload_hash"] == sha256(att_booking.encode("utf-8")).hexdigest()
        assert conn.execute(
            "SELECT visibility, payload_hash, source->>'purpose' FROM evidence_link WHERE tenant_id=%s AND id=%s",
            (tenant, msg_3),
        ).fetchall() == [("internal", sha256(att_booking.encode("utf-8")).hexdigest(), "BOOKING_DOCUMENT")]
    st_bk_get, bk_view = _call(app, base, "guest")
    assert st_bk_get == 200
    assert msg_3 in {r["event_id"] for r in bk_view["contact"]["receipts"]}
    assert msg_3 not in {e["event_id"] for e in bk_view["contact"]["events"]}
    assert _call(app, f"{base}/events/{msg_3}/text", "guest")[0] == 403

    # 同鍵同內容重播只保留一份事件與證據關聯
    st_bk_dup, bk_dup = _call(app, f"{base}/attach", "guest", method="POST", body=booking_body,
                              headers={"HTTP_IDEMPOTENCY_KEY": msg_3})
    assert (st_bk_dup, bk_dup) == (200, dict(
        work_id=work, event_id=msg_3, action="attach", outcome="DUPLICATE", channel="WEB",
    ))
    assert attach_db_counts() == counts_after_msg3
    with full_v1.store_transaction(conn, **scope):
        assert conn.execute(
            "SELECT count(*) FROM evidence_link WHERE tenant_id=%s AND id=%s", (tenant, msg_3),
        ).fetchone()[0] == 1

    # 同鍵異內容照原契約回 409 並僅新增衝突隔離紀錄
    st_bk_conf, bk_conf = _call(
        app, f"{base}/attach", "guest", method="POST",
        body=dict(booking_body, note="不同補件說明"),
        headers={"HTTP_IDEMPOTENCY_KEY": msg_3},
    )
    assert st_bk_conf == 409 and bk_conf["code"] == "IDEMPOTENCY_CONFLICT"
    assert attach_db_counts() == (
        counts_after_msg3[0],
        counts_after_msg3[1],
        counts_after_msg3[2],
        counts_after_msg3[3] + 1,
    )

    # 另外兩種合法旅客用途：INQUIRY_ATTACHMENT (traveler_visible) 與 COMPLAINT_EVIDENCE (restricted)
    inquiry_body = dict(attachment_id=att_inquiry, purpose="INQUIRY_ATTACHMENT", note="行程補充說明")
    counts_before_msg5 = attach_db_counts()
    st_inq, res_inq = _call(app, f"{base}/attach", "guest", method="POST", body=inquiry_body,
                            headers={"HTTP_IDEMPOTENCY_KEY": msg_5})
    assert st_inq == 200 and res_inq["outcome"] == "CREATED"
    sync_thread_rev()
    counts_after_msg5 = attach_db_counts()
    assert counts_after_msg5 == (
        counts_before_msg5[0] + 1,
        counts_before_msg5[1] + 1,
        counts_before_msg5[2] + 1,
        counts_before_msg5[3],
    )
    with full_v1.store_transaction(conn, **scope):
        assert conn.execute(
            "SELECT visibility FROM conversation_event WHERE tenant_id=%s AND id=%s", (tenant, msg_5),
        ).fetchone() == ("traveler_visible",)
        assert conn.execute(
            "SELECT visibility, payload_hash, source->>'purpose' FROM evidence_link WHERE tenant_id=%s AND id=%s",
            (tenant, msg_5),
        ).fetchall() == [("traveler_visible", sha256(att_inquiry.encode("utf-8")).hexdigest(), "INQUIRY_ATTACHMENT")]
    st_inq_get, inq_view = _call(app, base, "guest")
    assert st_inq_get == 200
    assert msg_5 in {e["event_id"] for e in inq_view["contact"]["events"]}
    assert msg_5 in {r["event_id"] for r in inq_view["contact"]["receipts"]}
    st_inq_dup, inq_dup = _call(app, f"{base}/attach", "guest", method="POST", body=inquiry_body,
                                headers={"HTTP_IDEMPOTENCY_KEY": msg_5})
    assert st_inq_dup == 200 and inq_dup["outcome"] == "DUPLICATE"
    assert attach_db_counts() == counts_after_msg5

    complaint_body = dict(attachment_id=att_complaint, purpose="COMPLAINT_EVIDENCE", note="扣款佐證")
    counts_before_msg6 = attach_db_counts()
    st_cp, res_cp = _call(app, f"{base}/attach", "guest", method="POST", body=complaint_body,
                          headers={"HTTP_IDEMPOTENCY_KEY": msg_6})
    assert st_cp == 200 and res_cp["outcome"] == "CREATED"
    sync_thread_rev()
    assert attach_db_counts() == (
        counts_before_msg6[0] + 1,
        counts_before_msg6[1] + 1,
        counts_before_msg6[2] + 1,
        counts_before_msg6[3],
    )
    with full_v1.store_transaction(conn, **scope):
        assert conn.execute(
            "SELECT visibility FROM conversation_event WHERE tenant_id=%s AND id=%s", (tenant, msg_6),
        ).fetchone() == ("restricted",)
        assert conn.execute(
            "SELECT visibility, payload_hash, source->>'purpose' FROM evidence_link WHERE tenant_id=%s AND id=%s",
            (tenant, msg_6),
        ).fetchall() == [("restricted", sha256(att_complaint.encode("utf-8")).hexdigest(), "COMPLAINT_EVIDENCE")]
    st_cp_get, cp_view = _call(app, base, "guest")
    assert st_cp_get == 200
    assert msg_6 in {r["event_id"] for r in cp_view["contact"]["receipts"]}
    assert msg_6 not in {e["event_id"] for e in cp_view["contact"]["events"]}
    assert _call(app, f"{base}/events/{msg_6}/text", "guest")[0] == 403

    st_res, res_res = _call(app, f"{base}/resume", "guest", method="POST",
                            body=dict(reference="call-prev-1", message="接續前次通話日期"),
                            headers={"HTTP_IDEMPOTENCY_KEY": msg_4})
    assert st_res == 200 and res_res["outcome"] == "CREATED"
    sync_thread_rev()

    # 5. PG 0017 RLS：只有 TRAVELER_SELF_REVIEW 同意才允許旅客讀取，CASE_REVIEW 不可越權
    with full_v1.store_transaction(conn, **scope):
        seq, cref, chash = conn.execute(
            "SELECT sequence, envelope#>>'{content_ref,id}', envelope->>'content_hash' "
            "FROM conversation_event WHERE tenant_id=%s AND id=%s",
            (tenant, msg_1),
        ).fetchone()
        raw_text = conn.execute(
            "SELECT encode(payload,'escape') FROM conversation_content WHERE tenant_id=%s AND event_id=%s AND kind='TEXT'",
            (tenant, msg_1),
        )
        assert raw_text.fetchall() == []  # 尚無授權，app_role 讀不到

    merchant_consent = _authorize_event(
        admin_database_url, tenant, thread, case, session, msg_1, cref, chash,
        actor, "TEXT", ask_body["message"].encode(), purpose="CASE_REVIEW", sequence=seq,
    )
    assert _call(app, f"{base}/events/{msg_1}/text", "guest")[0] == 403
    _revoke_consent(admin_database_url, tenant, merchant_consent)

    traveler_consent = _authorize_event(
        admin_database_url, tenant, thread, case, session, msg_1, cref, chash,
        actor, "TEXT", ask_body["message"].encode(), purpose=TRAVELER_CONTENT_PURPOSE, sequence=seq,
    )
    st, txt = _call(app, f"{base}/events/{msg_1}/text", "guest")
    assert st == 200 and txt == dict(event_id=msg_1, text=ask_body["message"])
    _revoke_consent(admin_database_url, tenant, traveler_consent)
    assert _call(app, f"{base}/events/{msg_1}/text", "guest")[0] == 403

    # INQUIRY_ATTACHMENT (traveler_visible) 補件正文亦受 TRAVELER_SELF_REVIEW RLS 把關
    with full_v1.store_transaction(conn, **scope):
        seq_5, cref_5, chash_5 = conn.execute(
            "SELECT sequence, envelope#>>'{content_ref,id}', envelope->>'content_hash' "
            "FROM conversation_event WHERE tenant_id=%s AND id=%s",
            (tenant, msg_5),
        ).fetchone()
    assert _call(app, f"{base}/events/{msg_5}/text", "guest")[0] == 403
    inq_consent = _authorize_event(
        admin_database_url, tenant, thread, case, session, msg_5, cref_5, chash_5,
        actor, "TEXT", inquiry_body["note"].encode(), purpose=TRAVELER_CONTENT_PURPOSE, sequence=seq_5,
    )
    st_inq_txt, inq_txt = _call(app, f"{base}/events/{msg_5}/text", "guest")
    assert st_inq_txt == 200 and inq_txt == dict(event_id=msg_5, text=inquiry_body["note"])
    _revoke_consent(admin_database_url, tenant, inq_consent)
    assert _call(app, f"{base}/events/{msg_5}/text", "guest")[0] == 403

    # 6. 撤銷新建立的 identity_link 後，同一旅客 GET 與 ask 再次 403；同挑戰重送回 FAILED 且不新增列
    with full_v1.store_transaction(conn, **scope):
        full_v1.append_identity(
            conn, dict(state["link"]["identity"], status="REVOKED", revision=2, revocation=ref(tenant, uid())),
            case_id=case,
        )
    counts_after_revoke = verify_counts()
    st_rv, res_rv = _call(app, "/v1/traveler/verify", "guest", method="POST",
                          body=dict(challenge_id=challenge_id, code="654321"),
                          headers={"HTTP_IDEMPOTENCY_KEY": "v-after-revoke"})
    assert (st_rv, res_rv) == (200, dict(status="FAILED", challenge_id=challenge_id))
    assert verify_counts() == counts_after_revoke
    assert _call(app, base, "guest")[0] == 403
    assert _call(app, f"{base}/ask", "guest", method="POST", body=dict(message="撤銷後再問"),
                 headers={"HTTP_IDEMPOTENCY_KEY": uid()})[0] == 403


@pytest.mark.parametrize("bad_purpose", [
    [], {}, None, True, False, 0, "IDENTITY_PROOF", "PAYMENT_PROOF", "MARKETING",
])
def test_traveler_attach_rejects_invalid_purpose_json_types_zero_writes_pg(
    conn, scenario, app_database_url, bad_purpose,
):
    from hashlib import sha256
    from connectors.messaging.text import VerifiedTextAttachment
    from services.application.traveler import CONTACT_MESSAGE, CONTACT_READ, ManagedTravelerAttachment

    actor, north, _ = scenario
    tenant, case = north["store"], north["case"]
    scope = dict(tenant_id=tenant, actor_id=actor)
    read = "traveler:work:read"
    att_booking = uid()

    with full_v1.store_transaction(conn, **scope):
        link, binding, customer, work, session, thread = _active_booking(conn, north)
        grants = {
            purpose: grant_for_work(conn, link, binding, work=work, resource=work, purpose=purpose)
            for purpose in (read, CONTACT_READ, CONTACT_MESSAGE)
        }

    item = ManagedTravelerAttachment(
        tenant_id=tenant, case_id=case, work_id=work, subject_id=customer["actor_id"], label="護照影本",
        attachment=VerifiedTextAttachment(
            attachment_id=att_booking,
            source_id=uid(),
            scope_id=tenant,
            evidence_ref_id=uid(),
            external_ref=f"upload:{att_booking[:8]}",
            source_revision="v1",
            observed_at=END.replace("2099", "2026"),
            purpose="BOOKING_DOCUMENT",
            visibility="internal",
            retention="RETAINED",
            payload_hash=sha256(att_booking.encode("utf-8")).hexdigest(),
            media_kind="DOCUMENT",
            content_ref_id=uid(),
            usage="ACTIVE",
        ),
    )

    class SingleAttachmentDirectory:
        def list_available(self, tx, ctx, *, work_id, case_id):
            return [item]

        def resolve(self, tx, ctx, *, work_id, case_id, attachment_id):
            return item if attachment_id == att_booking else None

    def connect():
        return db.connect(app_database_url)

    context = AuthenticatedContext(tenant, customer, "TRAVELER", frozenset(grants), session_id=session)
    app = create_application(
        sessions=StaticSessionResolver(dict(guest=context)),
        environment="MOCK",
        repository=PostgresWorkbenchRepository(connect, actor_id=actor),
        connector=OtaDelayedPublicationMock(),
        threads=ThreadRuntime(
            connect,
            lambda _, ctx, tid, purpose: ctx == context and tid == thread and purpose in {CONTACT_READ, CONTACT_MESSAGE},
            "MOCK",
        ),
        traveler_binding=lambda *_, purpose: grants.get(purpose),
        traveler_attachments=SingleAttachmentDirectory(),
    )
    base = f"/v1/traveler/works/{work}"

    st_get, view = _call(app, base, "guest")
    assert st_get == 200 and [a["attachment_id"] for a in view["contact"]["attachments"]] == [att_booking]

    def db_counts():
        with full_v1.store_transaction(conn, **scope):
            return (
                conn.execute(
                    "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                    (tenant, thread),
                ).fetchone()[0],
                conn.execute("SELECT count(*) FROM evidence_link WHERE tenant_id=%s", (tenant,)).fetchone()[0],
                conn.execute("SELECT count(*) FROM inbox_event WHERE tenant_id=%s", (tenant,)).fetchone()[0],
                conn.execute("SELECT count(*) FROM inbox_event_conflict WHERE tenant_id=%s", (tenant,)).fetchone()[0],
            )

    counts_before = db_counts()
    st_bad, err_bad = _call(
        app, f"{base}/attach", "guest", method="POST",
        body=dict(attachment_id=att_booking, purpose=bad_purpose, note="合法補件說明"),
        headers={"HTTP_IDEMPOTENCY_KEY": uid()},
    )
    assert st_bad == 400 and err_bad["code"] == "INVALID_REQUEST"
    assert db_counts() == counts_before
