"""旅客對話互動、本人正文讀取與未連結驗身：正式 WSGI 邊界與正反例。"""
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from psycopg.errors import InsufficientPrivilege

from connectors.messaging.text import VerifiedTextAttachment
from db.repository import conversation_repository, outbox_inbox_repository, work_repository
from services.application import traveler as traveler_mod
from services.application.http import AuthenticatedContext
from services.application.threads import ThreadRuntime, create_application
from services.application.traveler import (
    CONTACT_HUMAN, CONTACT_MESSAGE, CONTACT_READ, CONTACT_VERIFY,
    ManagedTravelerAttachment, TRAVELER_CONTENT_PURPOSE,
)
from services.authorization.identity_link_reader import PostgresIdentityLinkReader
from services.conversations import content_access, ownership, text
from services.conversations.durable import PersistentIdentityResolver
from services.conversations.inbound import _canonical_hash
from services.workbench.repository import PostgresWorkbenchRepository
from specs.full_v1.shared.validation import validate as validate_thread
from tests.full_v1.application.test_http_entrypoint import call
from tests.full_v1.authorization.test_identity_link import (
    Authority, END, NOW, OTHER_TENANT, TENANT, binding, identity_link, ref,
)

READ = "traveler:work:read"
MSG_KEY_1 = "11111111-1111-4111-8111-111111111111"
MSG_KEY_2 = "22222222-2222-4222-8222-222222222222"
MSG_KEY_3 = "33333333-3333-4333-8333-333333333333"
MSG_KEY_4 = "44444444-4444-4444-8444-444444444444"
MSG_KEY_5 = "66666666-6666-4666-8666-666666666666"
MSG_KEY_6 = "77777777-7777-4777-8777-777777777777"
CHALLENGE_ID = "55555555-5555-4555-8555-555555555555"
ATT_INQUIRY = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa1"
ATT_BOOKING = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa2"
ATT_COMPLAINT = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa3"
ATT_OTHER_USER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa4"
ATT_OTHER_CASE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa5"
ATT_OTHER_WORK = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa6"
ATT_HISTORICAL = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa7"
ATT_MISSING = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaa9"


class _ManagedAttachmentStore:
    def __init__(self, items):
        self.items = list(items)

    def list_available(self, conn, context, *, work_id, case_id):
        return list(self.items)

    def resolve(self, conn, context, *, work_id, case_id, attachment_id):
        return next((item for item in self.items if item.attachment.attachment_id == attachment_id), None)


def _make_attachment(
    att_id, *, tenant_id=TENANT, case_id=None, work_id=None, subject_id=None,
    purpose="INQUIRY_ATTACHMENT", visibility="traveler_visible",
    media_kind="DOCUMENT", usage="ACTIVE", label="附件",
):
    case_id = case_id or ref(13)["id"]
    work_id = work_id or ref(14)["id"]
    subject_id = subject_id or ref(4)["id"]
    att = VerifiedTextAttachment(
        attachment_id=att_id,
        source_id=ref(30)["id"],
        scope_id=tenant_id,
        evidence_ref_id=str(uuid4()),
        external_ref=f"upload:{att_id[-1]}",
        source_revision="v1",
        observed_at=NOW,
        purpose=purpose,
        visibility=visibility,
        retention="RETAINED",
        payload_hash=sha256(att_id.encode("utf-8")).hexdigest(),
        media_kind=media_kind,
        content_ref_id=str(uuid4()),
        usage=usage,
    )
    return ManagedTravelerAttachment(
        tenant_id=tenant_id, case_id=case_id, work_id=work_id,
        subject_id=subject_id, attachment=att, label=label,
    )


