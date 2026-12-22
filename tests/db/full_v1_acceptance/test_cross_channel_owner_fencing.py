"""FV1-ACCEPT-CROSS：UCV-AT-005 真人文字接手後晚到的語音 AI 回覆遭 owner epoch 攔截、
UCV-AT-006 語音受理後斷線改文字查詢讀回原收據且不重複預訂。

owner_epoch fencing 與收據讀取在正式服務是渠道無關的（services/conversations/ownership.py、
services/conversations/context.py 只看 binding 裡的 session／owner_epoch，不看 channel 字
串本身），因此這兩個案例刻意把「AI 回覆」與「後續查詢」各自綁定到不同真實 channel_session，
以證明渠道替換後，既有的 Thread owner_epoch 與收據仍是同一套機制下的同一結果。
"""
from db.repository import conversation_repository as threads
from db.repository import execution_repository, full_v1, outbox_inbox_repository
from db.repository.errors import IdempotencyConflict
from db.repository.full_v1 import thread_scope
from services.conversations.context import read_booking_receipts
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import grant, inbound, ref, room, stores, uid  # noqa: F401
from tests.full_v1.booking.test_agent_context import TENANT, receipt_event, receipt_for


def test_voice_ai_response_fenced_after_text_human_claim(conn, stores):
    """UCV-AT-005：真人在文字（WEB）渠道接手後，一則晚到的舊語音 AI 回覆仍帶著舊
    owner_epoch，必須被 Thread 的 owner epoch fencing 擋下，不能送達旅客。"""
    actor, x, _ = stores
    store = dict(tenant_id=x["store"], actor_id=actor)
    with full_v1.store_transaction(conn, **store):
        lease, _ = start(conn, x)
        thread = lease["thread"]["id"]
        voice_sid, voice_account, _ = room(conn, x, "VOICE", thread, [x["case"]])

        stale_voice_reply = dict(
            inbound(x, voice_sid, 1), event_type="AI_RESPONSE", owner_epoch=1,
            actor=dict(actor_kind="AI_AGENT", actor_id=lease["owner"]["id"]),
            evidence_links=[])
        assert threads.append_event(conn, thread_id=thread, account_id=voice_account,
                                    expected_revision=0, event=stale_voice_reply) == "CREATED"

        # 真人在文字渠道接手：owner_epoch 推進、owner 換成真人。
        human_claim = dict(lease, owner_epoch=2, state="HUMAN_ACTIVE", handoff_attempt=ref(x, uid()),
                           accepted_evidence=ref(x, uid()), connected_evidence=ref(x, uid()))
        thread_scope.append_lease(conn, human_claim, expected_epoch=1)

        # 晚到的舊語音 AI 回覆（仍是 owner_epoch=1）嘗試再送一則，必須被擋下。
        late_voice_reply = dict(stale_voice_reply, event_id=uid(), source_event_id=uid(),
                                sequence=2, aggregate_version=2, channel_sequence=2)
        try:
            threads.append_event(conn, thread_id=thread, account_id=voice_account,
                                 expected_revision=1, event=late_voice_reply)
            blocked = False
        except PermissionError:
            blocked = True
        assert blocked, "舊 owner_epoch 的語音 AI 回覆須被 fencing 擋下"

        # 真人接手後的狀態未被晚到回覆影響：owner 仍是真人、epoch 仍是 2。
        current = conn.execute(
            "SELECT owner_epoch, owner_id::text, state FROM reply_lease WHERE tenant_id=%s AND thread_id=%s "
            "ORDER BY owner_epoch DESC LIMIT 1", (x["store"], thread)).fetchone()
        assert current == (2, human_claim["owner"]["id"], "HUMAN_ACTIVE")


