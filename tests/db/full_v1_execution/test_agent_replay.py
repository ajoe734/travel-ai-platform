"""正式主線與 grant。合成文字、模型與當前語音投影。"""
from unittest.mock import Mock

import pytest

from db.repository import conversation_repository as threads, db, full_v1
from services.conversations.context import ScopedEvent, build_agent_context, read_agent_events
from services.execution.travel_tools import ResponsesModel, replay_messages
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import grant, inbound, ref, room, stores, uid


def test_voice_replay_loses_revoked_line_content(conn, stores, app_database_url):
    actor, x, _ = stores
    store = dict(tenant_id=x["store"], actor_id=actor)
    subject = uid()
    with full_v1.store_transaction(conn, **store):
        lease, _ = start(conn, x)
        thread = lease["thread"]["id"]
        sid, account, conversation = room(conn, x, "LINE", thread, [x["case"]])
        line = grant(conn, x, sid, conversation, subject)
        event = dict(inbound(x, sid, 1), identity_grant=line["identity_grant"])
        assert threads.append_event(conn, thread_id=thread, account_id=account,
                                    expected_revision=0, event=event) == "CREATED"
        voice, _, room_id = room(conn, x, "VOICE", thread, [x["case"]])
        link = grant(conn, x, voice, room_id, subject)
        tenant, environment = threads.scope(conn)
        binding = dict(schema_version="1.1", tenant_id=tenant, environment=environment,
                       thread=lease["thread"], thread_revision=1, session=ref(x, voice),
                       conversation=ref(x, room_id), subject=ref(x, subject), case=link["case"],
                       channel_identity=link["identity"]["channel_identity"], link_revision=1,
                       identity_grant=link["identity_grant"], owner=lease["owner"], owner_epoch=1,
                       owner_revision=0, work=ref(x, x["work"]), work_revision=1, case_revision=1,
                       resource=link["resource"], purpose="BOOK", demand_revision=1)
        rows = read_agent_events(conn, binding)
        assert rows == [ScopedEvent(binding, event)]
        context = build_agent_context(tenant_id=tenant, environment=environment, binding=binding,
                                      lease=lease, link=link, now="2026-12-01T00:00:00Z",
                                      events=rows)
    text = Mock(return_value="兩人")
    with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, **store):
        assert replay_messages(fresh, context, text) == [dict(kind="INBOUND_MESSAGE", text="兩人")]

    def revoke_during_read(reader, tenant_id, key):
        with db.connect(app_database_url) as writer, full_v1.store_transaction(writer, **store):
            full_v1.append_identity(writer, dict(line["identity"], status="REVOKED", revision=2,
                                                 revocation=ref(x, uid())), case_id=x["case"])
        return text(reader, tenant_id, key)

    client = Mock()
    model = ResponsesModel(client, "synthetic", lambda: full_v1.store_transaction(conn, **store),
                           revoke_during_read, lambda reader: context)
    text.reset_mock()
    with pytest.raises(PermissionError, match="event no longer visible"):
        model(context)
    client.responses.create.assert_not_called()
    with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, **store):
        assert read_agent_events(fresh, binding) == []
        with pytest.raises(PermissionError):
            replay_messages(fresh, context, text)
        text.assert_called_once_with(conn, tenant, event["content_ref"]["id"])


def test_booking_receipt_restart_and_revocation(conn, stores, app_database_url):
    """合成 #316 的收據與 outbox，透過正式 repository 落盤並換連線重建。"""
    import json
    from db.repository import execution_repository, outbox_inbox_repository
    from services.conversations.context import read_booking_receipts
    from tests.full_v1.booking.test_agent_context import TENANT, receipt_event, receipt_for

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
            return binding, account, link

        line, account, _ = session("LINE")
        voice, _, viewer = session("VOICE")
        message = dict(inbound(x, line["session"]["id"], 1), identity_grant=line["identity_grant"])
        assert threads.append_event(conn, thread_id=thread, account_id=account,
                                    expected_revision=0, event=message) == "CREATED"
        for reader in (read_agent_events, read_booking_receipts):
            for field in ("case_revision", "demand_revision", "work_revision", "owner_revision", "owner_epoch"):
                with pytest.raises(ValueError, match="stale"):
                    reader(conn, dict(voice, **{field: voice[field] + 1}))
            with pytest.raises(ValueError, match="stale case or work"):
                reader(conn, dict(voice, work=ref(x, uid())))
        assert read_booking_receipts(conn, voice) == []
        execution_repository.create_execution_task(
            conn, tenant_id=tenant, task_id=task, work_id=x["work"], kind="ACTION", operation="booking.create",
            business_key="booking:create:45", request_hash="a"*64, request_snapshot={"channel": "LINE"},
            postcondition_version="1", postcondition={})
        for n, status in enumerate(("UNKNOWN", "SUCCEEDED"), 2):
            row = receipt_for(voice, status)
            row.result.update(binding=line, task=ref(x, task), receipt=ref(x, uid()))
            row.accepted.update(binding=line)
            row.operation.update(task=ref(x, task), resource=line["resource"])
            row.operation["ownership"].update(case=line["case"], work=line["work"], owner_revision=0)
            for item in (row.result, row.accepted, row.operation):
                item.update(json.loads(json.dumps(item).replace(TENANT, tenant)))
            event, payload = receipt_event(row, n)
            event.update(schema_version="1.1", event_type="TOOL_RECEIPT", visibility="internal",
                         channel_sequence=n, aggregate_version=n, operation="booking.create",
                         actor=dict(actor_kind="AI_AGENT", actor_id=line["owner"]["id"]),
                         occurred_at=message["received_at"], received_at=message["received_at"], causation_id=None)
            assert threads.append_event(conn, thread_id=thread, account_id=account,
                                        expected_revision=n-1, event=event) == "CREATED"
            voice["thread_revision"] = n
            with pytest.raises(ValueError, match="missing"):
                read_booking_receipts(conn, voice)
            outbox_inbox_repository.append_next_outbox_event(
                conn, tenant_id=tenant, event_id=uid(), aggregate_type="Thread", aggregate_id=thread,
                event_type="Thread.ToolResult", schema_version="1.1", occurred_at=event["occurred_at"],
                causation_id=event["event_id"], correlation_id=task, payload=payload)
            assert read_booking_receipts(conn, voice) == [row]

    with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, **store):
        assert read_booking_receipts(fresh, voice) == [row]
        # 同一主線新增內部收據後，旅客可見訊息不變，舊版仍須拒絕。
        with pytest.raises(ValueError, match="stale thread"):
            read_agent_events(fresh, dict(voice, thread_revision=1))
        assert [r.event for r in read_agent_events(fresh, voice)] == [message]
        with pytest.raises(ValueError, match="stale"):
            read_booking_receipts(fresh, dict(voice, thread_revision=2))
        full_v1.append_identity(fresh, dict(viewer["identity"], status="REVOKED", revision=2,
                                           revocation=ref(x, uid())), case_id=x["case"])
        with pytest.raises(PermissionError):
            read_booking_receipts(fresh, voice)