@pytest.fixture
def chat(monkeypatch):
    conn = Mock()
    actor = dict(actor_kind="CUSTOMER", actor_id=ref(4)["id"])
    work_id = ref(14)["id"]
    case_id = ref(13)["id"]
    thread_id = ref(10)["id"]
    conv_id = ref(3)["id"]
    session_id = ref(12)["id"]
    account_id = ref(20)["id"]
    work = dict(tenant_id=TENANT, id=work_id, case_id=case_id, work_type="BOOKING",
                principal=actor, status="RUNNING", revision=3)
    session = AuthenticatedContext(
        TENANT, actor, "TRAVELER",
        frozenset({READ, CONTACT_READ, CONTACT_HUMAN, CONTACT_MESSAGE, CONTACT_VERIFY}),
        session_id=session_id,
    )
    scopes, grants = {}, {}
    for number, purpose in enumerate((READ, CONTACT_READ, CONTACT_HUMAN, CONTACT_MESSAGE)):
        resource = 9 if purpose == READ else 14
        scopes[purpose] = dict(binding(resource=resource), purpose=purpose,
                               identity_grant=ref(80 + number), environment="PRODUCTION")
        grants[purpose] = Authority(dict(identity_link(resource=resource), purpose=purpose,
                                         identity_grant=ref(80 + number)))

    state = SimpleNamespace(
        session=session, work=work, channel="WEB", active=True, scopes=scopes, grants=grants,
        allowed={CONTACT_READ, CONTACT_HUMAN, CONTACT_MESSAGE}, canary=True,
        inbox={}, events=[], contents={}, consents={}, attachments_saved={}, conflicts=[], verifier=None,
        lease=dict(schema_version="1.1", tenant_id=TENANT, thread=ref(10), owner=ref(11),
                   owner_epoch=3, state="AI_ACTIVE", handoff_attempt=None,
                   accepted_evidence=None, connected_evidence=None, expires_at=END),
        extra_sessions=[],
        attachment_store=_ManagedAttachmentStore([
            _make_attachment(ATT_INQUIRY, purpose="INQUIRY_ATTACHMENT", visibility="traveler_visible",
                             media_kind="DOCUMENT", label="行程確認單"),
            _make_attachment(ATT_BOOKING, purpose="BOOKING_DOCUMENT", visibility="internal",
                             media_kind="DOCUMENT", label="護照資料頁"),
            _make_attachment(ATT_COMPLAINT, purpose="COMPLAINT_EVIDENCE", visibility="restricted",
                             media_kind="IMAGE", label="扣款截圖"),
            _make_attachment(ATT_OTHER_USER, subject_id=ref(99)["id"], purpose="INQUIRY_ATTACHMENT",
                             visibility="traveler_visible", label="他人附件"),
            _make_attachment(ATT_OTHER_CASE, case_id=ref(77)["id"], purpose="INQUIRY_ATTACHMENT",
                             visibility="traveler_visible", label="他案附件"),
            _make_attachment(ATT_OTHER_WORK, work_id=ref(78)["id"], purpose="INQUIRY_ATTACHMENT",
                             visibility="traveler_visible", label="他工作附件"),
            _make_attachment(ATT_HISTORICAL, usage="HISTORICAL_ONLY", purpose="INQUIRY_ATTACHMENT",
                             visibility="traveler_visible", label="歷史附件"),
        ]),
    )

    def build_history():
        return dict(
            schema_version="1.1",
            tenant_id=TENANT,
            thread=ref(10),
            revision=len(state.events),
            environment="PRODUCTION",
            cases=[ref(13)],
            conversations=[
                dict(schema_version="1.1", tenant_id=TENANT, conversation=ref(3),
                     channel_type=state.channel, external_ref="ext-web", account=ref(20)),
                *[dict(schema_version="1.1", tenant_id=TENANT, conversation=ref(s["conv"]),
                       channel_type=s["channel"], external_ref=f"ext-{s['conv']}", account=ref(21))
                  for s in state.extra_sessions],
            ],
            sessions=[
                dict(schema_version="1.0", tenant_id=TENANT, session=ref(12), conversation=ref(3),
                     provider_session_ref="prov-web", status="ACTIVE" if state.active else "CLOSED",
                     case=ref(13)),
                *[dict(schema_version="1.0", tenant_id=TENANT, session=ref(s["sid"]), conversation=ref(s["conv"]),
                       provider_session_ref=f"prov-{s['sid']}", status=s["status"], case=ref(13))
                  for s in state.extra_sessions],
            ],
            events=list(state.events),
        )

    def sql(query, params=()):
        result = Mock()
        if "FROM work_context" in query:
            result.fetchall.return_value = [(ref(9)["id"], "PENDING", "UNKNOWN", "PENDING", False)]
        elif "FROM tenant" in query:
            result.fetchone.return_value = (TENANT, "PRODUCTION")
        elif "FROM case_record" in query:
            result.fetchone.return_value = (2, 1, 1, 3)
        elif "FROM work w JOIN case_record" in query:
            result.fetchone.return_value = (1,)
        elif "SELECT clock_timestamp()" in query:
            result.fetchone.return_value = (datetime.fromisoformat(NOW.replace("Z", "+00:00")),)
        elif "pg_advisory_xact_lock" in query:
            pass
        else:
            pytest.fail(f"unexpected SQL: {query}")
        return result

    def record_inbound(c, *, tenant_id, event_id, connector_account_id, environment,
                       producer, source_event_id, raw_hash, raw_payload):
        key = (tenant_id, connector_account_id, environment, producer, source_event_id)
        existing = state.inbox.get(key)
        if existing is None:
            row = dict(id=event_id, processing_status="RECEIVED", raw_hash=raw_hash, raw_payload=raw_payload)
            state.inbox[key] = row
            return SimpleNamespace(outcome=outbox_inbox_repository.InboxOutcome.CREATED, row=row)
        if existing["raw_hash"] == raw_hash:
            return SimpleNamespace(outcome=outbox_inbox_repository.InboxOutcome.DUPLICATE, row=existing)
        state.conflicts.append((key, raw_hash))
        return SimpleNamespace(outcome=outbox_inbox_repository.InboxOutcome.CONFLICT, row=existing)

    def mark_processed(c, *, tenant_id, event_id, processed_at):
        for row in state.inbox.values():
            if row["id"] == event_id:
                row["processing_status"] = "PROCESSED"

    def project_inbound(c, *, thread_id, account_id, inbox_event_id, raw_hash, event):
        durable = dict(event)
        durable["sequence"] = len(state.events) + 1
        durable["aggregate_version"] = durable["sequence"]
        durable["channel_sequence"] = sum(
            1 for e in state.events if e["session"]["id"] == event["session"]["id"]
        ) + 1
        state.events.append(durable)
        return "CREATED"

    def fake_retain(c, *, policy, tenant_id, thread_id, event, text, attachments=(), **kw):
        if policy is None or not text:
            return
        state.contents[event["event_id"]] = text
        state.consents[event["event_id"]] = TRAVELER_CONTENT_PURPOSE
        state.attachments_saved[event["event_id"]] = list(attachments)

    def fake_readable(c, *, tenant_id, thread_id, event_ids, purpose):
        return frozenset(eid for eid in event_ids if state.consents.get(eid) == purpose and eid in state.contents)

    def fake_resolve_key(c, *, tenant_id, thread_id, event_id, case_id, session_id, content_ref, content_hash):
        ev = next((e for e in state.events if e["event_id"] == event_id), None)
        if not ev or ev["case"]["id"] != case_id or ev["content_ref"]["id"] != content_ref:
            return None
        return SimpleNamespace(event_id=event_id, tenant_id=tenant_id, thread_id=thread_id, case_id=case_id)

    def fake_read_text(c, key, *, purpose):
        if state.consents.get(key.event_id) != purpose:
            return None
        return state.contents.get(key.event_id)

    def sync_revisions():
        rev = len(state.events)
        for p in (CONTACT_READ, CONTACT_HUMAN, CONTACT_MESSAGE):
            if p in scopes:
                scopes[p]["thread_revision"] = rev

    sync_revisions()
    # 必須有至少一筆既有事件才能通過 ConversationThread schema minItems: 1
    assert project_inbound(conn, thread_id=thread_id, account_id=account_id, inbox_event_id="init",
                           raw_hash="0" * 64, event={
                               "schema_version": "1.1", "tenant_id": TENANT,
                               "event_id": "99999999-9999-4999-8999-999999999999",
                               "session": ref(12), "case": ref(13),
                               "sequence": 1, "aggregate_version": 1, "channel_sequence": 1,
                               "occurred_at": NOW, "received_at": NOW,
                               "causation_id": None, "correlation_id": "99999999-9999-4999-8999-999999999999",
                               "actor": actor, "visibility": "traveler_visible",
                               "event_type": "INBOUND_MESSAGE", "content_ref": ref(90),
                               "content_hash": "a" * 64, "retention": "RETAINED",
                               "producer": "line-fixture", "source_event_id": "init-0",
                               "identity_grant": scopes[CONTACT_READ]["identity_grant"],
                           }) == "CREATED"
    state.contents["99999999-9999-4999-8999-999999999999"] = "您好，想詢問這筆訂單"
    state.consents["99999999-9999-4999-8999-999999999999"] = TRAVELER_CONTENT_PURPOSE
    sync_revisions()

    conn.execute.side_effect = sql
    monkeypatch.setattr(work_repository, "get_work", lambda *a, **kw: work)
    monkeypatch.setattr(PostgresIdentityLinkReader, "read", lambda self: grants[self._binding["purpose"]].read())
    monkeypatch.setattr(ownership, "database_now", lambda _: NOW)
    monkeypatch.setattr(ownership, "locked_lease", lambda c, tid, **kw: state.lease)
    monkeypatch.setattr(text, "load_text_thread_state", lambda c, *, thread_id: build_history())
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", record_inbound)
    monkeypatch.setattr(outbox_inbox_repository, "mark_inbox_processed", mark_processed)
    monkeypatch.setattr(conversation_repository, "project_inbound_event", project_inbound)
    monkeypatch.setattr(PersistentIdentityResolver, "resolve", lambda self, msg: None)
    monkeypatch.setattr(traveler_mod, "retain_content", fake_retain)
    monkeypatch.setattr(traveler_mod, "readable_text_events", fake_readable)
    monkeypatch.setattr(traveler_mod, "resolve_content_key", fake_resolve_key)
    monkeypatch.setattr(traveler_mod, "read_text", fake_read_text)
    monkeypatch.setattr(ThreadRuntime, "canary_open", lambda *a, **kw: state.canary)

    repo = PostgresWorkbenchRepository(lambda: nullcontext(conn), actor_id=ref(50)["id"])
    monkeypatch.setattr(repo, "short_tx", lambda tenant: nullcontext(conn))
    threads = ThreadRuntime(
        lambda: nullcontext(conn),
        lambda c, ctx, tid, purpose: tid == thread_id and purpose in state.allowed,
        "PRODUCTION",
        claims=Mock(side_effect=AssertionError("旅客對話不能代為認領")),
        provider_allowed=lambda *_: False,
        retain_until=lambda *_: datetime.fromisoformat(END.replace("Z", "+00:00")),
    )

    def verifier(c, ctx, *, challenge_id, code, key):
        assert state.verifier is not None
        return state.verifier(c, ctx, challenge_id=challenge_id, code=code, key=key)

    def make_app(*, with_verifier=True, with_attachments=True):
        return create_application(
            sessions=SimpleNamespace(resolve=lambda _: state.session),
            repository=repo,
            traveler_binding=lambda *_, purpose: scopes.get(purpose),
            connector=SimpleNamespace(account=SimpleNamespace(environment="PRODUCTION")),
            threads=threads,
            traveler_brands={TENANT: "溪谷旅行"},
            traveler_verifier=verifier if with_verifier else None,
            traveler_attachments=state.attachment_store if with_attachments else None,
        )

    state.app = make_app()
    state.make_app = make_app
    state.build_history = build_history
    state.sync_revisions = sync_revisions
    state.work_id = work_id
    state.case_id = case_id
    state.thread_id = thread_id
    state.conv_id = conv_id
    state.session_id = session_id
    state.account_id = account_id
    state.actor = actor
    state.get = lambda: call(state.app, "GET", f"/v1/traveler/works/{work_id}", token="guest")
    state.post = lambda action, body, key=MSG_KEY_1, headers=None: call(
        state.app, "POST", f"/v1/traveler/works/{work_id}/{action}", token="guest",
        body=body, headers={"HTTP_IDEMPOTENCY_KEY": key, **(headers or {})},
    )
    def read_event(eid, method="GET"):
        if method == "HEAD":
            captured = {}
            raw = b"".join(state.app(dict(
                REQUEST_METHOD="HEAD", PATH_INFO=f"/v1/traveler/works/{work_id}/events/{eid}/text",
                HTTP_AUTHORIZATION="Bearer guest",
            ), lambda s, h: captured.update(status=s, headers=h)))
            return int(captured["status"].split()[0]), raw, captured["headers"]
        return call(state.app, method, f"/v1/traveler/works/{work_id}/events/{eid}/text", token="guest")

    state.read_event = read_event
    state.verify = lambda body, key="verify-1": call(
        state.app, "POST", "/v1/traveler/verify", token="guest",
        body=body, headers={"HTTP_IDEMPOTENCY_KEY": key},
    )
    return state


