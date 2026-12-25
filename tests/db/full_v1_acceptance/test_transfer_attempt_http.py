"""FV1-ACCEPT-CROSS-DEV-11 接回 FV1-ACCEPT-CROSS 的 UCV-AT-007/008。

正式 WSGI、ThreadRuntime、Gateway、app_role 與 PG。登入、WebRTC、PBX 證明和
交還重讀來源為合成資料。歷史收據與本次接管分開驗證，真實通話仍由原卡驗收。
"""
from dataclasses import replace

import pytest

from connectors.voice_gateway.types import TransferState
from db.repository import conversation_repository, db, full_v1, voice_repository
from db.repository.full_v1.thread_scope import append_lease
from services.application.http import Application, StaticSessionResolver
from services.application.threads import ThreadRuntime
from services.conversations.ownership import LeaseEvent, apply_thread_event
from services.conversations.transfer_evidence import read_transfer_attempt_evidence
from services.voice.errors import VoiceStateConflict
from tests.db.full_v1_application.test_thread_http import login
from tests.db.full_v1_schema.test_thread import END, inbound, ref, stores, uid
from tests.db.full_v1_voice.test_travel_gateway_pg import call
from tests.full_v1.application.test_http_entrypoint import call as http


def _claim(conn, thread, actor, attempt, bridge, epoch):
    request = LeaseEvent(thread=thread, event_id=uid(), kind="REQUEST", expected_epoch=epoch,
                         attempt=attempt)
    apply_thread_event(conn, request)
    claim = replace(request, event_id=uid(), kind="CLAIM", expected_epoch=epoch + 1,
                    source="PBX", actor=actor, accepted_evidence=dict(thread, id=uid()),
                    connected_evidence=bridge)
    proof = dict(thread=thread, attempt=attempt, actor=actor, expected_epoch=epoch + 1,
                 accepted=claim.accepted_evidence, connected=bridge, outcome="BRIDGED")
    apply_thread_event(conn, claim, read_evidence=lambda *_: proof)


