"""FV1-ACCEPT-CROSS：UCV-AT-005 文字接手攔下晚到語音 AI、UCV-AT-006 語音已受理後斷線改文字查原收據，
以及 UCV-11 情境 6 的多渠道並發修改。

正式 PG16、Thread 租約與工具提交入口。收據內容沿用 test_agent_context 的合成操作，不代表供應商
真實受理。退款與改期的斷線續查另由 test_thread_tools_pg、test_thread_http 執行實際派送。
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from threading import Barrier

import pytest

from db.repository import case_repository, db, execution_repository, full_v1
from db.repository import outbox_inbox_repository, voice_repository
from db.repository.errors import IdempotencyConflict
from services.conversations.agent import View, run_turn
from services.conversations.context import read_booking_receipts
from services.conversations.handoff import AiOutput
from services.conversations.ownership import commit_ai_reply, commit_ai_tool, locked_lease
from tests.db.full_v1_acceptance.cross_channel import (
    ai_reply, append, claim_from_inbox, human_reply, message, open_channel, proposal_for, tool_authority,
)
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import ref, stores, uid  # noqa: F401
from tests.full_v1.booking.test_agent_context import TENANT, receipt_event, receipt_for


def test_voice_ai_reply_and_mutation_fenced_after_text_human_claim(conn, stores):
    """UCV-AT-005：同一組語音回覆與工具提交在接手前可行，接手後全部拒絕且沒有副作用。"""
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        lease, _ = start(conn, x)
        subject = uid()
        voice, voice_account, link = open_channel(conn, x, lease, "VOICE", subject)
        line, line_account, _ = open_channel(conn, x, lease, "LINE", subject)
        question = message(x, line, 1)
        assert append(conn, line, line_account, question) == "CREATED"
        proposal = proposal_for(voice, proposal=ref(x, uid()))
        submitted, queued = [], []
        tool = dict(proposal=proposal, reload_authority=tool_authority(voice, lease, link, proposal),
                    submit=lambda c, p: submitted.append(p["proposal"]["id"]))
        reply = dict(output=AiOutput(tenant, x["case"], "REPLY", uid(), 0), thread=lease["thread"],
                     owner=lease["owner"], expected_epoch=1, enqueue=lambda c, output: queued.append(output.turn_id))
        commit_ai_tool(conn, **tool)
        commit_ai_reply(conn, **reply)
        assert (len(submitted), len(queued)) == (1, 1)

        human, _ = claim_from_inbox(conn, x, lease, actor)
        assert (human["state"], human["owner_epoch"], human["owner"]) == ("HUMAN_ACTIVE", 3, ref(x, actor))
        with pytest.raises(ValueError, match="epoch"):
            commit_ai_tool(conn, **tool)
        with pytest.raises(ValueError, match="epoch"):
            commit_ai_reply(conn, **reply)
        # 舊 epoch，以及冒用真人現行 epoch 的 AI 回覆，都不能寫入主線。
        for epoch in (1, human["owner_epoch"]):
            with pytest.raises(PermissionError, match="reply lease"):
                append(conn, voice, voice_account, dict(ai_reply(x, voice, 2), owner_epoch=epoch))
        assert (len(submitted), len(queued)) == (1, 1)
        answer = human_reply(x, line, 2, actor=actor, epoch=3, owner_revision=0, cause=question["event_id"])
        assert append(conn, line, line_account, answer) == "CREATED"
        assert conn.execute(
            "SELECT envelope->>'event_type',envelope->'actor'->>'actor_id' FROM conversation_event "
            "WHERE tenant_id=%s AND thread_id=%s ORDER BY sequence", (tenant, lease["thread"]["id"])).fetchall() == [
                ("INBOUND_MESSAGE", question["actor"]["actor_id"]), ("HUMAN_RESPONSE", actor)]
        assert locked_lease(conn, lease["thread"]["id"])["owner_epoch"] == 3


def test_voice_accepted_booking_rereads_via_text_without_duplicate_booking(conn, stores, app_database_url):
    """UCV-AT-006：訂位已受理但沒有終態時通話中斷，文字端查到原收據，再要求訂位也不建立第二筆。"""
    actor, x, _ = stores
    tenant, subject, task = x["store"], uid(), uid()
    store = dict(tenant_id=tenant, actor_id=actor)
    booking = dict(tenant_id=tenant, work_id=x["work"], kind="ACTION", operation="booking.create",
                   business_key="booking:voice-call-1", request_hash="a" * 64,
                   request_snapshot={"channel": "VOICE"}, postcondition_version="1", postcondition={})
    with full_v1.store_transaction(conn, **store):
        lease, _ = start(conn, x)
        thread = lease["thread"]["id"]
        voice, account, _ = open_channel(conn, x, lease, "VOICE", subject)
        asked = message(x, voice, 1)
        assert append(conn, voice, account, asked) == "CREATED"
        execution_repository.create_execution_task(conn, task_id=task, **booking)

        row = receipt_for(voice, "ACCEPTED")
        keys = dict(task=ref(x, task), business_key=booking["business_key"])
        row.result.update(binding=voice, receipt=ref(x, uid()), **keys)
        row.accepted.update(binding=voice)
        row.operation.update(resource=voice["resource"], **keys)
        row.operation["ownership"].update(case=voice["case"], work=voice["work"], owner_revision=0)
        for item in (row.result, row.accepted, row.operation):
            item.update(json.loads(json.dumps(item).replace(TENANT, tenant)))
        event, payload = receipt_event(row, 2)
        event.update(schema_version="1.1", event_type="TOOL_RECEIPT", visibility="internal",
                     channel_sequence=2, aggregate_version=2, causation_id=None,
                     actor=dict(actor_kind="AI_AGENT", actor_id=voice["owner"]["id"]),
                     occurred_at=asked["received_at"], received_at=asked["received_at"])
        assert append(conn, voice, account, event) == "CREATED"
        outbox_inbox_repository.append_next_outbox_event(
            conn, tenant_id=tenant, event_id=uid(), aggregate_type="Thread", aggregate_id=thread,
            event_type="Thread.ToolResult", schema_version="1.1", occurred_at=event["occurred_at"],
            causation_id=event["event_id"], correlation_id=task, payload=payload)
        voice_repository.apply_session_command(
            conn, tenant_id=tenant, session_id=voice["session"]["id"], command="disconnect")

    with db.connect(app_database_url) as fresh:
        with full_v1.store_transaction(fresh, **store):
            # 電話已中斷，原語音授權不能再讀，文字端則以自己的 grant 讀到同一收據。
            with pytest.raises(PermissionError):
                read_booking_receipts(fresh, dict(voice, thread_revision=2))
            text, _, _ = open_channel(fresh, x, lease, "WEB", subject)
            text["thread_revision"] = 2
            assert read_booking_receipts(fresh, text) == [replace(row, read_binding=text)]

        # 模型再次要求訂位時回傳原收據。這條路徑沒有派送設定，若嘗試重送會直接失敗。
        result = run_turn(transaction=lambda: full_v1.store_transaction(fresh, **store), holder="text",
                          read=lambda c: View(text, [], [], read_booking_receipts(c, text)),
                          model=lambda _: dict(tool="booking.propose"))
        assert result == row.result and result["status"] == "ACCEPTED"
        assert result["binding"]["session"] == voice["session"]
        with full_v1.store_transaction(fresh, **store):
            repeat = dict(booking, request_snapshot={"channel": "WEB"})
            assert execution_repository.create_execution_task(fresh, task_id=uid(), **repeat)["id"] == task
            with pytest.raises(IdempotencyConflict):
                execution_repository.create_execution_task(fresh, task_id=uid(), **dict(repeat, request_hash="b" * 64))
            assert fresh.execute("SELECT id::text FROM execution_task WHERE tenant_id=%s AND operation=%s",
                                 (tenant, "booking.create")).fetchall() == [(task,)]
            assert fresh.execute("SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s "
                                 "AND event_type='TOOL_RECEIPT'", (tenant, thread)).fetchone() == (1,)


def test_concurrent_line_and_voice_changes_commit_once_and_reject_old_revision(conn, stores, app_database_url):
    """UCV-11 情境 6：兩渠道以同一需求版本同時提交，只成功一筆，落後者重讀新版後才能提交。"""
    actor, x, _ = stores
    tenant = x["store"]
    store = dict(tenant_id=tenant, actor_id=actor)
    with full_v1.store_transaction(conn, **store):
        lease, _ = start(conn, x)
        subject = uid()
        channels = {name: open_channel(conn, x, lease, name, subject) for name in ("LINE", "VOICE")}
        line, account, _ = channels["LINE"]
        assert append(conn, line, account, message(x, line, 1)) == "CREATED"
    barrier = Barrier(2)

    def change(name, revision, wait=True):
        binding, _, link = channels[name]
        binding = dict(binding, demand_revision=revision)
        proposal = proposal_for(binding, proposal=ref(x, uid()))
        with db.connect(app_database_url) as other, full_v1.store_transaction(other, **store):
            if wait:
                barrier.wait(timeout=10)
            try:
                return commit_ai_tool(
                    other, proposal=proposal, reload_authority=tool_authority(binding, lease, link, proposal),
                    submit=lambda c, _: case_repository.revise_demand(c, tenant_id=tenant, case_id=x["case"]))
            except ValueError as exc:
                return str(exc)

    with ThreadPoolExecutor(2) as pool:
        outcomes = dict(zip(channels, pool.map(lambda name: change(name, 1), channels)))
    winner, = [name for name, value in outcomes.items() if value == 2]
    loser, = set(channels) - {winner}
    assert outcomes[loser] == "stale case or work"
    with full_v1.store_transaction(conn, **store):
        assert case_repository.get_case(conn, tenant_id=tenant, case_id=x["case"])["demand_revision"] == 2
    assert change(loser, 2, wait=False) == 3