def test_traveler_ask_correct_attach_resume_and_read_text(chat):
    # 既有 1 筆事件時，可提問／更正／補件與接續；attachments 只列本人同案有效項目，不含雜湊或內部識別
    status, view, _ = chat.get()
    assert status == 200
    assert view["contact"]["available_actions"] == ["human", "ask", "correct", "attach", "resume"]
    assert len(view["contact"]["events"]) == 1
    assert [a["attachment_id"] for a in view["contact"]["attachments"]] == [
        ATT_INQUIRY, ATT_BOOKING, ATT_COMPLAINT,
    ]
    assert all(
        set(a) == {"attachment_id", "purpose", "media_kind", "label"}
        for a in view["contact"]["attachments"]
    )

    # 1. ask + 同鍵重播 + 同鍵異內容隔離
    st, ask_res, _ = chat.post("ask", {"message": "請問含接送嗎？"}, key=MSG_KEY_1)
    assert (st, ask_res) == (200, dict(work_id=chat.work_id, event_id=MSG_KEY_1, action="ask",
                                       outcome="CREATED", channel="WEB"))
    assert len(chat.events) == 2
    chat.sync_revisions()
    st_dup, dup_res, _ = chat.post("ask", {"message": "請問含接送嗎？"}, key=MSG_KEY_1)
    assert (st_dup, dup_res["outcome"]) == (200, "DUPLICATE")
    assert len(chat.events) == 2
    st_conf, conf_res, _ = chat.post("ask", {"message": "改成不同問題"}, key=MSG_KEY_1)
    assert st_conf == 409 and conf_res["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(chat.conflicts) == 1 and len(chat.events) == 2

    # 2. correct
    st, corr_res, _ = chat.post("correct", {"correction": "人數改為 3 位"}, key=MSG_KEY_2)
    assert (st, corr_res["outcome"]) == (200, "CREATED")
    chat.sync_revisions()

    # 3. attach（受管附件：INQUIRY_ATTACHMENT traveler_visible + BOOKING_DOCUMENT internal + COMPLAINT_EVIDENCE restricted）
    st, att_res, _ = chat.post("attach", {
        "attachment_id": ATT_INQUIRY, "purpose": "INQUIRY_ATTACHMENT", "note": "行程補充說明",
    }, key=MSG_KEY_3)
    assert (st, att_res["outcome"]) == (200, "CREATED")
    inq_ev = next(e for e in chat.events if e["event_id"] == MSG_KEY_3)
    assert inq_ev["visibility"] == "traveler_visible"
    assert len(inq_ev["evidence_links"]) == 1
    assert inq_ev["evidence_links"][0]["source"]["purpose"] == "INQUIRY_ATTACHMENT"
    assert inq_ev["evidence_links"][0]["visibility"] == "traveler_visible"
    assert len(chat.attachments_saved[MSG_KEY_3]) == 1
    chat.sync_revisions()

    st, bk_res, _ = chat.post("attach", {
        "attachment_id": ATT_BOOKING, "purpose": "BOOKING_DOCUMENT", "note": "護照效期說明",
    }, key=MSG_KEY_5)
    assert (st, bk_res["outcome"]) == (200, "CREATED")
    bk_ev = next(e for e in chat.events if e["event_id"] == MSG_KEY_5)
    assert bk_ev["visibility"] == "internal"
    assert bk_ev["evidence_links"][0]["visibility"] == "internal"
    assert bk_ev["evidence_links"][0]["source"]["purpose"] == "BOOKING_DOCUMENT"
    assert bk_ev["evidence_links"][0]["payload_hash"] == sha256(ATT_BOOKING.encode()).hexdigest()
    assert len(chat.attachments_saved[MSG_KEY_5]) == 1
    chat.sync_revisions()

    st, cp_res, _ = chat.post("attach", {
        "attachment_id": ATT_COMPLAINT, "purpose": "COMPLAINT_EVIDENCE", "note": "扣款畫面",
    }, key=MSG_KEY_6)
    assert (st, cp_res["outcome"]) == (200, "CREATED")
    cp_ev = next(e for e in chat.events if e["event_id"] == MSG_KEY_6)
    assert cp_ev["visibility"] == "restricted"
    assert cp_ev["evidence_links"][0]["visibility"] == "restricted"
    assert cp_ev["evidence_links"][0]["source"]["purpose"] == "COMPLAINT_EVIDENCE"
    assert len(chat.attachments_saved[MSG_KEY_6]) == 1
    chat.sync_revisions()

    # 整條 thread（含三筆 EvidenceLink 1.1 與 internal/restricted 事件）須通過正式 schema 驗證
    validate_thread(chat.build_history(), tenant_id=TENANT, environment="PRODUCTION")

    # 4. resume（已有對話歷史＋語音斷線紀錄）
    chat.extra_sessions.append(dict(sid=31, conv=32, channel="VOICE", status="DISCONNECTED"))
    st, resume_res, _ = chat.post("resume", {"reference": "voice-call-1", "message": "接續剛剛通話確認的週五日期"}, key=MSG_KEY_4)
    assert (st, resume_res["outcome"]) == (200, "CREATED")
    chat.sync_revisions()

    st, view, _ = chat.get()
    assert st == 200
    assert "resume" in view["contact"]["available_actions"]
    assert view["contact"]["sessions"] == [
        {"channel": "VOICE", "status": "DISCONNECTED"},
        {"channel": "WEB", "status": "ACTIVE"},
    ]
    # 旅客 events 只含 traveler_visible（init + ask + correct + inquiry attach + resume = 5），不含 internal/restricted 補件
    visible_ids = {e["event_id"] for e in view["contact"]["events"]}
    assert len(visible_ids) == 5
    assert MSG_KEY_3 in visible_ids
    assert MSG_KEY_5 not in visible_ids and MSG_KEY_6 not in visible_ids
    assert all(e["content_available"] is True for e in view["contact"]["events"])
    # receipts 僅提供非機密 event_id + occurred_at 供中斷查核
    assert {r["event_id"] for r in view["contact"]["receipts"]} == {MSG_KEY_3, MSG_KEY_5, MSG_KEY_6}
    assert all(set(r) == {"event_id", "occurred_at"} for r in view["contact"]["receipts"])

    # 本人正文讀取 GET / HEAD 與 private, no-store；internal/restricted 補件不可由旅客讀取
    st, body, hdrs = chat.read_event(MSG_KEY_1, "GET")
    assert st == 200 and body == {"event_id": MSG_KEY_1, "text": "請問含接送嗎？"}
    hdr_map = dict(hdrs)
    assert hdr_map["Cache-Control"] == "private, no-store"
    assert hdr_map["X-Content-Type-Options"] == "nosniff"
    st_head, raw_head, _ = chat.read_event(MSG_KEY_1, "HEAD")
    assert st_head == 200 and raw_head == b""
    st_inq, body_inq, _ = chat.read_event(MSG_KEY_3, "GET")
    assert (st_inq, body_inq) == (200, {"event_id": MSG_KEY_3, "text": "行程補充說明"})
    assert chat.read_event(MSG_KEY_5, "GET")[0] == 403
    assert chat.read_event(MSG_KEY_6, "GET")[0] == 403

    # 商家 CASE_REVIEW 同意不可解鎖旅客 TRAVELER_SELF_REVIEW 正文
    chat.consents[MSG_KEY_1] = "CASE_REVIEW"
    st, view, _ = chat.get()
    assert st == 200
    ev1 = next(e for e in view["contact"]["events"] if e["event_id"] == MSG_KEY_1)
    assert ev1["content_available"] is False
    assert chat.read_event(MSG_KEY_1)[0] == 403
    assert chat.read_event(MSG_KEY_1, "HEAD")[0] == 403


def test_traveler_message_rejections_and_isolation(chat):
    # 非法補件用途／非 UUID 參考／多餘欄位／非 UUID 鍵／不可信宣告／NUL 字元
    assert chat.post("attach", {"attachment_id": ATT_INQUIRY, "purpose": "MARKETING", "note": "n"})[0] == 400
    assert chat.post("attach", {"attachment_id": "no-such-file-999", "purpose": "BOOKING_DOCUMENT", "note": "n"})[0] == 400
    assert chat.post("attach", {"attachment_id": ATT_INQUIRY, "purpose": "INQUIRY_ATTACHMENT",
                                "media_kind": "IMAGE", "reference": "x", "note": "n"})[0] == 400
    assert chat.post("ask", {"message": "hi", "tenant_id": TENANT})[0] == 400
    assert chat.post("ask", {"message": "hi"}, key="not-a-uuid")[0] == 400
    assert chat.post("ask", {"message": "   "})[0] == 400
    assert chat.post("ask", {"message": "hello\x00world"})[0] == 400
    assert chat.post("correct", {"correction": "fix\x00it"})[0] == 400
    assert chat.post("attach", {"attachment_id": ATT_INQUIRY, "purpose": "INQUIRY_ATTACHMENT", "note": "n\x00x"})[0] == 400
    assert chat.post("resume", {"reference": "voice\x001", "message": "ok"})[0] == 400
    assert chat.post("resume", {"reference": "voice-1", "message": "ok\x00!"})[0] == 400

    # F6: 查無附件／他人／他案／他工作／HISTORICAL_ONLY／用途不符 一律 403
    for att_id, purpose in (
        (ATT_MISSING, "BOOKING_DOCUMENT"),
        (ATT_OTHER_USER, "INQUIRY_ATTACHMENT"),
        (ATT_OTHER_CASE, "INQUIRY_ATTACHMENT"),
        (ATT_OTHER_WORK, "INQUIRY_ATTACHMENT"),
        (ATT_HISTORICAL, "INQUIRY_ATTACHMENT"),
        (ATT_INQUIRY, "BOOKING_DOCUMENT"),
    ):
        assert chat.post("attach", {"attachment_id": att_id, "purpose": purpose, "note": "n"})[0] == 403

    # 未組裝 attachment_source 時，不顯示 attach 且呼叫回 422
    no_att_app = chat.make_app(with_attachments=False)
    st_get, view_no_att, _ = call(no_att_app, "GET", f"/v1/traveler/works/{chat.work_id}", token="guest")
    assert st_get == 200 and "attach" not in view_no_att["contact"]["available_actions"]
    st_att, body_att, _ = call(
        no_att_app, "POST", f"/v1/traveler/works/{chat.work_id}/attach", token="guest",
        body={"attachment_id": ATT_INQUIRY, "purpose": "INQUIRY_ATTACHMENT", "note": "n"},
        headers={"HTTP_IDEMPOTENCY_KEY": MSG_KEY_1},
    )
    assert st_att == 422 and body_att["code"] == "CAPABILITY_UNAVAILABLE"

    # 缺少 capability
    chat.session = replace(chat.session, capabilities=frozenset({READ, CONTACT_READ}))
    assert chat.post("ask", {"message": "hi"})[0] == 403
    assert chat.read_event(MSG_KEY_1)[0] == 403

    # 商家角色不可呼叫旅客端點
    chat.session = replace(chat.session, subject_kind="MERCHANT_USER",
                           actor=dict(actor_kind="EMPLOYEE", actor_id=ref(50)["id"]),
                           capabilities=frozenset({"workbench:read", "workbench:write"}))
    assert chat.post("ask", {"message": "hi"})[0] == 403

    # 跨租戶／跨旅客 404
    chat.session = replace(chat.session, subject_kind="TRAVELER", actor=chat.actor,
                           tenant_id=OTHER_TENANT,
                           capabilities=frozenset({READ, CONTACT_READ, CONTACT_MESSAGE}))
    assert chat.post("ask", {"message": "hi"})[0] == 404
    chat.session = replace(chat.session, tenant_id=TENANT,
                           actor=dict(actor_kind="CUSTOMER", actor_id=ref(99)["id"]))
    assert chat.post("ask", {"message": "hi"})[0] == 404

    # 還原合法身分後逐項驗證外部關單、語音會話、撤銷連結、舊 thread_revision、canary 關閉
    chat.session = replace(chat.session, tenant_id=TENANT, actor=chat.actor)
    chat.active = False
    assert chat.post("ask", {"message": "hi"})[0] == 403
    chat.active = True

    chat.channel = "VOICE"
    assert chat.post("ask", {"message": "hi"})[0] == 403
    chat.channel = "WEB"

    chat.scopes[CONTACT_MESSAGE]["thread_revision"] = 99
    assert chat.post("ask", {"message": "hi"})[0] == 403
    chat.sync_revisions()

    chat.grants[CONTACT_MESSAGE].link["revoked_at"] = NOW
    assert chat.post("ask", {"message": "hi"})[0] == 403
    chat.grants[CONTACT_MESSAGE].link["revoked_at"] = None

    chat.canary = False
    st, body, _ = chat.post("ask", {"message": "hi"})
    assert st == 422 and body["code"] == "CAPABILITY_UNAVAILABLE"


def test_traveler_verify_gate_and_unlinked_cannot_read_order(chat):
    # 未驗身且未持有 traveler:work:read 的旅客：不可讀訂單，只能走驗身入口
    chat.session = replace(chat.session, capabilities=frozenset({CONTACT_VERIFY}))
    assert chat.get()[0] == 403

    # 未組裝 verifier -> BoundSessions 不允許該 capability（403），即使直接建立 Application 無 verifier 亦回 422
    unconfigured = chat.make_app(with_verifier=False)
    st, _, _ = call(unconfigured, "POST", "/v1/traveler/verify", token="guest",
                    body={"challenge_id": CHALLENGE_ID, "code": "123456"},
                    headers={"HTTP_IDEMPOTENCY_KEY": "v-0"})
    assert st == 403
    unconfigured._traveler_work = replace(unconfigured._traveler_work, verifier=None)
    unconfigured._sessions = SimpleNamespace(resolve=lambda _: chat.session)
    st, body, _ = call(unconfigured, "POST", "/v1/traveler/verify", token="guest",
                       body={"challenge_id": CHALLENGE_ID, "code": "123456"},
                       headers={"HTTP_IDEMPOTENCY_KEY": "v-0"})
    assert st == 422 and body["code"] == "CAPABILITY_UNAVAILABLE"

    def make_challenge(*, verified_at=NOW, expires_at=END, subject=ref(4)):
        return dict(
            schema_version="1.1",
            tenant_id=TENANT,
            challenge=ref(55) | {"id": CHALLENGE_ID},
            conversation=ref(3),
            channel_identity=ref(5),
            subject=subject,
            method="OTP",
            issued_at=NOW,
            verified_at=verified_at,
            expires_at=expires_at,
            evidence_ref=ref(8) if verified_at else None,
        )

    expected = dict(conversation=ref(3), channel_identity=ref(5), subject=ref(4))

    # 1. 錯碼 -> FAILED，不回傳 work_id 或訂單資料，NUL code 回 400
    chat.verifier = lambda c, ctx, *, challenge_id, code, key: dict(status="FAILED")
    st, res, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "000000"})
    assert (st, res) == (200, {"status": "FAILED", "challenge_id": CHALLENGE_ID})
    assert chat.verify({"challenge_id": CHALLENGE_ID, "code": "12\x0034"})[0] == 400
    assert chat.verify({"challenge_id": CHALLENGE_ID, "code": "123456"}, key="v\x001")[0] == 400

    # 2. 即使 verifier 誤回 VERIFIED，若主體不符或已過期，identity_challenge_state 仍須擋下
    chat.verifier = lambda c, ctx, *, challenge_id, code, key: dict(
        status="VERIFIED", challenge=make_challenge(subject=ref(99)), expected=expected, work_id=chat.work_id,
    )
    st, res, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "123456"})
    assert (st, res) == (200, {"status": "MISMATCH", "challenge_id": CHALLENGE_ID})

    chat.verifier = lambda c, ctx, *, challenge_id, code, key: dict(
        status="VERIFIED", challenge=make_challenge(expires_at=NOW), expected=expected, work_id=chat.work_id,
    )
    st, res, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "123456"})
    assert (st, res) == (200, {"status": "EXPIRED", "challenge_id": CHALLENGE_ID})

    # 3. F7 Probe 1：目錄內連結全部已撤銷或 challenge_id 不符時，即使 verifier 回 VERIFIED 也必須拒絕
    for g in chat.grants.values():
        g.link["revoked_at"] = NOW
    chat.verifier = lambda c, ctx, *, challenge_id, code, key: dict(
        status="VERIFIED", challenge=make_challenge(), expected=expected, work_id=chat.work_id,
    )
    st, res, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "123456"})
    assert (st, res) == (200, {"status": "FAILED", "challenge_id": CHALLENGE_ID})
    assert "work_id" not in res
    assert chat.get()[0] == 403

    # challenge_id 不符現有 grant 也必須拒絕
    for g in chat.grants.values():
        g.link["revoked_at"] = None
    st, res, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "123456"})
    assert (st, res) == (200, {"status": "FAILED", "challenge_id": CHALLENGE_ID})

    # 4. 合法驗身：verifier 建立／更新連結並讀回確認有效且屬本人，才回 VERIFIED + work_id
    def linking_verifier(c, ctx, *, challenge_id, code, key):
        ch = make_challenge()
        chat.grants[READ].link["revoked_at"] = None
        chat.grants[READ].link["challenge"] = ch
        chat.grants[READ].link["identity"]["proof"] = ch["evidence_ref"]
        chat.session = replace(chat.session, capabilities=frozenset({READ, CONTACT_READ, CONTACT_MESSAGE, CONTACT_VERIFY}))
        return dict(status="VERIFIED", challenge=ch, expected=expected, work_id=chat.work_id)

    chat.verifier = linking_verifier
    st, res, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "123456"})
    assert st == 200 and res == dict(
        status="VERIFIED", challenge_id=CHALLENGE_ID, verified_at=NOW, work_id=chat.work_id,
    )
    assert "order" not in res and "cost" not in str(res)
    # 同一旅客驗身後可讀本人工作；撤銷連結後再次拒絕
    assert chat.get()[0] == 200
    for g in chat.grants.values():
        g.link["revoked_at"] = NOW
    assert chat.get()[0] == 403
    assert chat.post("ask", {"message": "after revoke"})[0] == 403


