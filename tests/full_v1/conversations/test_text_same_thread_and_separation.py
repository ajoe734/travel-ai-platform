"""合成測試（[same_thread]、[text_handoff]）：跨渠道同案續接、改期失效、外部關單不關 Work、草稿／備註／已送分離與重試不造已讀。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import json
from unittest.mock import Mock

import pytest
from jsonschema import ValidationError

from connectors.messaging import (
    EnvelopeValidationError,
    RawWebhookRequest,
    ScopeMismatchError,
    SignedTextWebhookVerifier,
    TextChannelAdapter,
    VerifiedExternalConversationCloseEnvelope,
    WebhookAccountConfig,
    compute_webhook_signature,
    default_text_capabilities,
)
from db.repository import conversation_repository, outbox_inbox_repository
from services.conversations import text
from services.conversations.handoff import AiOutput, HandoffState
from services.conversations.identity_resolution import (
    CaseView,
    IdentityResolver,
    Subject,
    VerifiedLink,
)
from services.conversations.outbound import ReplyAccess
from services.conversations.text import (
    ReplyAuthorizationError,
    TextReplyDraft,
    TextSessionRecipientDirectory,
    TextThreadBinding,
    apply_external_conversation_close,
    apply_text_delivery_receipt,
    create_text_reply_draft,
    ingest_text_inbound,
    load_text_thread_state,
    persist_external_conversation_close,
    prepare_text_ai_reply_event,
    record_text_human_reply_event,
    separate_text_thread_artifacts,
)
from specs.full_v1.shared.validation import validate
from tests.full_v1.contracts.test_thread_scope import BASE, BINDING, LINK, PROPOSAL, ref
from tests.full_v1.conversations.test_inbound import STORED_ID, inbox_replay_cases
from tests.full_v1.conversations.test_text_mapping import (
    ACTOR_AI,
    ACTOR_CUSTOMER,
    ACTOR_HUMAN,
    CASE_ID,
    CORRELATION_ID,
    EXPIRES,
    HASH_A,
    LATER,
    NOW,
    OTHER_TENANT,
    TENANT,
    THREAD_ID,
    _adapter,
    _binding,
    _envelope,
    _granted_opt_in,
    _lease,
    _terms,
    uid,
)
from tests.full_v1.conversations.test_text_delivery_mapping import _receipt


SYNTHETIC_SECRET = "fixture-close-hmac-key-not-real-01"


def _scale_twd(currency: str, revision: str) -> int | None:
    return 0 if (currency, revision) == ("TWD", "twd-0") else None


def _source_citation(adapter: TextChannelAdapter, *, source_id: int = 801, scope_id: int = 802, ref_id: int = 803) -> dict:
    return {
        "schema_version": "1.1",
        "tenant_id": TENANT,
        "source": {
            "schema_version": "1.0",
            "tenant_id": TENANT,
            "source": {"tenant_id": TENANT, "id": uid(source_id)},
            "account": {"tenant_id": TENANT, "id": adapter.account_id},
            "scope": {"tenant_id": TENANT, "id": uid(scope_id)},
            "external_ref": "quote-src-1",
            "source_revision": "rev-1",
            "observed_at": NOW,
            "purpose": "QUOTE",
            "usage": "ACTIVE",
        },
        "payload_hash": HASH_A,
        "visibility": "traveler_visible",
        "evidence_ref": {"tenant_id": TENANT, "id": uid(ref_id)},
    }


def test_provisional_blocked_and_verified_cross_channel_keeps_same_case_work_proposal_and_source() -> None:
    line = _adapter("LINE", 201)
    web = _adapter("WEB", 202)
    email = _adapter("EMAIL", 203)

    line_subject = Subject(TENANT, line.channel_scope_id, "line-user-1")
    web_subject_unverified = Subject(TENANT, web.channel_scope_id, "web-same-name")
    web_subject_verified = Subject(TENANT, web.channel_scope_id, "web-verified-1")
    email_subject_verified = Subject(TENANT, email.channel_scope_id, "email-verified-1")

    links = {
        line_subject: VerifiedLink(line_subject, "traveler-1", "proof-line"),
        web_subject_verified: VerifiedLink(web_subject_verified, "traveler-1", "proof-web"),
        email_subject_verified: VerifiedLink(email_subject_verified, "traveler-1", "proof-email"),
    }
    case_view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda value: links.get(value),
        lambda *scope: case_view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )

    # 1. LINE 已驗證開案
    recipients = TextSessionRecipientDirectory()
    line_binding = _binding(conversation_num=101, session_num=301)
    step1 = ingest_text_inbound(
        adapter=line,
        envelope=_envelope(
            line,
            source_event_id="line-1",
            external_conversation_ref="line-room-1",
            provider_session_ref="line-sess-1",
            external_actor_ref="line-user-1",
            display_name="同名旅客",
            text="想預訂 12/25 雙人房",
        ),
        binding=line_binding,
        event_id=uid(701),
        resolver=resolver,
        recipient_directory=recipients,
    )
    assert step1.continuation == case_view

    # 2. WEB 同名但未驗證（provisional）：不合併身份、不得讀取原案
    provisional = ingest_text_inbound(
        adapter=web,
        envelope=_envelope(
            web,
            source_event_id="web-prov-1",
            external_conversation_ref="web-room-prov",
            provider_session_ref="web-sess-prov",
            external_actor_ref="web-same-name",
            display_name="同名旅客",
            text="我是剛才 LINE 的旅客，幫我查訂單",
        ),
        binding=_binding(conversation_num=199, session_num=399, case_id=CASE_ID),
        event_id=uid(702),
        previous_thread=None,
        resolver=resolver,
    )
    assert provisional.continuation is None

    # 3. WEB 驗證後轉入同一 Thread，沿用同一 Case / Work / Proposal / 金額 / 到期日 / 來源
    web_subject_uuid = Subject(TENANT, web.channel_scope_id, uid(705))
    links[web_subject_uuid] = VerifiedLink(web_subject_uuid, "traveler-1", "proof-web-uuid")
    web_binding = _binding(conversation_num=102, session_num=302)
    step2 = ingest_text_inbound(
        adapter=web,
        envelope=_envelope(
            web,
            source_event_id="web-verified-1",
            external_conversation_ref="web-room-1",
            provider_session_ref="web-sess-1",
            external_actor_ref=uid(705),
            text="我已完成驗證，繼續確認報價",
        ),
        binding=web_binding,
        event_id=uid(703),
        previous_thread=step1.thread,
        resolver=resolver,
        recipient_directory=recipients,
    )
    assert step2.continuation == case_view
    assert step2.thread["thread"] == step1.thread["thread"]
    assert step2.thread["cases"] == [{"tenant_id": TENANT, "id": CASE_ID}]

    proposal_binding = dict(
        deepcopy(BINDING),
        thread=ref(10),
        thread_revision=step2.thread["revision"],
        session=ref(302),
        conversation=ref(102),
        channel_identity=ref(704),
        subject=ref(705),
        identity_grant=ref(706),
        case=ref(20),
        owner=ref(31),
        owner_epoch=1,
        owner_revision=0,
    )
    proposal = dict(deepcopy(PROPOSAL), binding=proposal_binding, expires_at=EXPIRES)
    context = dict(
        BASE,
        binding=proposal_binding,
        latest_events=[],
        evidence_links=[],
        receipts=[],
        open_proposals=[proposal["proposal"]],
    )
    identity = dict(
        deepcopy(LINK["identity"]),
        conversation=ref(102),
        subject=ref(705),
        channel_identity=ref(704),
    )
    challenge = dict(
        deepcopy(LINK["challenge"]),
        conversation=ref(102),
        subject=ref(705),
        channel_identity=ref(704),
        expires_at=EXPIRES,
    )
    identity_link = dict(
        deepcopy(LINK),
        identity=identity,
        challenge=challenge,
        identity_grant=ref(706),
        case=ref(20),
        expires_at=EXPIRES,
    )
    # Use UUID-backed external_actor_ref matching subject ref(705)
    citation = _source_citation(web)
    ai_reply = prepare_text_ai_reply_event(
        adapter=web,
        thread=step2.thread,
        session_id=web_binding.session_id,
        event_id=uid(710),
        causation_id=step2.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_AI,
        owner_epoch=1,
        owner_lease=_lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI),
        output=AiOutput(TENANT, CASE_ID, "REPLY", "quote-turn", 0),
        subject=web_subject_uuid,
        access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
        locale="zh-TW",
        purpose="ORDER_TERMS",
        read_terms=lambda *_: _terms(),
        scale_for=_scale_twd,
        occurred_at=LATER,
        received_at=LATER,
        order_id="order-1",
        content_ref_id=uid(711),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(web, external_actor_ref=uid(705), purpose="ORDER_TERMS"),
        now=LATER,
        proposal=proposal,
        current_proposal=deepcopy(proposal),
        agent_context=context,
        identity_link=identity_link,
        evidence_links=(citation,),
    )
    assert ai_reply.event["proposal"] == proposal["proposal"]
    assert ai_reply.event["proposal_revision"] == proposal["proposal_revision"]
    assert ai_reply.event["evidence_links"] == [citation]
    assert "TWD 2480" in ai_reply.rendered_text

    # 4. 旅客在 EMAIL 改日期 -> demand_revision 改變，舊 proposal 失效且不得變更 thread
    email_binding = _binding(conversation_num=103, session_num=303)
    step3 = ingest_text_inbound(
        adapter=email,
        envelope=_envelope(
            email,
            source_event_id="email-date-change",
            external_conversation_ref="email-thread-1",
            provider_session_ref="email-sess-1",
            external_actor_ref="email-verified-1",
            text="我要把入住日期改成 12/28",
        ),
        binding=email_binding,
        event_id=uid(712),
        previous_thread=ai_reply.thread,
        resolver=resolver,
        recipient_directory=recipients,
    )
    assert step3.continuation == case_view
    assert step3.thread["thread"] == step1.thread["thread"]
    assert step3.thread["cases"] == [{"tenant_id": TENANT, "id": CASE_ID}]

    # 跨渠道以 EMAIL 入站作 causation_id 回覆 WEB session 時，不得以 EMAIL actor 取代 WEB 收件人
    with pytest.raises(ScopeMismatchError, match="target session recipient"):
        prepare_text_ai_reply_event(
            adapter=web,
            thread=step3.thread,
            session_id=web_binding.session_id,
            event_id=uid(715),
            causation_id=step3.event["event_id"],
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_AI,
            owner_epoch=1,
            owner_lease=_lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI),
            output=AiOutput(TENANT, CASE_ID, "REPLY", "cross-causation-spoof", 0),
            subject=Subject(TENANT, web.channel_scope_id, "email-verified-1"),
            access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
            locale="zh-TW",
            purpose="COMPLAINT",
            read_terms=lambda *_: _terms(),
            scale_for=_scale_twd,
            occurred_at=LATER,
            received_at=LATER,
            content_ref_id=uid(716),
            recipient_resolver=recipients,
            channel_opt_in=_granted_opt_in(web, external_actor_ref="email-verified-1", purpose="COMPLAINT"),
            now=LATER,
        )

    stale_binding = dict(
        proposal_binding,
        thread_revision=step3.thread["revision"],
        demand_revision=1,
    )
    current_changed = dict(
        deepcopy(proposal),
        proposal_revision=proposal["proposal_revision"] + 1,
        binding=dict(stale_binding, demand_revision=2),
    )
    stale_context = dict(context, binding=stale_binding)
    before = deepcopy(step3.thread)
    with pytest.raises((ValueError, ReplyAuthorizationError)):
        prepare_text_ai_reply_event(
            adapter=web,
            thread=step3.thread,
            session_id=web_binding.session_id,
            event_id=uid(713),
            causation_id=step3.event["event_id"],
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_AI,
            owner_epoch=1,
            owner_lease=_lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI),
            output=AiOutput(TENANT, CASE_ID, "REPLY", "stale-quote-turn", 0),
            subject=web_subject_uuid,
            access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
            locale="zh-TW",
            purpose="ORDER_TERMS",
            read_terms=lambda *_: _terms(),
            scale_for=_scale_twd,
            occurred_at=LATER,
            received_at=LATER,
            order_id="order-1",
            content_ref_id=uid(714),
            recipient_resolver=recipients,
            channel_opt_in=_granted_opt_in(web, external_actor_ref=uid(705), purpose="ORDER_TERMS"),
            now=LATER,
            proposal=proposal,
            current_proposal=current_changed,
            agent_context=stale_context,
            identity_link=identity_link,
        )
    assert step3.thread == before


def _desk_close():
    adapter = TextChannelAdapter(
        tenant_id=TENANT,
        account_id=uid(202),
        environment="MOCK",
        channel_type="WEB",
        producer="web-desk",
        capabilities=default_text_capabilities("WEB"),
        external_inbox_ref="inbox-desk-1",
    )
    verifier = SignedTextWebhookVerifier(
        {"desk": WebhookAccountConfig("desk", adapter, SYNTHETIC_SECRET, require_timestamp=True)}
    )
    recipients = TextSessionRecipientDirectory()
    binding = _binding(conversation_num=102, session_num=302)
    inbound = ingest_text_inbound(
        adapter=adapter,
        envelope=_envelope(
            adapter,
            external_conversation_ref="desk-conv-77",
            provider_session_ref="desk-sess-77",
            external_inbox_ref="inbox-desk-1",
        ),
        binding=binding,
        event_id=uid(701),
        recipient_directory=recipients,
    )
    body = json.dumps(
        {
            "source_event_id": "desk-close-1",
            "external_conversation_ref": "desk-conv-77",
            "provider_session_ref": "desk-sess-77",
            "external_status": "RESOLVED",
            "occurred_at": LATER,
            "external_inbox_ref": "inbox-desk-1",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    sig = compute_webhook_signature("WEB", signing_secret=SYNTHETIC_SECRET, raw_body=body, timestamp=LATER)
    _, close_env = verifier.verify_external_close_envelope(
        RawWebhookRequest(
            "WEB",
            "desk",
            {"X-Webhook-Signature": sig, "X-Webhook-Timestamp": LATER},
            body,
            LATER,
        ),
        now=LATER,
    )
    return adapter, binding, recipients, inbound, close_env


@pytest.fixture
def desk_close_request(monkeypatch):
    adapter, binding, _, inbound, envelope = _desk_close()
    conn = Mock()
    conn.execute.return_value = [(uid(9001),)]
    monkeypatch.setattr(conversation_repository, "lock_thread", Mock(return_value=(TENANT, "MOCK")))
    monkeypatch.setattr(text, "load_text_thread_state", Mock(return_value=inbound.thread))
    request = dict(adapter=adapter, envelope=envelope, thread_id=THREAD_ID, session_id=binding.session_id,
                   correlation_id=CORRELATION_ID, processed_at=LATER)
    return conn, inbound.thread, request


@inbox_replay_cases
def test_external_close_inbox_replay(monkeypatch, desk_close_request, outcome, row, expected, error):
    conn, thread, request = desk_close_request
    project = Mock(wraps=text.apply_external_conversation_close)
    record, outbox, mark = Mock(), Mock(), Mock()
    monkeypatch.setattr(text, "apply_external_conversation_close", project)
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", record)
    monkeypatch.setattr(outbox_inbox_repository, "append_next_outbox_event", outbox)
    monkeypatch.setattr(outbox_inbox_repository, "mark_inbox_processed", mark)

    def submit(kind, stored, attempt):
        record.return_value = outbox_inbox_repository.InboxOutcome(kind, stored)
        return persist_external_conversation_close(
            conn, **request, inbox_event_id=uid(attempt), outbox_event_id=uid(attempt + 1),
        )

    if error:
        with pytest.raises(RuntimeError, match=error.format("close event")):
            submit(outcome, row, 851)
    else:
        result = submit(outcome, row, 851)
        assert result.inbox_event_id == STORED_ID
        if expected == "APPLY":
            assert result.outcome == "CLOSED" and result.close.open_work_ids == (uid(9001),)
            assert result.close.thread["cases"] == thread["cases"]
            assert result.close.works_closed == () and not result.close.case_closed
            replay = submit("duplicate", dict(row, processing_status="PROCESSED"), 853)
            assert replay.outcome == "DUPLICATE" and replay.inbox_event_id == STORED_ID
            assert replay.close is None
            assert record.call_count == 2
            conn.execute.assert_called_once()
            project.assert_called_once()
            outbox.assert_called_once()
            assert outbox.call_args.kwargs["tenant_id"] == TENANT
            assert outbox.call_args.kwargs["event_id"] == uid(852)
            assert outbox.call_args.kwargs["payload"]["inbox_event_id"] == STORED_ID
            mark.assert_called_once_with(conn, tenant_id=TENANT, event_id=STORED_ID, processed_at=LATER)
            return
        assert result.outcome == expected and result.close is None
    record.assert_called_once()
    conn.execute.assert_not_called()
    project.assert_not_called()
    outbox.assert_not_called()
    mark.assert_not_called()


def test_external_close_rejects_wrong_session_before_inbox(monkeypatch, desk_close_request):
    conn, _, request = desk_close_request
    record = Mock()
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", record)
    request["envelope"] = replace(request["envelope"], provider_session_ref="other")
    with pytest.raises(ScopeMismatchError, match="provider_session_ref"):
        persist_external_conversation_close(conn, **request, inbox_event_id=uid(851), outbox_event_id=uid(852))
    record.assert_not_called()


def test_external_close_rejects_empty_thread_before_inbox(monkeypatch, desk_close_request):
    conn, thread, request = desk_close_request
    thread.update(events=[], revision=0)
    record = Mock(return_value=outbox_inbox_repository.InboxOutcome(
        "duplicate", {"id": STORED_ID, "processing_status": "PROCESSED"},
    ))
    monkeypatch.setattr(outbox_inbox_repository, "record_inbound_event", record)
    with pytest.raises(ValidationError):
        persist_external_conversation_close(conn, **request, inbox_event_id=uid(851), outbox_event_id=uid(852))
    record.assert_not_called()


def test_external_helpdesk_close_does_not_close_unfinished_work_or_case() -> None:
    adapter, binding, recipients, inbound, close_env = _desk_close()
    result = apply_external_conversation_close(
        adapter=adapter,
        thread=inbound.thread,
        envelope=close_env,
        session_id=binding.session_id,
        open_work_ids=("work-refund-1", "work-booking-2"),
    )
    assert result.previous_session_status == "ACTIVE"
    assert result.external_status == "RESOLVED"
    assert result.thread["sessions"][0]["status"] == "CLOSED"
    assert result.open_work_ids == ("work-refund-1", "work-booking-2")
    assert result.works_closed == ()
    assert result.case_closed is False
    assert result.work_mutation_authorized is False
    assert result.thread["events"] == inbound.thread["events"]
    assert result.thread["cases"] == inbound.thread["cases"]

    # 多渠道同 thread：關 WEB 僅關 WEB session，LINE 保持 ACTIVE 且仍可對客回覆，已關閉 WEB 不可對客回覆
    line_adapter = TextChannelAdapter(
        tenant_id=TENANT,
        account_id=uid(201),
        environment="MOCK",
        channel_type="LINE",
        producer="line-desk",
        capabilities=default_text_capabilities("LINE"),
        external_inbox_ref="inbox-line-desk",
    )
    line_binding = _binding(conversation_num=101, session_num=301)
    multi = ingest_text_inbound(
        adapter=line_adapter,
        envelope=_envelope(
            line_adapter,
            source_event_id="line-coexist-1",
            external_conversation_ref="line-conv-1",
            provider_session_ref="line-sess-1",
            external_inbox_ref="inbox-line-desk",
        ),
        binding=line_binding,
        event_id=uid(702),
        previous_thread=inbound.thread,
        recipient_directory=recipients,
    )
    closed_multi = apply_external_conversation_close(
        adapter=adapter,
        thread=multi.thread,
        envelope=close_env,
        session_id=binding.session_id,
        open_work_ids=("work-refund-1", "work-booking-2"),
    )
    statuses = {s["session"]["id"]: s["status"] for s in closed_multi.thread["sessions"]}
    assert statuses == {binding.session_id: "CLOSED", line_binding.session_id: "ACTIVE"}

    web_subject = Subject(TENANT, adapter.channel_scope_id, "user-1")
    line_subject = Subject(TENANT, line_adapter.channel_scope_id, "user-1")
    links = {
        web_subject: VerifiedLink(web_subject, "traveler-1", "proof-web"),
        line_subject: VerifiedLink(line_subject, "traveler-1", "proof-line"),
    }
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda v: links.get(v),
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )
    with pytest.raises(ReplyAuthorizationError, match="not ACTIVE"):
        prepare_text_ai_reply_event(
            adapter=adapter,
            thread=closed_multi.thread,
            session_id=binding.session_id,
            event_id=uid(703),
            causation_id=inbound.event["event_id"],
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_AI,
            owner_epoch=1,
            owner_lease=_lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI),
            output=AiOutput(TENANT, CASE_ID, "REPLY", "closed-web-ai", 0),
            subject=web_subject,
            access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
            locale="zh-TW",
            purpose="ORDER_TERMS",
            read_terms=lambda *_: _terms(),
            scale_for=_scale_twd,
            occurred_at=LATER,
            received_at=LATER,
            order_id="order-1",
            content_ref_id=uid(704),
            recipient_resolver=recipients,
            channel_opt_in=_granted_opt_in(adapter, external_actor_ref="user-1", purpose="ORDER_TERMS"),
            now=LATER,
        )
    with pytest.raises(ReplyAuthorizationError, match="not ACTIVE"):
        record_text_human_reply_event(
            adapter=adapter,
            thread=closed_multi.thread,
            session_id=binding.session_id,
            event_id=uid(705),
            causation_id=inbound.event["event_id"],
            correlation_id=CORRELATION_ID,
            actor_id=ACTOR_HUMAN,
            owner_epoch=2,
            owner_lease=_lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN),
            owner_revision=1,
            text="不應送到已關閉 WEB session",
            occurred_at=LATER,
            received_at=LATER,
            visibility="traveler_visible",
            case_id=CASE_ID,
            content_ref_id=uid(706),
            recipient_resolver=recipients,
            channel_opt_in=_granted_opt_in(adapter, external_actor_ref="user-1", purpose="CUSTOMER_REPLY"),
            now=LATER,
        )
    # 內部備註在已關閉 session 仍可記錄；另一仍 ACTIVE 之 LINE session 仍可正常對客回覆
    note_on_closed = record_text_human_reply_event(
        adapter=adapter,
        thread=closed_multi.thread,
        session_id=binding.session_id,
        event_id=uid(707),
        causation_id=inbound.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_lease=_lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN),
        owner_revision=1,
        text="外部關單後內部追蹤備註",
        occurred_at=LATER,
        received_at=LATER,
        visibility="internal",
        case_id=CASE_ID,
        content_ref_id=uid(708),
        now=LATER,
    )
    assert note_on_closed.event["visibility"] == "internal"
    line_reply = prepare_text_ai_reply_event(
        adapter=line_adapter,
        thread=note_on_closed.thread,
        session_id=line_binding.session_id,
        event_id=uid(709),
        causation_id=multi.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_AI,
        owner_epoch=1,
        owner_lease=_lease("AI_ACTIVE", epoch=1, owner_id=ACTOR_AI),
        output=AiOutput(TENANT, CASE_ID, "REPLY", "open-line-ai", 0),
        subject=line_subject,
        access=ReplyAccess(resolver, lambda *_: HandoffState(TENANT, CASE_ID, "AI", 0)),
        locale="zh-TW",
        purpose="ORDER_TERMS",
        read_terms=lambda *_: _terms(),
        scale_for=_scale_twd,
        occurred_at=LATER,
        received_at=LATER,
        order_id="order-1",
        content_ref_id=uid(710),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(line_adapter, external_actor_ref="user-1", purpose="ORDER_TERMS"),
        now=LATER,
    )
    assert line_reply.event["event_type"] == "AI_RESPONSE"

    # 耐久外部關單路徑（persist_external_conversation_close + load_text_thread_state）
    class _R:
        def __init__(self, row=None):
            self.row = row

        def fetchone(self):
            return self.row

        def __iter__(self):
            return iter(self.row or ())

    class _CloseConn:
        def __init__(self):
            self.inbox: dict[tuple, tuple] = {}
            self.outbox: list[tuple] = []
            self.conflicts: list[tuple] = []
            self.touched_lease_or_work = False

        def execute(self, sql, args=()):
            norm = " ".join(sql.split())
            if norm.startswith("SELECT id::text,CASE environment"):
                return _R((TENANT, "MOCK"))
            if norm.startswith("SELECT pg_advisory_xact_lock"):
                return _R()
            if norm.startswith("SELECT case_id FROM thread_case"):
                return _R([(CASE_ID,)])
            if norm.startswith("SELECT id,account_id,channel,external_ref FROM channel_conversation"):
                return _R([
                    (binding.conversation_id, adapter.account_id, "WEB", "desk-conv-77"),
                    (line_binding.conversation_id, line_adapter.account_id, "LINE", "line-conv-1"),
                ])
            if norm.startswith("SELECT s.id,s.conversation_id,s.provider_ref"):
                return _R([
                    (binding.session_id, binding.conversation_id, "desk-sess-77", "ACTIVE", CASE_ID, None),
                    (line_binding.session_id, line_binding.conversation_id, "line-sess-1", "ACTIVE", CASE_ID, None),
                ])
            if norm.startswith("SELECT envelope FROM conversation_event"):
                return _R([(ev,) for ev in multi.thread["events"]])
            if norm.startswith("SELECT aggregate_id::text FROM outbox_event"):
                tenant, tid = args
                return _R([
                    (row[3],) for row in self.outbox
                    if row[0] == tenant and row[2] == "ChannelSession"
                    and row[5] == "EXTERNAL_CONVERSATION_CLOSED"
                    and row[10].get("thread_id") == tid
                ])
            if norm.startswith("SELECT id::text FROM work"):
                return _R([(uid(9001),)])
            if norm.startswith("INSERT INTO inbox_event "):
                tenant, eid, account, env, producer, source, raw_hash, raw_payload = args
                key = (tenant, account, env, producer, source)
                if key in self.inbox:
                    return _R()
                row = (*args, NOW, "RECEIVED", None)
                self.inbox[key] = row
                return _R(row)
            if "FROM inbox_event" in norm and "FOR UPDATE" in norm:
                return _R(self.inbox[args])
            if norm.startswith("INSERT INTO inbox_event_conflict"):
                self.conflicts.append(args)
                return _R()
            if norm.startswith("UPDATE inbox_event SET processing_status = 'QUARANTINED'"):
                tenant, eid = args
                for k, row in self.inbox.items():
                    if k[0] == tenant and row[1] == eid:
                        self.inbox[k] = (*row[:9], "QUARANTINED", row[10])
                        break
                return _R()
            if norm.startswith("INSERT INTO outbox_event"):
                # args: tenant, eid, agg_type, agg_id, ev_type, schema_ver, caus, corr, rev, payload_json, occurred, ...
                self.outbox.append((
                    args[0], args[1], args[2], args[3], 1, args[4], args[5], args[6], args[7], args[8],
                    json.loads(args[9]),
                ))
                return _R((1,))
            if norm.startswith("UPDATE inbox_event SET processing_status = 'PROCESSED'"):
                processed_at, tenant, eid = args
                for k, row in self.inbox.items():
                    if k[0] == tenant and row[1] == eid:
                        self.inbox[k] = (*row[:9], "PROCESSED", processed_at)
                        break
                return _R()
            if "reply_lease" in norm or norm.startswith("UPDATE work") or norm.startswith("UPDATE case_record"):
                self.touched_lease_or_work = True
            raise AssertionError(f"unexpected SQL: {norm}")

    close_conn = _CloseConn()
    d_closed = persist_external_conversation_close(
        close_conn, adapter=adapter, envelope=close_env, thread_id=THREAD_ID,
        session_id=binding.session_id, inbox_event_id=uid(851), outbox_event_id=uid(852),
        correlation_id=CORRELATION_ID, processed_at=LATER,
    )
    assert d_closed.outcome == "CLOSED"
    assert d_closed.close is not None and d_closed.close.open_work_ids == (uid(9001),)
    assert d_closed.close.works_closed == () and d_closed.close.case_closed is False
    assert close_conn.touched_lease_or_work is False

    reloaded = load_text_thread_state(close_conn, thread_id=THREAD_ID)
    assert {s["session"]["id"]: s["status"] for s in reloaded["sessions"]} == {
        binding.session_id: "CLOSED",
        line_binding.session_id: "ACTIVE",
    }

    # 重播相同外部關單 -> DUPLICATE，不重複寫 outbox
    d_dup = persist_external_conversation_close(
        close_conn, adapter=adapter, envelope=close_env, thread_id=THREAD_ID,
        session_id=binding.session_id, inbox_event_id=uid(853), outbox_event_id=uid(854),
        correlation_id=CORRELATION_ID, processed_at=LATER,
    )
    assert d_dup.outcome == "DUPLICATE"
    assert len(close_conn.outbox) == 1

    # 同來源鍵異內容 -> CONFLICT 隔離
    tampered_close_env = VerifiedExternalConversationCloseEnvelope(
        tenant_id=TENANT, account_id=adapter.account_id, environment="MOCK",
        channel_type="WEB", producer=adapter.producer, source_event_id="desk-close-1",
        external_conversation_ref="desk-conv-77", provider_session_ref="desk-sess-77",
        external_status="CLOSED", occurred_at=LATER, received_at=LATER,
        raw_source={"status": "CLOSED"}, signature_verified=True, signature_ref="sig-x",
        external_inbox_ref="inbox-desk-1",
    )
    d_conflict = persist_external_conversation_close(
        close_conn, adapter=adapter, envelope=tampered_close_env, thread_id=THREAD_ID,
        session_id=binding.session_id, inbox_event_id=uid(855), outbox_event_id=uid(856),
        correlation_id=CORRELATION_ID, processed_at=LATER,
    )
    assert d_conflict.outcome == "CONFLICT"
    assert len(close_conn.conflicts) == 1
    assert len(close_conn.outbox) == 1

    # 錯 external_conversation_ref / 未驗簽封套一律拒絕
    with pytest.raises(ScopeMismatchError):
        apply_external_conversation_close(
            adapter=adapter,
            thread=inbound.thread,
            envelope=VerifiedExternalConversationCloseEnvelope(
                tenant_id=TENANT,
                account_id=adapter.account_id,
                environment="MOCK",
                channel_type="WEB",
                producer=adapter.producer,
                source_event_id="desk-close-bad",
                external_conversation_ref="wrong-conv",
                provider_session_ref="desk-sess-77",
                external_status="CLOSED",
                occurred_at=LATER,
                received_at=LATER,
                raw_source={"status": "CLOSED"},
                signature_verified=True,
                signature_ref="sig-1",
                external_inbox_ref="inbox-desk-1",
            ),
            session_id=binding.session_id,
        )
    with pytest.raises(EnvelopeValidationError):
        VerifiedExternalConversationCloseEnvelope(
            tenant_id=TENANT,
            account_id=adapter.account_id,
            environment="MOCK",
            channel_type="WEB",
            producer=adapter.producer,
            source_event_id="desk-close-unverified",
            external_conversation_ref="desk-conv-77",
            provider_session_ref="desk-sess-77",
            external_status="CLOSED",
            occurred_at=LATER,
            received_at=LATER,
            raw_source={"status": "CLOSED"},
            signature_verified=False,
            signature_ref="sig-1",
        )


def test_draft_internal_note_sent_message_separation_and_retry_never_fabricates_read() -> None:
    adapter = _adapter("LINE", 201)
    binding = _binding(conversation_num=101, session_num=301)
    subject = Subject(TENANT, adapter.channel_scope_id, "user-1")
    link = VerifiedLink(subject, "traveler-1", "proof-1")
    view = CaseView(TENANT, CASE_ID, "traveler-1", ("order-1",), ("work-1",))
    resolver = IdentityResolver(
        lambda value: link if value == subject else None,
        lambda *scope: view if scope == (TENANT, CASE_ID, "traveler-1") else None,
    )

    recipients = TextSessionRecipientDirectory()
    inbound = ingest_text_inbound(
        adapter=adapter,
        envelope=_envelope(adapter),
        binding=binding,
        event_id=uid(701),
        resolver=resolver,
        recipient_directory=recipients,
    )
    # 1. 未送草稿：不進 thread events、不可見旅客、不授權投遞或交易
    draft = create_text_reply_draft(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        draft_id=uid(799),
        author_kind="AI_AGENT",
        author_id=ACTOR_AI,
        text="尚未審核的回覆草稿",
        created_at=LATER,
        base_owner_epoch=1,
        base_owner_revision=0,
        case_id=CASE_ID,
    )
    assert draft.artifact_kind == "DRAFT"
    assert draft.visibility == "internal"
    assert draft.is_sent is False
    assert draft.authorizes_delivery is False
    assert draft.authorizes_execution is False
    assert len(inbound.thread["events"]) == 1

    # 不允許把草稿標成已送或旅客可見
    with pytest.raises(EnvelopeValidationError):
        TextReplyDraft(
            draft_id=uid(798),
            tenant_id=TENANT,
            thread_id=THREAD_ID,
            case_id=CASE_ID,
            session_id=binding.session_id,
            author_kind="AI_AGENT",
            author_id=ACTOR_AI,
            text="非法草稿",
            created_at=LATER,
            base_thread_revision=1,
            base_owner_epoch=1,
            base_owner_revision=0,
            is_sent=True,  # type: ignore[arg-type]
        )

    # 2. 內部備註
    note = record_text_human_reply_event(
        adapter=adapter,
        thread=inbound.thread,
        session_id=binding.session_id,
        event_id=uid(702),
        causation_id=inbound.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_lease=_lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN),
        owner_revision=1,
        text="內部備註：已聯繫飯店確認晚到入住",
        occurred_at=LATER,
        received_at=LATER,
        visibility="internal",
        case_id=CASE_ID,
        content_ref_id=uid(703),
        now=LATER,
    )
    # 內部備註不可掛載 DELIVERY 回執
    with pytest.raises(EnvelopeValidationError):
        apply_text_delivery_receipt(
            adapter=adapter,
            thread=note.thread,
            envelope=_receipt(
                adapter,
                source_event_id="note-deliv",
                response_event_id=note.event["event_id"],
                receipt_kind="DELIVERED",
                external_ref="ext-bad",
            ),
            session_id=binding.session_id,
            event_id=uid(704),
            correlation_id=CORRELATION_ID,
            actor_id=uid(45),
        )

    # 3. 正式對客已送訊息
    sent = record_text_human_reply_event(
        adapter=adapter,
        thread=note.thread,
        session_id=binding.session_id,
        event_id=uid(705),
        causation_id=inbound.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_lease=_lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN),
        owner_revision=1,
        text="您好，飯店已確認可為您保留至 22:00。",
        occurred_at=LATER,
        received_at=LATER,
        visibility="traveler_visible",
        case_id=CASE_ID,
        content_ref_id=uid(706),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(adapter, external_actor_ref="user-1", purpose="CUSTOMER_REPLY"),
        now=LATER,
    )
    # 尚未投遞前標為 NOT_DISPATCHED -> 僅列 pending_messages，不得列入 sent_messages
    before_delivery = separate_text_thread_artifacts(
        adapter=adapter, thread=sent.thread, drafts=(draft,)
    )
    assert [e["event_id"] for e in before_delivery.traveler_messages] == [inbound.event["event_id"]]
    assert [e["event_id"] for e in before_delivery.internal_notes] == [note.event["event_id"]]
    assert [d.draft_id for d in before_delivery.drafts] == [draft.draft_id]
    assert [e["event_id"] for e in before_delivery.pending_messages] == [sent.event["event_id"]]
    assert before_delivery.unknown_delivery_messages == ()
    assert before_delivery.failed_messages == ()
    assert before_delivery.sent_messages == ()
    assert before_delivery.delivery_status_by_event_id[sent.event["event_id"]] == "NOT_DISPATCHED"

    # ACCEPTED 仍屬待投遞／受理中，不得列入實際已送 sent_messages
    accepted = apply_text_delivery_receipt(
        adapter=adapter,
        thread=sent.thread,
        envelope=_receipt(
            adapter,
            source_event_id="deliv-acc",
            response_event_id=sent.event["event_id"],
            receipt_kind="ACCEPTED",
            attempt=1,
            external_ref="line-msg-acc-1",
        ),
        session_id=binding.session_id,
        event_id=uid(715),
        correlation_id=CORRELATION_ID,
        actor_id=uid(45),
    )
    after_accepted = separate_text_thread_artifacts(
        adapter=adapter, thread=accepted.thread, drafts=(draft,)
    )
    assert [e["event_id"] for e in after_accepted.pending_messages] == [sent.event["event_id"]]
    assert after_accepted.sent_messages == ()
    assert after_accepted.unknown_delivery_messages == ()
    assert after_accepted.failed_messages == ()
    assert after_accepted.delivery_status_by_event_id[sent.event["event_id"]] == "ACCEPTED"

    # 第一次投遞 UNKNOWN -> 僅列 unknown_delivery_messages，不得列 sent_messages
    unk = apply_text_delivery_receipt(
        adapter=adapter,
        thread=accepted.thread,
        envelope=_receipt(
            adapter,
            source_event_id="deliv-unk",
            response_event_id=sent.event["event_id"],
            receipt_kind="UNKNOWN",
            attempt=1,
            external_ref="line-msg-acc-1",
        ),
        session_id=binding.session_id,
        event_id=uid(707),
        correlation_id=CORRELATION_ID,
        actor_id=uid(45),
    )
    assert unk.reconciliation_required is True
    assert unk.can_auto_resend is False
    assert unk.read_evidence.status == "UNAVAILABLE"
    after_unknown = separate_text_thread_artifacts(
        adapter=adapter, thread=unk.thread, drafts=(draft,)
    )
    assert [e["event_id"] for e in after_unknown.unknown_delivery_messages] == [sent.event["event_id"]]
    assert after_unknown.pending_messages == ()
    assert after_unknown.failed_messages == ()
    assert after_unknown.sent_messages == ()
    assert after_unknown.delivery_status_by_event_id[sent.event["event_id"]] == "UNKNOWN"

    # 第二次重試補投遞（attempt=2）DELIVERED 才轉入 sent_messages；不造已讀、不新增交易操作
    delivered = apply_text_delivery_receipt(
        adapter=adapter,
        thread=unk.thread,
        envelope=_receipt(
            adapter,
            source_event_id="deliv-retry-ok",
            response_event_id=sent.event["event_id"],
            receipt_kind="DELIVERED",
            attempt=2,
            external_ref="line-msg-2",
        ),
        session_id=binding.session_id,
        event_id=uid(708),
        correlation_id=CORRELATION_ID,
        actor_id=uid(45),
    )
    assert delivered.delivery_confirmed is True
    assert delivered.read_evidence.status == "UNAVAILABLE"
    assert delivered.work_notification_verified is False

    separated = separate_text_thread_artifacts(
        adapter=adapter, thread=delivered.thread, drafts=(draft,)
    )
    assert [e["event_id"] for e in separated.sent_messages] == [sent.event["event_id"]]
    assert separated.pending_messages == ()
    assert separated.unknown_delivery_messages == ()
    assert separated.failed_messages == ()
    assert separated.delivery_status_by_event_id[sent.event["event_id"]] == "DELIVERED"

    # FAILED 回歸：另建第二則對客回覆，失敗歸 failed_messages，重試 DELIVERED 才進 sent_messages
    second_sent = record_text_human_reply_event(
        adapter=adapter,
        thread=delivered.thread,
        session_id=binding.session_id,
        event_id=uid(716),
        causation_id=inbound.event["event_id"],
        correlation_id=CORRELATION_ID,
        actor_id=ACTOR_HUMAN,
        owner_epoch=2,
        owner_lease=_lease("HUMAN_ACTIVE", epoch=2, owner_id=ACTOR_HUMAN),
        owner_revision=1,
        text="補充說明：停車場位於地下二樓。",
        occurred_at=LATER,
        received_at=LATER,
        visibility="traveler_visible",
        case_id=CASE_ID,
        content_ref_id=uid(717),
        recipient_resolver=recipients,
        channel_opt_in=_granted_opt_in(adapter, external_actor_ref="user-1", purpose="CUSTOMER_REPLY"),
        now=LATER,
    )
    failed = apply_text_delivery_receipt(
        adapter=adapter,
        thread=second_sent.thread,
        envelope=_receipt(
            adapter,
            source_event_id="deliv-fail-1",
            response_event_id=second_sent.event["event_id"],
            receipt_kind="FAILED",
            attempt=1,
        ),
        session_id=binding.session_id,
        event_id=uid(718),
        correlation_id=CORRELATION_ID,
        actor_id=uid(45),
    )
    after_failed = separate_text_thread_artifacts(
        adapter=adapter, thread=failed.thread, drafts=(draft,)
    )
    assert [e["event_id"] for e in after_failed.sent_messages] == [sent.event["event_id"]]
    assert [e["event_id"] for e in after_failed.failed_messages] == [second_sent.event["event_id"]]
    assert after_failed.pending_messages == ()
    assert after_failed.unknown_delivery_messages == ()
    assert after_failed.delivery_status_by_event_id[second_sent.event["event_id"]] == "FAILED"

    second_delivered = apply_text_delivery_receipt(
        adapter=adapter,
        thread=failed.thread,
        envelope=_receipt(
            adapter,
            source_event_id="deliv-fail-retry-ok",
            response_event_id=second_sent.event["event_id"],
            receipt_kind="DELIVERED",
            attempt=2,
            external_ref="line-msg-3",
        ),
        session_id=binding.session_id,
        event_id=uid(719),
        correlation_id=CORRELATION_ID,
        actor_id=uid(45),
    )
    final_sep = separate_text_thread_artifacts(
        adapter=adapter, thread=second_delivered.thread, drafts=(draft,)
    )
    assert [e["event_id"] for e in final_sep.sent_messages] == [
        sent.event["event_id"],
        second_sent.event["event_id"],
    ]
    assert final_sep.failed_messages == ()
    assert final_sep.pending_messages == ()
    assert final_sep.unknown_delivery_messages == ()
    projection = validate(second_delivered.thread, tenant_id=TENANT, environment="MOCK")
    assert projection is not None and projection["operations"] == []

    # 跨租戶草稿遭拒絕
    wrong_draft = TextReplyDraft(
        draft_id=uid(797),
        tenant_id=OTHER_TENANT,
        thread_id=THREAD_ID,
        case_id=CASE_ID,
        session_id=binding.session_id,
        author_kind="AI_AGENT",
        author_id=ACTOR_AI,
        text="跨租戶草稿",
        created_at=LATER,
        base_thread_revision=1,
        base_owner_epoch=1,
        base_owner_revision=0,
    )
    with pytest.raises(ScopeMismatchError):
        separate_text_thread_artifacts(
            adapter=adapter, thread=delivered.thread, drafts=(wrong_draft,)
        )
