"""僅替換來源與外部供應商。正式 app_role、主線、授權、售後交易、原鍵重播。"""
import pytest

from db.repository import conversation_repository as threads, full_v1
from db.repository.full_v1.thread_scope import issue_grant
from services.aftercare.service import Aftercare
from services.aftercare.thread_tools import RemedySelection, submit_remedy
from tests.db.full_v1_aftercare.test_application import Source
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import grant, inbound, ref, room, stores, uid


def test_thread_cancel_rolls_back_lost_channel_and_replays_once(conn, stores):
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        lease, _ = start(conn, x)
        thread = lease["thread"]["id"]
        owner = lease["owner"]["id"]
        source = Source(owner, conn)
        source.changes.update(amount=0)
        sid, account, conversation = room(conn, x, "LINE", thread, [x["case"]])
        link = grant(conn, x, sid, conversation, source.subject["actor_id"])
        link.update(purpose="CANCEL", identity_grant=ref(x, uid()),
                    challenge=dict(link["challenge"], challenge=ref(x, uid())))
        issue_grant(conn, link, session_id=sid)
        event = dict(inbound(x, sid, 1), identity_grant=link["identity_grant"])
        assert threads.append_event(conn, thread_id=thread, account_id=account,
                                    expected_revision=0, event=event) == "CREATED"
        b = dict(schema_version="1.1", tenant_id=tenant, environment=threads.scope(conn)[1],
                 thread=lease["thread"], thread_revision=1, session=ref(x, sid),
                 conversation=ref(x, conversation), subject=link["identity"]["subject"], case=link["case"],
                 channel_identity=link["identity"]["channel_identity"], link_revision=1,
                 identity_grant=link["identity_grant"], owner=lease["owner"], owner_epoch=1,
                 owner_revision=0, work=ref(x, x["work"]), work_revision=1, case_revision=1,
                 resource=link["resource"], purpose="CANCEL", demand_revision=1)
        source.approved = Aftercare(source, source).preview(
            conn, actor=owner, order_id=x["order"], work_id=x["work"], operation="CANCEL", option="standard")
    selected = RemedySelection(b, source.approved["id"], source.approved["hash"], "v1")
    execution = dict(schema_version="1.0", tenant_id=tenant, scope="EXECUTION", case=b["case"],
                     work=b["work"], owner_revision=0, owner=dict(actor_kind="AI_AGENT", actor_id=owner))

    def submit(enabled):
        return submit_remedy(conn, authority=source, provider=source, selected=selected, store_actor=actor,
                                  reload=lambda c, binding: (selected, execution, enabled))

    with pytest.raises(PermissionError, match="selection"):
        submit(False)
    assert not source.calls
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute("SELECT count(*) FROM remedy_action WHERE preview_id=%s",
                            (selected.preview,)).fetchone() == (0,)
    source.replies = ["TIMEOUT"]
    first = submit(True)
    assert first["state"] == "UNKNOWN"
    assert submit(True)["id"] == first["id"]
    assert [method for method, _ in source.calls] == ["submit"]

    # 同一旅客在語音重新試算，不能把新 preview 當成另一筆取消，也不能沿用 LINE grant。
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        voice, _, room_id = room(conn, x, "VOICE", thread, [x["case"]])
        voice_link = grant(conn, x, voice, room_id, source.subject["actor_id"])
        voice_link.update(purpose="CANCEL", identity_grant=ref(x, uid()),
                          challenge=dict(voice_link["challenge"], challenge=ref(x, uid())))
        issue_grant(conn, voice_link, session_id=voice)
        voice_binding = dict(b, session=ref(x, voice), conversation=ref(x, room_id),
                             channel_identity=voice_link["identity"]["channel_identity"],
                             identity_grant=voice_link["identity_grant"])
        request = dict(actor=owner, order_id=x["order"], work_id=x["work"],
                       operation="CANCEL", option="standard")
        renewed = Aftercare(source, source).preview(conn, **request)
        assert renewed["id"] != selected.preview and renewed["hash"] == selected.digest
    selected = RemedySelection(voice_binding, renewed["id"], renewed["hash"], "v1")
    with pytest.raises(PermissionError, match="selection"):
        submit(False)
    assert submit(True) == dict(id=first["id"], state="UNKNOWN")

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        source.changes.update(fee=1)
        changed = Aftercare(source, source).preview(conn, **request)
    selected = RemedySelection(voice_binding, changed["id"], changed["hash"], "v1")
    with pytest.raises(ValueError, match="相同操作內容不同"):
        submit(True)
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        assert conn.execute("""SELECT id::text,business_key,state FROM remedy_action
                               WHERE tenant_id=%s AND work_id=%s""", (tenant, x["work"])).fetchall() == [
            (first["id"], source.calls[0][1], "UNKNOWN")]
    assert [method for method, _ in source.calls] == ["submit"]