def test_traveler_verify_rolls_back_on_post_verifier_failure_and_handles_replay(chat, monkeypatch):
    from contextlib import contextmanager
    from psycopg.errors import UniqueViolation

    tx_log = []

    @contextmanager
    def recording_tx(tenant):
        tx_log.append("BEGIN")
        try:
            yield chat.app._traveler_work.repository._connection_factory().__enter__()
        except BaseException:
            tx_log.append("ROLLBACK")
            raise
        else:
            tx_log.append("COMMIT")

    monkeypatch.setattr(chat.app._traveler_work.repository, "short_tx", recording_tx)

    def make_challenge(*, verified_at=NOW, expires_at=END, subject=ref(4)):
        return dict(
            schema_version="1.1",
            tenant_id=TENANT,
            challenge=ref(55) | {"id": CHALLENGE_ID},
            conversation=ref(3),
            channel_identity=ref(5),
            subject=subject,
            method="OTP",
            issued_at=NOW,
            verified_at=verified_at,
            expires_at=expires_at,
            evidence_ref=ref(8) if verified_at else None,
        )

    expected = dict(conversation=ref(3), channel_identity=ref(5), subject=ref(4))
    chat.session = replace(chat.session, capabilities=frozenset({CONTACT_VERIFY}))

    # F10-1: verifier 寫入後讀回失敗 -> 回 200 FAILED 且必須 ROLLBACK（不得 COMMIT）
    tx_log.clear()
    chat.grants[READ].link["revoked_at"] = NOW
    chat.verifier = lambda c, ctx, *, challenge_id, code, key: (
        tx_log.append("WRITE_LINK_AND_GRANT")
        or dict(status="VERIFIED", challenge=make_challenge(), expected=expected, work_id=chat.work_id)
    )
    st, res, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "654321"})
    assert (st, res) == (200, {"status": "FAILED", "challenge_id": CHALLENGE_ID})
    assert tx_log == ["BEGIN", "WRITE_LINK_AND_GRANT", "ROLLBACK"]

    # F10-2: verifier 寫入後主體不符 -> 回 200 MISMATCH 且必須 ROLLBACK
    tx_log.clear()
    chat.verifier = lambda c, ctx, *, challenge_id, code, key: (
        tx_log.append("WRITE_LINK_AND_GRANT")
        or dict(status="VERIFIED", challenge=make_challenge(subject=ref(99)), expected=expected, work_id=chat.work_id)
    )
    st, res, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "654321"})
    assert (st, res) == (200, {"status": "MISMATCH", "challenge_id": CHALLENGE_ID})
    assert tx_log == ["BEGIN", "WRITE_LINK_AND_GRANT", "ROLLBACK"]

    # F10-3: verifier 自己回 FAILED（如錯碼） -> 正常 COMMIT 以保留錯碼計數
    tx_log.clear()
    chat.verifier = lambda c, ctx, *, challenge_id, code, key: dict(status="FAILED")
    st, res, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "000000"})
    assert (st, res) == (200, {"status": "FAILED", "challenge_id": CHALLENGE_ID})
    assert tx_log == ["BEGIN", "COMMIT"]

    # F11: 底層 UniqueViolation -> ROLLBACK 且回 409 CHALLENGE_ALREADY_USED，不回 500
    tx_log.clear()

    def dup_error(c, ctx, *, challenge_id, code, key):
        raise UniqueViolation("duplicate key value violates unique constraint")

    chat.verifier = dup_error
    st, res, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "654321"})
    assert st == 409 and res["code"] == "CHALLENGE_ALREADY_USED"
    assert tx_log == ["BEGIN", "ROLLBACK"]

    # 小項 2: 主授權保留原 challenge_id，附屬用途為確定性 UUIDv5 且各用途相異
    assert traveler_mod.derived_grant_challenge_id(TENANT, CHALLENGE_ID, READ) == CHALLENGE_ID
    c_read_1 = traveler_mod.derived_grant_challenge_id(TENANT, CHALLENGE_ID, CONTACT_READ)
    c_read_2 = traveler_mod.derived_grant_challenge_id(TENANT, CHALLENGE_ID, CONTACT_READ)
    c_msg = traveler_mod.derived_grant_challenge_id(TENANT, CHALLENGE_ID, CONTACT_MESSAGE)
    assert c_read_1 == c_read_2 and c_read_1 != CHALLENGE_ID and c_read_1 != c_msg