def test_voice_accepted_booking_rereads_via_text_without_duplicate_booking(conn, stores):
    """UCV-AT-006：語音交易已 accepted 後斷線，旅客改用文字查詢，須查回原 operation
    receipt，不得重複預訂。"""
    actor, x, _ = stores
    tenant, subject, task = x["store"], uid(), uid()
    store = dict(tenant_id=tenant, actor_id=actor)
    with full_v1.store_transaction(conn, **store):
        lease, _ = start(conn, x)
        thread = lease["thread"]["id"]

        def session(channel):
            sid, account, room_id = room(conn, x, channel, thread, [x["case"]])
            link = grant(conn, x, sid, room_id, subject)
            binding = dict(schema_version="1.1", tenant_id=tenant, environment=threads.scope(conn)[1],
                           thread=lease["thread"], thread_revision=1, session=ref(x, sid),
                           conversation=ref(x, room_id), subject=ref(x, subject), case=link["case"],
                           channel_identity=link["identity"]["channel_identity"], link_revision=1,
                           identity_grant=link["identity_grant"], owner=lease["owner"], owner_epoch=1,
                           owner_revision=0, work=ref(x, x["work"]), work_revision=1, case_revision=1,
                           resource=link["resource"], purpose="BOOK", demand_revision=1)
            return binding, account

        # 語音交易：旅客打電話接受了一筆預訂。
        voice, voice_account = session("VOICE")
        voice_message = dict(inbound(x, voice["session"]["id"], 1), identity_grant=voice["identity_grant"])
        assert threads.append_event(conn, thread_id=thread, account_id=voice_account,
                                    expected_revision=0, event=voice_message) == "CREATED"

        business_key = "booking:voice-call-1"
        execution_repository.create_execution_task(
            conn, tenant_id=tenant, task_id=task, work_id=x["work"], kind="ACTION",
            operation="booking.create", business_key=business_key, request_hash="a" * 64,
            request_snapshot={"channel": "VOICE"}, postcondition_version="1", postcondition={})

        row = receipt_for(voice, "SUCCEEDED")
        row.result.update(binding=voice, task=ref(x, task), receipt=ref(x, uid()))
        row.accepted.update(binding=voice)
        row.operation.update(task=ref(x, task), resource=voice["resource"])
        row.operation["ownership"].update(case=voice["case"], work=voice["work"], owner_revision=0)
        import json
        for item in (row.result, row.accepted, row.operation):
            item.update(json.loads(json.dumps(item).replace(TENANT, tenant)))
        event, payload = receipt_event(row, 2)
        event.update(schema_version="1.1", event_type="TOOL_RECEIPT", visibility="internal",
                     channel_sequence=2, aggregate_version=2, operation="booking.create",
                     actor=dict(actor_kind="AI_AGENT", actor_id=voice["owner"]["id"]),
                     occurred_at=voice_message["received_at"], received_at=voice_message["received_at"],
                     causation_id=None)
        assert threads.append_event(conn, thread_id=thread, account_id=voice_account,
                                    expected_revision=1, event=event) == "CREATED"
        voice["thread_revision"] = 2
        outbox_inbox_repository.append_next_outbox_event(
            conn, tenant_id=tenant, event_id=uid(), aggregate_type="Thread", aggregate_id=thread,
            event_type="Thread.ToolResult", schema_version="1.1", occurred_at=event["occurred_at"],
            causation_id=event["event_id"], correlation_id=task, payload=payload)
        assert read_booking_receipts(conn, voice) == [row]

        # 語音斷線，旅客改用文字（WEB）查詢：新連線重讀同一筆 operation receipt。
        text, _text_account = session("WEB")
        text["thread_revision"] = 2
        assert read_booking_receipts(conn, text) == [row]

        # 不重複預訂：相同 business_key 再次送出視為同一筆既有任務，不建立第二筆。
        again = execution_repository.create_execution_task(
            conn, tenant_id=tenant, task_id=uid(), work_id=x["work"], kind="ACTION",
            operation="booking.create", business_key=business_key, request_hash="a" * 64,
            request_snapshot={"channel": "WEB"}, postcondition_version="1", postcondition={})
        assert again["id"] == task

        try:
            execution_repository.create_execution_task(
                conn, tenant_id=tenant, task_id=uid(), work_id=x["work"], kind="ACTION",
                operation="booking.create", business_key=business_key, request_hash="b" * 64,
                request_snapshot={"channel": "WEB"}, postcondition_version="1", postcondition={})
            conflicted = False
        except IdempotencyConflict:
            conflicted = True
        assert conflicted, "不同內容卻重用同一 business_key 須視為衝突，而非另建一筆預訂"
