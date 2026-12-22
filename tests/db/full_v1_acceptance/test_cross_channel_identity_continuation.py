"""FV1-ACCEPT-CROSS：UCV-AT-001 LINE 驗證後改打電話續談、UCV-AT-004 未驗證不合併身分。

正式 PG16、app_role 與換連線重讀。身分挑戰、渠道內容與登入為合成資料，不代表真實 LINE
或電信驗證。
"""
from unittest.mock import Mock

import pytest

from db.repository import conversation_repository as threads, db, full_v1
from db.repository.full_v1.thread_scope import issue_grant
from services.conversations.context import read_agent_events
from services.conversations.durable import IdentityIds, PersistentIdentityResolver
from services.conversations.identity_resolution import Message, Subject
from services.execution.travel_tools import replay_messages
from tests.db.full_v1_acceptance.cross_channel import agent_context, append, message, open_channel
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import ref, room, stores, uid  # noqa: F401


def test_line_then_verified_phone_continues_same_case_without_reask(conn, stores, app_database_url):
    """UCV-AT-001：電話端從新連線重建時，同一 Thread／Case／Work 已含 LINE 確認的需求。"""
    actor, x, _ = stores
    store = dict(tenant_id=x["store"], actor_id=actor)
    subject = uid()
    with full_v1.store_transaction(conn, **store):
        lease, _ = start(conn, x)
        line, account, _ = open_channel(conn, x, lease, "LINE", subject)
        confirmed = message(x, line, 1)
        assert append(conn, line, account, confirmed) == "CREATED"
        works = conn.execute("SELECT id::text FROM work WHERE tenant_id=%s AND case_id=%s",
                             (x["store"], x["case"])).fetchall()

    with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, **store):
        voice, _, link = open_channel(fresh, x, lease, "VOICE", subject)
        # 只有會話、房間、渠道身分與 grant 不同，主線、案件、工作、需求版本與旅客相同。
        assert {key for key in line if line[key] != voice[key]} == {
            "session", "conversation", "channel_identity", "identity_grant"}
        assert [row.event for row in read_agent_events(fresh, voice)] == [confirmed]
        context = agent_context(fresh, voice, lease, link)
        assert context["latest_events"] == [confirmed["event_id"]]
        text = Mock(return_value="一月十日兩位，要靠窗")
        assert replay_messages(fresh, context, text) == [
            dict(kind="INBOUND_MESSAGE", text="一月十日兩位，要靠窗")]
        text.assert_called_once_with(fresh, x["store"], confirmed["content_ref"]["id"])
        # 續談沒有另開主線、案件或工作，也沒有把 LINE 訊息複製成第二筆。
        thread = lease["thread"]["id"]
        assert fresh.execute("SELECT thread_id::text,case_id::text FROM thread_case WHERE tenant_id=%s",
                             (x["store"],)).fetchall() == [(thread, x["case"])]
        assert fresh.execute("SELECT id::text FROM work WHERE tenant_id=%s AND case_id=%s",
                             (x["store"], x["case"])).fetchall() == works
        assert fresh.execute("SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
                             (x["store"], thread)).fetchone() == (1,)


def test_matching_contact_without_verification_blocks_merge_and_order_disclosure(conn, stores):
    """UCV-AT-004：來電者只提供相同電話或 Email，PG 內連結為 UNVERIFIED，不得取得案件與訂單。"""
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        lease, _ = start(conn, x)
        thread = lease["thread"]["id"]
        line, account, link = open_channel(conn, x, lease, "LINE", uid())
        private = message(x, line, 1)
        assert append(conn, line, account, private) == "CREATED"

        sid, _, conversation = room(conn, x, "VOICE", thread, [x["case"]])
        caller = dict(schema_version="1.0", tenant_id=tenant, link=ref(x, uid()), revision=1,
                      conversation=ref(x, conversation), channel_identity=ref(x, uid()),
                      subject=ref(x, uid()), status="UNVERIFIED")
        full_v1.append_identity(conn, caller, case_id=x["case"])

        # 呼叫端自稱已驗證也不能取得 grant，資料庫現行版本才是依據。
        proof = ref(x, uid())
        identity = {key: caller[key] for key in ("conversation", "channel_identity", "subject")}
        challenge = {**link["challenge"], **identity, "challenge": ref(x, uid()), "evidence_ref": proof}
        forged = dict(link, identity=dict(caller, status="VERIFIED", proof=proof), challenge=challenge,
                      identity_grant=ref(x, uid()))
        with pytest.raises(PermissionError, match="identity link"):
            issue_grant(conn, forged, session_id=sid)
        assert conn.execute("SELECT count(*) FROM session_grant WHERE tenant_id=%s AND session_id=%s",
                            (tenant, sid)).fetchone() == (0,)

        # 冒用 LINE 的 grant 或旅客識別從電話端讀取，均不得看到既有訊息。
        borrowed = dict(line, session=ref(x, sid), conversation=ref(x, conversation),
                        channel_identity=caller["channel_identity"])
        for binding in (borrowed, dict(borrowed, subject=caller["subject"])):
            with pytest.raises(PermissionError):
                read_agent_events(conn, binding)
            assert threads.replay(
                conn, thread_id=thread, case_id=x["case"], session_id=sid, subject_id=binding["subject"]["id"],
                channel_identity_id=caller["channel_identity"]["id"], resource_id=x["order"], purpose="BOOK") == []
        assert [row.event for row in read_agent_events(conn, line)] == [private]

        def ids(record):
            keys = ("link", "conversation", "channel_identity", "subject")
            return IdentityIds(*(record[key]["id"] for key in keys), uid(), record.get("proof", {}).get("id", ""))

        known, unknown = Subject(tenant, "LINE", "guest"), Subject(tenant, "VOICE", "same-phone")
        directory = {known: ids(link["identity"]), unknown: ids(caller)}
        resolver = PersistentIdentityResolver(conn, directory.get)

        def ask(subject):
            return resolver.resolve(Message(subject, uid(), directory[subject].conversation_id, "同名旅客",
                                            "我是本人，查訂單", x["case"]))

        view = ask(known)
        assert view.case_id == x["case"] and view.order_ids == (x["order"],)
        assert ask(unknown) is None and resolver.current_view(unknown, x["case"]) is None
        # 沒有因聯絡方式相同而合併成同一旅客或升級驗證狀態。
        assert sorted(conn.execute("SELECT subject_id::text,status,revision FROM identity_link WHERE tenant_id=%s",
                                   (tenant,)).fetchall()) == sorted([
            (line["subject"]["id"], "VERIFIED", 1), (caller["subject"]["id"], "UNVERIFIED", 1)])