def test_establish_verified_link_replays_existing_grant_and_rejects_misuse(monkeypatch):
    monkeypatch.setattr(ownership, "database_now", lambda _: NOW)
    monkeypatch.setattr(ownership, "locked_lease", lambda c, tid, **kw: None)
    monkeypatch.setattr(traveler_mod, "append_verified_identity",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不應重複寫入 identity_link")))
    monkeypatch.setattr(traveler_mod.thread_scope, "issue_grant",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("不應重複寫入 session_grant")))

    link_id = ref(71)["id"]
    grant_read = ref(81)["id"]
    grant_contact = ref(82)["id"]
    session_id = ref(12)["id"]
    case_id = ref(13)["id"]
    work_id = ref(14)["id"]
    thread_id = ref(10)["id"]
    conv_id = ref(3)["id"]
    ch_ident_id = ref(5)["id"]
    subject_id = ref(4)["id"]
    proof_id = ref(8)["id"]
    challenge = dict(
        schema_version="1.1", tenant_id=TENANT, challenge=ref(55) | {"id": CHALLENGE_ID},
        conversation=ref(3), channel_identity=ref(5), subject=ref(4), method="OTP",
        issued_at=NOW, verified_at=NOW, expires_at=END, evidence_ref=ref(8),
    )
    c_contact = traveler_mod.derived_grant_challenge_id(TENANT, CHALLENGE_ID, CONTACT_READ)
    end_dt = datetime.fromisoformat(END.replace("Z", "+00:00"))
    now_dt = datetime.fromisoformat(NOW.replace("Z", "+00:00"))

    def make_conn(existing_row, grant_rows):
        fake = Mock()

        def sql(query, params=()):
            _assert_no_append_only_row_lock(query)
            res = Mock()
            if "pg_advisory_xact_lock" in query:
                pass
            elif "FROM session_grant g" in query:
                res.fetchone.return_value = existing_row
            elif "FROM session_grant" in query:
                res.fetchall.return_value = grant_rows
            elif "FROM case_record c JOIN work w" in query:
                res.fetchone.return_value = (2, 1, 1, 3)
            elif "SELECT count(*) FROM conversation_event" in query:
                res.fetchone.return_value = (1,)
            else:
                pytest.fail(f"unexpected SQL: {query}")
            return res

        fake.execute.side_effect = sql
        return fake

    base_row = (
        grant_read, session_id, case_id, conv_id, link_id, 1, ch_ident_id, subject_id,
        work_id, READ, "OTP", proof_id, now_dt, now_dt, end_dt, end_dt, "VERIFIED", False,
    )
    rows = [
        (grant_read, READ, work_id, CHALLENGE_ID, end_dt),
        (grant_contact, CONTACT_READ, work_id, c_contact, end_dt),
    ]
    kwargs = dict(
        tenant_id=TENANT, environment="PRODUCTION", case_id=case_id, work_id=work_id,
        thread_id=thread_id, session_id=session_id, conversation_id=conv_id,
        channel_identity_id=ch_ident_id, subject_id=subject_id, link_id=ref(99)["id"],
        challenge=challenge, grants={READ: work_id, CONTACT_READ: work_id}, expires_at=END,
    )

    primary, issued = traveler_mod.establish_verified_link(make_conn(base_row, rows), **kwargs)
    assert primary["identity"]["link"]["id"] == link_id
    assert primary["identity_grant"]["id"] == grant_read
    assert primary["challenge"]["challenge"]["id"] == CHALLENGE_ID
    assert issued[CONTACT_READ]["identity_grant"]["id"] == grant_contact

    revoked_row = (*base_row[:16], "REVOKED", False)
    with pytest.raises(traveler_mod._VerifyRejected) as exc_rev:
        traveler_mod.establish_verified_link(make_conn(revoked_row, rows), **kwargs)
    assert exc_rev.value.status == "FAILED"

    expired_row = (*base_row[:15], now_dt, "VERIFIED", False)
    with pytest.raises(traveler_mod._VerifyRejected) as exc_exp:
        traveler_mod.establish_verified_link(make_conn(expired_row, rows), **kwargs)
    assert exc_exp.value.status == "EXPIRED"

    mismatch_row = (*base_row[:7], ref(99)["id"], *base_row[8:])
    with pytest.raises(traveler_mod._VerifyRejected) as exc_mis:
        traveler_mod.establish_verified_link(make_conn(mismatch_row, rows), **kwargs)
    assert exc_mis.value.status == "MISMATCH"


