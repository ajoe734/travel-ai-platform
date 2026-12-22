"""FV1-ACCEPT-CROSS：UCV-AT-007 真人接通電話後在同一 Thread 回覆、UCV-AT-008 交還先重讀再取得新 epoch。

007 走正式 Gateway 轉接、PBX 認領與 PG，008 走正式接手與交還服務。橋接識別、來源讀值與登入
為合成資料，不代表真實電話接通。逐組讀取失敗的回滾另由 test_gateway_handback_atomicity 核對。
"""
from datetime import datetime, timezone

import pytest

from db.repository import db, execution_repository, full_v1
from services.conversations.handoff import AiOutput
from services.conversations.ownership import LeaseEvent, apply_thread_event, commit_ai_reply, locked_lease
from services.conversations.transfer_evidence import read_transfer_connection_evidence
from services.execution import engine
from tests.db.full_v1_acceptance.cross_channel import (
    ai_reply, append, claim_from_inbox, human_reply, message, open_channel,
)
from tests.db.full_v1_acceptance.test_gateway_handback_atomicity import _bridge_to_human_active
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import END, ref, room, stores, uid  # noqa: F401
from tests.db.full_v1_voice.test_travel_gateway_pg import call  # noqa: F401


def test_connected_human_replies_on_same_thread_while_ai_stays_silent(call):
    """UCV-AT-007：接通後同一 Thread 只有真人能回覆，真人身分與接通證據可逐筆追溯。"""
    ctx = _bridge_to_human_active(call)
    b, thread = ctx["b"], ctx["thread"]
    tenant, x = b.tenant_id, dict(ctx["x"], case=b.case_id)
    ai = ref(x, ctx["ai_owner"]["actor_id"])
    with ctx["gateway"].store.control(ctx["route"]) as (conn, _):
        actor = conn.execute("SELECT current_setting('app.actor_id')").fetchone()[0]
        lease = locked_lease(conn, b.thread_id)
        assert (lease["state"], lease["owner"], lease["owner_epoch"]) == ("HUMAN_ACTIVE", ref(x, actor), 3)
        sid, account, _ = room(conn, x, "LINE", b.thread_id, [b.case_id])
        line = dict(tenant_id=tenant, thread=thread, session=ref(x, sid), owner=ai, owner_epoch=1)
        question = message(x, line, 1)
        assert append(conn, line, account, question) == "CREATED"
        for epoch in (1, 3):
            with pytest.raises(PermissionError, match="reply lease"):
                append(conn, line, account, ai_reply(x, dict(line, owner_epoch=epoch), 2))
        queued = []
        with pytest.raises(PermissionError, match="case reply"):
            commit_ai_reply(conn, output=AiOutput(tenant, b.case_id, "REPLY", uid(), 0), thread=thread, owner=ai,
                            expected_epoch=1, enqueue=lambda c, output: queued.append(output))
        answer = human_reply(x, line, 2, actor=actor, epoch=3, owner_revision=1, cause=question["event_id"])
        assert append(conn, line, account, answer) == "CREATED"
        assert queued == []

        # 主線保存真人 actor，沒有任何 AI 回覆，語音與文字屬於同一 Thread／Case。
        assert conn.execute(
            """SELECT envelope->>'event_type',envelope->'actor'->>'actor_kind',envelope->'actor'->>'actor_id'
               FROM conversation_event WHERE tenant_id=%s AND thread_id=%s ORDER BY sequence""",
            (tenant, b.thread_id)).fetchall() == [
                ("INBOUND_MESSAGE", "CUSTOMER", question["actor"]["actor_id"]), ("HUMAN_RESPONSE", "EMPLOYEE", actor)]
        assert {row[0] for row in conn.execute(
            "SELECT channel FROM channel_session WHERE tenant_id=%s AND thread_id=%s",
            (tenant, b.thread_id))} == {"LINE", "VOICE"}
        # 接通證據、PBX 認領紀錄與目前租約指向同一次轉接和同一真人。
        evidence = read_transfer_connection_evidence(conn, tenant_id=tenant, transfer_id=ctx["local"])
        assert evidence.verified and evidence.evidence_ref == ref(x, ctx["local"]) == lease["handoff_attempt"]
        assert evidence.provider_result_ref == lease["connected_evidence"]["id"]
        assert conn.execute(
            """SELECT payload->>'source',payload->'actor'->>'id',payload->'attempt'->>'id',payload->'connected'->>'id'
               FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s AND event_type='Thread.LeaseEvent'
                 AND payload->>'kind'='CLAIM'""", (tenant, b.thread_id)).fetchall() == [
                     ("PBX", actor, ctx["local"], evidence.provider_result_ref)]


