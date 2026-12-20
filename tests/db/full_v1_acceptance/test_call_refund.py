"""V1-AT-035：同案通話斷線後，由新服務實例查核退款。"""
from uuid import uuid4

from db.repository import db
from services.aftercare.service import Aftercare
from services.voice.service import VoiceService
from tests.db.full_v1_aftercare.test_application import approve, balance, setup


def test_call_ends_before_refund(conn, tenant_a, setup):
    source, service, args, case = setup
    voice = VoiceService()
    with db.tenant_transaction(conn, tenant_a):
        session = voice.create_session(
            conn, tenant_id=tenant_a, case_id=case, transport="WEBRTC",
            provider_session_ref=str(uuid4()), recording_policy={}, recording_notice_given=False,
        )
        scope = dict(tenant_id=tenant_a, session_id=session["id"])
        voice.start_session(conn, **scope)

    source.replies = ["ACCEPTED", "TIMEOUT", "SUCCEEDED"]
    request = approve(conn, tenant_a, setup)
    result = service.execute(conn, **request)
    assert result["state"] == "PENDING"
    with db.tenant_transaction(conn, tenant_a):
        assert voice.disconnect_session(conn, **scope)["status"] == "DISCONNECTED"

    resumed = Aftercare(source, source)
    action = result["id"]
    with db.tenant_transaction(conn, tenant_a):
        progress = resumed.progress(conn, actor=source.actor, action=action)
        assert progress["refund"] == "PENDING" and progress["next_run_at"] and not progress["complete"]
    assert resumed.reconcile(conn, tenant_id=tenant_a, action=action)["state"] == "UNKNOWN"
    assert balance(conn, tenant_a, args) == (60, 0)
    assert resumed.execute(conn, **request)["id"] == action
    assert resumed.reconcile(conn, tenant_id=tenant_a, action=action)["state"] == "SUCCEEDED"
    assert balance(conn, tenant_a, args) == (0, 60)
    assert [method for method, _ in source.calls] == ["submit", "lookup", "lookup"]
    assert len({key for _, key in source.calls}) == 1