_APPEND_ONLY_IDENTITY_TABLES = re.compile(r"\b(session_grant|identity_link)\b", re.IGNORECASE)
_ROW_LOCK_CLAUSE = re.compile(r"\bFOR\s+(?:NO\s+KEY\s+UPDATE|KEY\s+SHARE|UPDATE|SHARE)\b", re.IGNORECASE)


def _assert_no_append_only_row_lock(query: str) -> None:
    """模擬 0015_conversation_thread.up.sql：app_role 對 append-only 表僅有 SELECT, INSERT，不可加行鎖。"""
    table = _APPEND_ONLY_IDENTITY_TABLES.search(query)
    if table and _ROW_LOCK_CLAUSE.search(query):
        raise InsufficientPrivilege(f"permission denied for table {table.group(1)}")


def test_establish_verified_link_first_create_and_wsgi_verify_forbid_append_only_row_locks(chat, monkeypatch):
    # F12 回歸：依 0015 DDL，session_grant／identity_link 無 UPDATE 權限，首次建立與重送均不得加 FOR SHARE/UPDATE。
    monkeypatch.setattr(ownership, "database_now", lambda _: NOW)
    link_id = ref(71)["id"]
    proof_id = ref(8)["id"]
    order_id = ref(9)["id"]
    ch_ident_id = ref(5)["id"]
    subject_id = ref(4)["id"]
    c_contact = traveler_mod.derived_grant_challenge_id(TENANT, CHALLENGE_ID, CONTACT_READ)
    now_dt = datetime.fromisoformat(NOW.replace("Z", "+00:00"))
    end_dt = datetime.fromisoformat(END.replace("Z", "+00:00"))
    challenge = dict(
        schema_version="1.1", tenant_id=TENANT, challenge=ref(55) | {"id": CHALLENGE_ID},
        conversation=ref(3), channel_identity=ref(5), subject=ref(4), method="OTP",
        issued_at=NOW, verified_at=NOW, expires_at=END, evidence_ref=ref(8),
    )

    # 1. 直接呼叫 establish_verified_link 首次建立路徑（existing_row=None）
    direct_appends = []
    direct_issues = []
    monkeypatch.setattr(ownership, "locked_lease", lambda c, tid, **kw: None)
    monkeypatch.setattr(
        traveler_mod, "append_verified_identity",
        lambda c, *, tenant_id, case_id, ids: direct_appends.append((tenant_id, case_id, ids.link_id, ids.proof_id)),
    )
    monkeypatch.setattr(
        traveler_mod.thread_scope, "issue_grant",
        lambda c, link, *, session_id: direct_issues.append(
            (link["purpose"], link["challenge"]["challenge"]["id"], session_id),
        ),
    )

    direct_conn = Mock()

    def direct_sql(query, params=()):
        _assert_no_append_only_row_lock(query)
        res = Mock()
        if "pg_advisory_xact_lock" in query:
            pass
        elif "FROM session_grant g" in query:
            res.fetchone.return_value = None
        elif "FROM identity_link" in query:
            res.fetchone.return_value = (1, "VERIFIED", proof_id)
        elif "FROM case_record c JOIN work w" in query:
            res.fetchone.return_value = (2, 1, 1, 3)
        elif "SELECT count(*) FROM conversation_event" in query:
            res.fetchone.return_value = (1,)
        else:
            pytest.fail(f"unexpected SQL: {query}")
        return res

    direct_conn.execute.side_effect = direct_sql
    primary, issued = traveler_mod.establish_verified_link(
        direct_conn,
        tenant_id=TENANT, environment="PRODUCTION", case_id=chat.case_id, work_id=chat.work_id,
        thread_id=chat.thread_id, session_id=chat.session_id, conversation_id=chat.conv_id,
        channel_identity_id=ch_ident_id, subject_id=subject_id, link_id=link_id,
        challenge=challenge, grants={READ: order_id, CONTACT_READ: chat.work_id}, expires_at=END,
    )
    assert primary["identity"]["link"]["id"] == link_id
    assert primary["challenge"]["challenge"]["id"] == CHALLENGE_ID
    assert issued[CONTACT_READ]["resource"]["id"] == chat.work_id
    assert direct_appends == [(TENANT, chat.case_id, link_id, proof_id)]
    assert direct_issues == [
        (READ, CHALLENGE_ID, chat.session_id),
        (CONTACT_READ, c_contact, chat.session_id),
    ]

    # 2. 正式 WSGI POST /v1/traveler/verify -> verify_identity -> establish_verified_link（首次建立 + 同挑戰重送）
    persisted_primary_row = None
    persisted_grants = []
    wsgi_appends = []
    wsgi_issues = []

    monkeypatch.setattr(ownership, "locked_lease", lambda c, tid, **kw: chat.lease)
    monkeypatch.setattr(
        traveler_mod, "append_verified_identity",
        lambda c, *, tenant_id, case_id, ids: wsgi_appends.append(ids.link_id),
    )

    def record_grant(c, link, *, session_id):
        nonlocal persisted_primary_row
        grant_id = link["identity_grant"]["id"]
        purpose = link["purpose"]
        resource_id = link["resource"]["id"]
        ch_id = link["challenge"]["challenge"]["id"]
        wsgi_issues.append((purpose, ch_id, grant_id))
        persisted_grants.append((grant_id, purpose, resource_id, ch_id, end_dt))
        if purpose == READ:
            persisted_primary_row = (
                grant_id, session_id, chat.case_id, chat.conv_id, link_id, 1,
                ch_ident_id, subject_id, resource_id, purpose, "OTP", proof_id,
                now_dt, now_dt, end_dt, end_dt, "VERIFIED", False,
            )

    monkeypatch.setattr(traveler_mod.thread_scope, "issue_grant", record_grant)

    conn = chat.app._traveler_work.repository._connection_factory().__enter__()
    base_sql = conn.execute.side_effect

    def guarded_sql(query, params=()):
        _assert_no_append_only_row_lock(query)
        res = Mock()
        if "FROM session_grant g" in query:
            res.fetchone.return_value = persisted_primary_row
            return res
        if "FROM session_grant" in query:
            res.fetchall.return_value = list(persisted_grants)
            return res
        if "FROM identity_link" in query:
            res.fetchone.return_value = (1, "VERIFIED", proof_id) if wsgi_appends else None
            return res
        if "SELECT count(*) FROM conversation_event" in query:
            res.fetchone.return_value = (len(chat.events),)
            return res
        return base_sql(query, params)

    conn.execute.side_effect = guarded_sql
    chat.session = replace(chat.session, capabilities=frozenset({CONTACT_VERIFY}))
    expected = dict(conversation=ref(3), channel_identity=ref(5), subject=ref(4))

    def real_link_verifier(c, ctx, *, challenge_id, code, key):
        ch = dict(challenge, challenge=ref(55) | {"id": challenge_id})
        p_link, bindings = traveler_mod.establish_verified_link(
            c,
            tenant_id=ctx.tenant_id, environment="PRODUCTION", case_id=chat.case_id, work_id=chat.work_id,
            thread_id=chat.thread_id, session_id=ctx.session_id, conversation_id=chat.conv_id,
            channel_identity_id=ch_ident_id, subject_id=subject_id, link_id=link_id,
            challenge=ch, grants={READ: order_id, CONTACT_READ: chat.work_id}, expires_at=END,
        )
        chat.grants[READ].link = p_link
        chat.scopes[READ] = bindings[READ]
        return dict(status="VERIFIED", challenge=ch, expected=expected, work_id=chat.work_id)

    chat.verifier = real_link_verifier

    st_first, res_first, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "654321"}, key="verify-first")
    assert st_first == 200 and res_first == {
        "status": "VERIFIED", "challenge_id": CHALLENGE_ID, "verified_at": NOW, "work_id": chat.work_id,
    }
    assert len(wsgi_appends) == 1 and len(wsgi_issues) == 2

    st_replay, res_replay, _ = chat.verify({"challenge_id": CHALLENGE_ID, "code": "654321"}, key="verify-replay")
    assert st_replay == 200 and res_replay == {
        "status": "VERIFIED", "challenge_id": CHALLENGE_ID, "verified_at": NOW, "work_id": chat.work_id,
    }
    assert len(wsgi_appends) == 1 and len(wsgi_issues) == 2