def test_ai_resumes_only_after_rereading_human_messages_sources_and_open_work(conn, stores, app_database_url):
    """UCV-AT-008：來源讀取失敗時 AI 仍不能回覆，重讀齊備後才取得新 epoch，未決操作沿用原鍵。"""
    actor, x, _ = stores
    tenant, case, work = x["store"], x["case"], x["work"]
    store = dict(tenant_id=tenant, actor_id=actor)
    task, attempt = uid(), uid()
    now = datetime.now(timezone.utc).isoformat()
    with full_v1.store_transaction(conn, **store):
        lease, _ = start(conn, x)
        thread = lease["thread"]
        line, account, _ = open_channel(conn, x, lease, "LINE", uid())
        question = message(x, line, 1)
        assert append(conn, line, account, question) == "CREATED"
        execution_repository.create_execution_task(
            conn, tenant_id=tenant, task_id=task, work_id=work, kind="ACTION", operation="booking.create",
            business_key="booking:before-claim", request_hash="a" * 64, request_snapshot={"channel": "LINE"},
            postcondition_version="v1", postcondition={}, owner_revision=0)
        claimed = execution_repository.claim_unsent_task_for_dispatch(
            conn, tenant_id=tenant, task_id=task, holder="first", now=now, lease_until=END)
        execution_repository.record_attempt(
            conn, tenant_id=tenant, attempt_id=attempt, task_id=task, attempt_no=1, attempt_kind="DISPATCH",
            fence_token=claimed["lease_fence_token"], request_hash="a" * 64, started_at=now)
        _, claim = claim_from_inbox(conn, x, lease, actor)
        taken = engine.take_over_work(
            conn, tenant_id=tenant, case_id=case, work_id=work, reason="inbox", now=now,
            new_owner=dict(actor_kind="EMPLOYEE", actor_id=actor), at_takeover_snapshot={"price": 100})
        assert taken["owner_revision"] == 1 and taken["reconcile"] == [task]
        execution_repository.append_observation(
            conn, tenant_id=tenant, attempt_id=attempt, sequence=1, observed_at=now,
            transport_result="TIMEOUT", outcome="UNKNOWN")
        # 真人服務期間主線新增真人回覆與旅客追問。
        answer = human_reply(x, line, 2, actor=actor, epoch=3, owner_revision=1, cause=question["event_id"])
        followup = message(x, line, 3)
        assert [append(conn, line, account, event) for event in (answer, followup)] == ["CREATED"] * 2
        returned = apply_thread_event(conn, LeaseEvent(
            event_id=uid(), kind="RETURN", expected_epoch=3, thread=thread, attempt=claim.attempt, actor=claim.actor))
        assert (returned["state"], returned["owner_epoch"]) == ("AI_RESUME_PENDING", 4)

    sent = []

    def reply(epoch, version):
        with full_v1.store_transaction(conn, **store):
            return commit_ai_reply(conn, output=AiOutput(tenant, case, "REPLY", uid(), version), thread=thread,
                                   owner=lease["owner"], expected_epoch=epoch,
                                   enqueue=lambda c, output: sent.append(output.state_version))

    def resume(source_reader):
        return engine.return_work_to_ai(
            lambda: db.connect(app_database_url), **store, case_id=case, work_id=work,
            ai_owner=dict(actor_kind="AI_AGENT", actor_id=lease["owner"]["id"]),
            source_reader=source_reader, ai_proposal={"price": 110}, now=now)

    def outage():
        raise RuntimeError("synthetic source outage")

    with pytest.raises(RuntimeError, match="source outage"):
        resume(outage)
    with full_v1.store_transaction(conn, **store):
        assert locked_lease(conn, thread["id"]) == returned
    for epoch, version in ((1, 0), (4, 1)):
        with pytest.raises((PermissionError, ValueError)):
            reply(epoch, version)
    assert sent == []

    result = resume(lambda: {"price": 120})
    snapshot = result["snapshot"]
    assert [row[0] for row in snapshot["updates"]] == [event["event_id"] for event in (question, answer, followup)]
    assert [row[2] for row in snapshot["updates"]] == ["INBOUND_MESSAGE", "HUMAN_RESPONSE", "INBOUND_MESSAGE"]
    # 真人期間來源由 100 改為 120，AI 舊草稿 110 不得覆蓋。
    assert result["merged"] == {"price": 120} and list(result["conflicts"]) == ["price"]
    assert [row["id"] for row in snapshot["work"]] == [work]
    assert [(row["id"], row["business_key"]) for row in snapshot["tasks"]] == [(task, "booking:before-claim")]
    assert snapshot["receipts"] == [[task, attempt, 1, "UNKNOWN", None]]
    assert set(result["reads"]) == {"updates", "sources", "authorization", "work", "receipts"}
    assert (result["owner_epoch"], result["owner_revision"]) == (5, 2)
    with full_v1.store_transaction(conn, **store):
        current = locked_lease(conn, thread["id"])
        assert (current["state"], current["owner"], current["owner_epoch"]) == ("AI_ACTIVE", lease["owner"], 5)
        assert conn.execute("SELECT id::text FROM execution_task WHERE tenant_id=%s AND work_id=%s",
                            (tenant, work)).fetchall() == [(task,)]
    with pytest.raises((PermissionError, ValueError)):
        reply(1, 0)
    reply(5, 2)
    assert sent == [2]