@pytest.mark.parametrize("outcome", ["FAILED", "CONNECTED"])
def test_transfer_after_handback(call, stores, app_database_url, outcome):
    gateway, route = call
    b = route.binding
    tenant, sid = b.tenant_id, route.session_id
    args = tenant, b.provider_ref
    x = {"store": tenant, "case": b.case_id}
    thread = ref(x, b.thread_id)
    scope = dict(**route.local(), thread_id=b.thread_id, case_id=b.case_id)
    with gateway.store.control(route) as (conn, _):
        actor = conn.execute("SELECT current_setting('app.actor_id')").fetchone()[0]
        _, case = voice_repository.lock_session_and_case(conn, **route.local())
        ai, initial = case["current_owner"], case["owner_revision"]
        assert conversation_repository.append_event(
            conn, thread_id=b.thread_id, account_id=b.account_id, expected_revision=0,
            event=inbound(x, sid, 1),
        ) == "CREATED"
        append_lease(conn, dict(schema_version="1.1", tenant_id=tenant, thread=thread,
                                owner=ref(x, ai["actor_id"]), owner_epoch=1, state="AI_ACTIVE",
                                handoff_attempt=None, accepted_evidence=None,
                                connected_evidence=None, expires_at=END), expected_epoch=0)

    other_actor, other, _ = stores
    merchant = login(x, actor)
    sessions = StaticSessionResolver({
        "merchant": merchant, "other": login(other, other_actor),
        "reader": replace(merchant, capabilities=frozenset({"workbench:read"})),
    })
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
                            voice=lambda *_: (gateway, "desk"))
    app = Application(sessions=sessions, workbench=None, threads=runtime)
    path = f"/v1/threads/{b.thread_id}/"
    body = dict(session_id=sid)
    links = {}
    receipts = {}
    lease_events = []

    def request():
        for token in ("reader", "other"):
            assert http(app, "POST", path + "transfer", token=token, body=body)[0] == 403
        assert http(app, "POST", path + "transfer", body=dict(session_id=uid()))[0] == 403
        status, result, _ = http(app, "POST", path + "transfer", body=body)
        assert status == 200 and result["state"] == "REQUESTED"
        remote = result["transfer_id"]
        with gateway.store.control(route) as (conn, _):
            local = gateway.store.transfer_id(conn, route, remote)
        assert remote not in links and local not in links.values()
        links[remote] = local
        # 會話屬於此 Thread 但已在轉接中，是狀態衝突。唯讀、他店與未知會話仍是 403。
        status, problem, _ = http(app, "POST", path + "transfer", body=body)
        assert (status, problem["code"]) == (409, "THREAD_CONFLICT")
        for token, sent in (("reader", body), ("other", body), ("merchant", dict(session_id=uid()))):
            assert http(app, "POST", path + "transfer", token=token, body=sent)[0] == 403
        return remote, local

    def check(remote, status, raw, revision, bridge=None):
        local = links[remote]
        human = raw == "CLOSED"
        expected_owner = dict(actor_kind="HUMAN_MERCHANT", actor_id="transfer:" + local) if human else ai
        with gateway.store.control(route) as (conn, _):
            session, case = voice_repository.lock_session_and_case(conn, **route.local())
            assert (session["status"], session["case_id"], session["provider_session_ref"]) == (
                raw, b.case_id, b.provider_ref)
            assert (case["current_owner"], case["owner_revision"]) == (expected_owner, initial + revision)
            rows = conn.execute(
                """SELECT id::text,status,provider_result_ref FROM voice_transfer
                   WHERE tenant_id=%s AND session_id=%s""", (tenant, sid)).fetchall()
            expected = {key: ("CONNECTED", value[0]) for key, value in receipts.items()}
            provider_ref = {"REQUESTED": None, "CONNECTED": bridge}.get(status, remote)
            expected[local] = (status, provider_ref)
            assert {key: (state, provider) for key, state, provider in rows} == expected
            mappings = conn.execute(
                """SELECT correlation_id::text,payload FROM outbox_event WHERE tenant_id=%s
                   AND aggregate_type='VoiceGatewayTransfer' AND aggregate_id=%s ORDER BY sequence""",
                (tenant, sid)).fetchall()
            assert mappings == [(b.thread_id, dict(local=v, transfer_id=k)) for k, v in links.items()]
            events = conn.execute(
                """SELECT payload->>'kind',payload->'attempt',payload->>'state' FROM outbox_event
                   WHERE tenant_id=%s AND aggregate_id=%s AND event_type='Thread.LeaseEvent'
                   ORDER BY sequence""", (tenant, b.thread_id)).fetchall()
            assert events == lease_events
            for key in reversed(list(links.values())):
                evidence = read_transfer_attempt_evidence(conn, **scope, transfer_id=key)
                connected = conn.execute(
                    """SELECT id,correlation_id::text,payload,occurred_at FROM outbox_event
                       WHERE tenant_id=%s AND aggregate_type='VoiceTransfer' AND aggregate_id=%s
                       AND event_type='VoiceTransferConnected'""", (tenant, key)).fetchall()
                if key != local:
                    # 轉接中舊收據仍保留在 PG，讀取器只接受 ACTIVE / CLOSED 的交還快照。
                    assert connected == [receipts[key][1]]
                    if raw == "TRANSFERRING":
                        assert evidence is None
                    else:
                        assert evidence == receipts[key][2]
                    continue
                assert (evidence.transfer_id, evidence.status) == (local, status)
                if status != "CONNECTED":
                    assert evidence.connection is None and connected == []
                    continue
                event, = connected
                _, correlation, payload, occurred = event
                assert correlation == payload["session_id"] == sid
                assert payload["case_id"] == b.case_id and payload["ownership"] == "TRANSFERRED"
                proof = evidence.connection
                assert proof.verified and proof.evidence_ref == ref(x, local)
                assert proof.provider_result_ref == bridge and proof.connected_at == occurred.isoformat()
                snapshot = bridge, event, evidence
                assert receipts.setdefault(local, snapshot) == snapshot

        code, timeline, _ = http(app, "GET", path + "timeline", token="reader")
        assert code == 200
        header = timeline["header"]
        assert header["thread"] == thread and header["cases"] == [ref(x, b.case_id)]
        owner = header["ownership"]
        assert owner["human_connected"] is human
        assert owner["owner_epoch"] == len(lease_events) + 1
        assert owner["handoff_attempt"] == (ref(x, local) if human else None)
        item, = timeline["sessions"]
        assert (item["session_id"], item["case"], item["provider_session_ref"]) == (
            sid, ref(x, b.case_id), b.provider_ref)
        assert item["raw_status"] == raw
        assert item["connection_status"] == ("UNKNOWN" if raw == "ACTIVE" else raw)
        assert item["connected_confirmed"] is False
        history = None if raw == "TRANSFERRING" else receipts[next(reversed(receipts))][2].connection
        assert item["connected_evidence_ref"] == (history.evidence_ref if history else None)
        assert item["provider_result_ref"] == (history.provider_result_ref if history else None)
        assert item["connected_at"] == (history.connected_at if history else None)

    def connect(remote, local, epoch, revision):
        bridge = uid()
        attempt = ref(x, local)
        with gateway.store.control(route) as (conn, _):
            _claim(conn, thread, ref(x, actor), attempt, ref(x, bridge), epoch)
        lease_events.extend([("REQUEST", attempt, "HUMAN_REQUESTED"), ("CLAIM", attempt, "HUMAN_ACTIVE")])
        for _ in range(2):
            result = gateway.transfer_result(*args, remote, TransferState.BRIDGED_CONNECTED, connected_ref=bridge)
            gateway.resolve = lambda *_: replace(route, owner_epoch=result.owner_epoch_after)
            check(remote, "CONNECTED", "CLOSED", revision, bridge)
        return bridge

    first, original = request()
    gateway.transfer_result(*args, first, TransferState.RINGING)
    original_bridge = connect(first, original, 1, 1)
    gateway.store.resume_reader = lambda *_: ref(x, uid())
    released = gateway.release(*args, first)
    assert released.owner_epoch == 3
    route = replace(route, owner_epoch=3, thread_epoch=5)
    gateway.resolve = lambda *_: route
    lease_events.extend([("RETURN", ref(x, original), "AI_RESUME_PENDING"),
                         ("RESUME", ref(x, original), "AI_ACTIVE")])
    with pytest.raises(PermissionError, match="not a connected human transfer"):
        gateway.release(*args, first)
    check(first, "CONNECTED", "ACTIVE", 2, original_bridge)
    assert http(app, "GET", path + "timeline", token="other")[0] == 403
    with full_v1.store_transaction(conn, tenant_id=other["store"], actor_id=other_actor):
        assert read_transfer_attempt_evidence(
            conn, **dict(scope, tenant_id=other["store"]), transfer_id=original) is None
    with gateway.store.control(route) as (conn, _):
        for field in ("thread_id", "case_id", "session_id", "transfer_id"):
            wrong = dict(scope, transfer_id=original)
            wrong[field] = uid()
            assert read_transfer_attempt_evidence(conn, **wrong) is None

    second, current = request()
    check(second, "REQUESTED", "TRANSFERRING", 2)
    with pytest.raises(VoiceStateConflict, match="invalid transfer/session transition"):
        gateway.transfer_result(*args, second, TransferState.BRIDGED_CONNECTED, connected_ref=uid())
    check(second, "REQUESTED", "TRANSFERRING", 2)
    gateway.transfer_result(*args, second, TransferState.RINGING)
    check(second, "RINGING", "TRANSFERRING", 2)
    if outcome == "CONNECTED":
        connect(second, current, 5, 3)
    else:
        for _ in range(2):
            gateway.transfer_result(*args, second, TransferState.FAILED_NO_AGENT)
            check(second, "FAILED", "ACTIVE", 2)
        with pytest.raises(VoiceStateConflict, match="invalid transfer/session transition"):
            gateway.transfer_result(*args, second, TransferState.RINGING)
        check(second, "FAILED", "ACTIVE", 2)