@pytest.mark.parametrize("with_events", [True, False])
@pytest.mark.parametrize("order", ["web_first", "voice_first"])
def test_contact_sessions_ordering_is_deterministic_across_uuid_orders(chat, monkeypatch, with_events, order):
    """F13: channel_session 無 created_at 且 DB 依隨機 s.id 排序；contact.sessions 須固定將已斷線／已結束置前、進行中置後。"""
    web_session = dict(
        schema_version="1.0", tenant_id=TENANT, session=ref(12), conversation=ref(3),
        provider_session_ref="prov-web", status="ACTIVE", case=ref(13),
    )
    voice_session = dict(
        schema_version="1.0", tenant_id=TENANT, session=ref(31), conversation=ref(32),
        provider_session_ref="prov-voice", status="DISCONNECTED", case=ref(13),
    )
    sessions_ordered = [web_session, voice_session] if order == "web_first" else [voice_session, web_session]
    base_history = chat.build_history

    def reordered_history():
        hist = base_history()
        hist["conversations"].append(dict(
            schema_version="1.1", tenant_id=TENANT, conversation=ref(32),
            channel_type="VOICE", external_ref="ext-32", account=ref(21),
        ))
        hist["sessions"] = list(sessions_ordered)
        return hist

    if with_events:
        st, ask_res, _ = chat.post("ask", {"message": "確認排序"}, key=MSG_KEY_1)
        assert (st, ask_res["outcome"]) == (200, "CREATED")
        chat.sync_revisions()
        monkeypatch.setattr(text, "load_text_thread_state", lambda conn, *, thread_id: reordered_history())
        st, view, _ = chat.get()
        assert st == 200
        assert view["contact"]["sessions"] == [
            {"channel": "VOICE", "status": "DISCONNECTED"},
            {"channel": "WEB", "status": "ACTIVE"},
        ]
    else:
        chat.events.clear()
        chat.sync_revisions()
        assert traveler_mod.TravelerWork._project_sessions(reordered_history(), TENANT, chat.case_id) == [
            {"channel": "VOICE", "status": "DISCONNECTED"},
            {"channel": "WEB", "status": "ACTIVE"},
        ]
