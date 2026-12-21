"""正式主線與 grant。只替換去識別文字讀取。"""
from unittest.mock import Mock

import pytest

from db.repository import conversation_repository as threads, db, full_v1
from services.conversations.context import ScopedEvent, build_agent_context
from services.execution.travel_tools import replay_messages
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
        context = build_agent_context(tenant_id=tenant, environment=environment, binding=binding,
                                      lease=lease, link=link, now="2026-12-01T00:00:00Z",
                                      events=[ScopedEvent(binding, event)])
    text = Mock(return_value="兩人")
    with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, **store):
        assert replay_messages(fresh, context, text) == [dict(kind="INBOUND_MESSAGE", text="兩人")]
        full_v1.append_identity(fresh, dict(line["identity"], status="REVOKED", revision=2,
                                           revocation=ref(x, uid())), case_id=x["case"])
        with pytest.raises(PermissionError):
            replay_messages(fresh, context, text)
        text.assert_called_once_with(fresh, tenant, event["content_ref"]["id"])
