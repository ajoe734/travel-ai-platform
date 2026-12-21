"""正式 PG／app_role 與入列交易，僅合成接通證據及外部來源。"""
import logging
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from db.repository import db, full_v1
from services.conversations.durable import IdentityIds, PersistentIdentityResolver, queue_customer_reply
from services.conversations.handoff import AiOutput
from services.conversations.identity_resolution import Subject
from services.conversations.ownership import apply_thread_event, commit_ai_reply
from services.execution import engine
from tests.db.full_v1_authorization.test_identity_link_reader import _binding, _grant
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import ref, stores, uid


def test_takeover_rollback_resume_and_queue(conn, stores, app_database_url, caplog):
    logger = "services.ops.reply_fence_metrics"
    caplog.set_level(logging.INFO, logger=logger)
    actor, x, _ = stores
    tenant, case = x["store"], x["case"]
    scope = dict(tenant_id=tenant, actor_id=actor)
    now = datetime.now(timezone.utc).isoformat()
    draft = AiOutput(tenant, case, "REPLY", uid(), 0)

    def intents():
        return conn.execute(
            """SELECT id::text, payload->>'owner_epoch' FROM outbox_event
               WHERE tenant_id=%s AND aggregate_id=%s
               AND event_type='Conversation.CustomerReplyRequested'""", (tenant, case)).fetchall()

    with full_v1.store_transaction(conn, **scope):
        lease, request = start(conn, x)
        thread = request.thread["id"]
        session, conversation = conn.execute(
            "SELECT id::text, conversation_id::text FROM channel_session WHERE tenant_id=%s AND thread_id=%s",
            (tenant, thread)).fetchone()
        link = _grant(conn, x, session=session, conversation=conversation)
        binding = _binding(link, session=session, thread=thread)
        binding.update(owner=lease["owner"], owner_epoch=1)
        identity = link["identity"]
        ids = IdentityIds(identity["link"]["id"], conversation, identity["channel_identity"]["id"],
                          identity["subject"]["id"], uid(), identity["proof"]["id"])
        subject = Subject(tenant, "trusted-web", ids.subject_id)
        resolver = PersistentIdentityResolver(conn, lambda value: ids if value == subject else None)
        apply_thread_event(conn, request)
        claim = replace(request, kind="CLAIM", expected_epoch=2, actor=ref(x, actor), event_id=uid(),
                        source="INBOX", accepted_evidence=ref(x, uid()), connected_evidence=ref(x, uid()))
        proof = dict(thread=request.thread, attempt=request.attempt, actor=claim.actor, expected_epoch=2,
                     accepted=claim.accepted_evidence, connected=claim.connected_evidence, outcome="CLAIMED")
        apply_thread_event(conn, claim, read_evidence=lambda *_: proof)
        assert intents() == []

    def queue(output, epoch, event_id):
        return queue_customer_reply(
            conn, subject=subject, output=output, resolver=resolver, event_id=event_id, occurred_at=now,
            reply_kwargs=dict(locale="zh-TW", purpose="COMPLAINT", scale_for=lambda *_: 0),
            reply_binding=dict(binding, owner_epoch=epoch))

    # Thread 已認領，Case 還可回覆。讓例外離開交易，確認回滾後日誌仍可見。
    with pytest.raises(ValueError, match="stale thread or epoch"), full_v1.store_transaction(conn, **scope):
        queue(draft, 1, uid())
    assert [r.msg["outcome"] for r in caplog.records if r.name == logger] == ["STALE_OWNER_EPOCH"]

    with full_v1.store_transaction(conn, **scope):
        assert intents() == []
        engine.take_over_work(conn, tenant_id=tenant, case_id=case, work_id=x["work"],
                              new_owner=dict(actor_kind="EMPLOYEE", actor_id=actor),
                              reason="inbox", now=now, at_takeover_snapshot={"price": 100})
        # 已擬稿後才接管，直接進入鎖內重判。若錯誤放行立即失敗。
        with pytest.raises(PermissionError, match="case reply"):
            commit_ai_reply(conn, output=draft, thread=request.thread, owner=lease["owner"],
                            expected_epoch=1, enqueue=lambda *_: pytest.fail("unexpected enqueue"))
        assert intents() == []
        apply_thread_event(conn, replace(request, kind="RETURN", actor=claim.actor, expected_epoch=3,
                                         event_id=uid()))

    result = engine.return_work_to_ai(
        lambda: db.connect(app_database_url), **scope, case_id=case, work_id=x["work"],
        ai_owner=dict(actor_kind="AI_AGENT", actor_id=lease["owner"]["id"]),
        source_reader=lambda: {"price": 120}, ai_proposal={"price": 110}, now=now)
    assert result["owner_epoch"] == 5 and result["owner_revision"] == 2
    fresh = replace(draft, state_version=2, turn_id=uid())
    event_id = uid()
    with full_v1.store_transaction(conn, **scope):
        with pytest.raises(ValueError, match="stale thread or epoch"):
            queue(fresh, 1, uid())
        assert intents() == []
        assert queue(fresh, 5, event_id)
    with full_v1.store_transaction(conn, **scope):
        assert intents() == [(event_id, "5")]
    assert [r.msg for r in caplog.records if r.name == logger] == [
        dict(event="ai_reply_fence", tenant_id=tenant, outcome=reason)
        for reason in ("STALE_OWNER_EPOCH", "HUMAN_HANDLING", "STALE_OWNER_EPOCH")]
