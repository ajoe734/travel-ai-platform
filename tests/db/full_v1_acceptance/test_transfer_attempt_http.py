"""FV1-ACCEPT-CROSS-DEV-11 接回 FV1-ACCEPT-CROSS 的 UCV-AT-007/008。

正式 WSGI、ThreadRuntime、Gateway、app_role 與 PG。登入、WebRTC、PBX 證明和
交還重讀來源為合成資料。歷史收據與本次接管分開驗證，真實通話仍由原卡驗收。
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace

import psycopg
from psycopg import sql
import pytest

from connectors.voice_gateway.types import SessionState, TransferState
from db.repository import case_repository, conversation_repository, db, full_v1, outbox_inbox_repository, voice_repository
from db.repository.full_v1.thread_scope import append_lease
from services.application.http import Application, StaticSessionResolver
from services.application.threads import ThreadRuntime
from services.conversations.ownership import LeaseEvent, apply_thread_event
from services.conversations.transfer_evidence import read_transfer_attempt_evidence
from services.voice.errors import VoiceStateConflict
from services.voice.thread_binding import TrustedVoiceBinding
from tests.db.full_v1_application.test_thread_http import login
from tests.db.full_v1_schema.test_thread import END, grant, inbound, ref, room, stores, uid
from tests.db.full_v1_voice.test_travel_gateway_pg import call
from tests.full_v1.application.test_http_entrypoint import call as http


def tenant_tables(admin_url, tenants):
    """以管理連線計算所有含 tenant_id 的資料表的筆數與內容雜湊，用來核對沒有任何寫入。"""
    result = {}
    with psycopg.connect(admin_url) as conn:
        for table, in conn.execute(
                """SELECT c.table_name FROM information_schema.columns c JOIN information_schema.tables t
                   USING (table_schema,table_name) WHERE c.table_schema='public' AND c.column_name='tenant_id'
                   AND t.table_type='BASE TABLE' ORDER BY 1""").fetchall():
            count, digest = conn.execute(sql.SQL(
                """SELECT count(*),md5(coalesce(string_agg(md5(t::text),'' ORDER BY md5(t::text)),''))
                   FROM {} t WHERE tenant_id::text=ANY(%s)""").format(sql.Identifier(table)), (tenants,)).fetchone()
            result[table] = f"{count}:{digest}"
    return result


def provider_requests(gateway):
    """記錄供應商端實際受理的轉接。"""
    accepted, request = [], gateway.boundary.request_transfer

    def record(**kwargs):
        transfer = request(**kwargs)
        accepted.append(transfer.transfer_id)
        return transfer

    gateway.boundary.request_transfer = record
    return accepted


def contradict(conn, *, tenant_id, session_id, transfer_id):
    """尚未接通的轉接卻有接通事件，正式查核不採信其中任何一方。"""
    outbox_inbox_repository.append_outbox_event(
        conn, tenant_id=tenant_id, event_id=uid(), aggregate_type="VoiceTransfer", aggregate_id=transfer_id,
        sequence=1, event_type="VoiceTransferConnected", schema_version="1", correlation_id=session_id,
        payload=dict(session_id=session_id), occurred_at="2026-12-26T00:00:00Z")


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
        key = uid()
        sent = dict(headers={"HTTP_IDEMPOTENCY_KEY": key})
        for token in ("reader", "other"):
            assert http(app, "POST", path + "transfer", token=token, body=body, **sent)[0] == 403
        assert http(app, "POST", path + "transfer", body=dict(session_id=uid()), **sent)[0] == 403
        status, result, _ = http(app, "POST", path + "transfer", body=body, **sent)
        assert (status, result["state"], result["attempt_id"]) == (200, "REQUESTED", key)
        remote = result["transfer_id"]
        with gateway.store.control(route) as (conn, _):
            local = gateway.store.transfer_id(conn, route, remote)
        assert local == key and remote not in links and local not in links.values()
        links[remote] = local
        # 會話屬於此 Thread 但已在轉接中，是狀態衝突。唯讀、他店與未知會話仍是 403。
        again = {"HTTP_IDEMPOTENCY_KEY": uid()}
        status, problem, _ = http(app, "POST", path + "transfer", body=body, headers=again)
        assert (status, problem["code"]) == (409, "THREAD_CONFLICT")
        for token, target in (("reader", body), ("other", body), ("merchant", dict(session_id=uid()))):
            assert http(app, "POST", path + "transfer", token=token, body=target, headers=again)[0] == 403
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


@pytest.fixture
def desk(call, stores, app_database_url, admin_database_url):
    """同一據點的三通 AI 通話：原通話、同一 Thread 另一案的通話、另一 Thread 同一案的通話。"""
    gateway, route = call
    b = route.binding
    tenant, x = b.tenant_id, dict(store=b.tenant_id, case=b.case_id)
    second = uid()
    with gateway.store.transaction(route) as conn:
        actor = conn.execute("SELECT current_setting('app.actor_id')").fetchone()[0]
        case_repository.create_case(
            conn, tenant_id=tenant, case_id=second, case_type="BOOKING", demand_revision=1,
            current_owner={"actor_kind": "AI_AGENT", "actor_id": uid()}, next_step={"summary": "另一案"})
        others = [(b.thread_id, room(conn, x, "VOICE", b.thread_id, [second])[0], second)]
        elsewhere = uid()
        others.append((elsewhere, room(conn, x, "VOICE", elsewhere, [b.case_id])[0], b.case_id))
    sessions = StaticSessionResolver({
        "merchant": login(x, actor), "other": login(stores[1], stores[0]),
        "reader": replace(login(x, actor), capabilities=frozenset({"workbench:read"}))})
    # 每個請求各自連線，與正式組裝相同。
    store = dict(tenant_id=tenant, actor_id=actor)

    @contextmanager
    def transaction(_):
        with db.connect(app_database_url) as fresh, full_v1.store_transaction(fresh, **store):
            yield fresh

    gateway.store.transaction = transaction
    app = Application(sessions=sessions, workbench=None, threads=ThreadRuntime(
        lambda: db.connect(app_database_url), lambda *_: True, "MOCK", voice=lambda *_: (gateway, "desk")))

    def post(action, body, key=None, *, thread=b.thread_id, token="merchant"):
        status, result, _ = http(app, "POST", f"/v1/threads/{thread}/{action}", token=token, body=body,
                                 headers={} if key is None else {"HTTP_IDEMPOTENCY_KEY": key})
        return status, result

    def transfer(key, session=route.session_id, **scope):
        status, result = post("transfer", dict(session_id=session), key, **scope)
        return status, result.get("code", result.get("attempt_id"))

    def evidence(key, **change):
        scope = {k: change.pop(k) for k in ("thread", "token") if k in change}
        status, result = post("transfer-evidence", dict(
            dict(case_id=b.case_id, session_id=route.session_id, attempt_id=key), **change), **scope)
        return (status, result["status"]) if status == 200 else (status, result["code"])

    def rows():
        with psycopg.connect(admin_database_url) as admin:
            return dict(admin.execute("SELECT id::text,status FROM voice_transfer WHERE tenant_id=%s", (tenant,)).fetchall())

    return SimpleNamespace(
        gateway=gateway, route=route, x=x, actor=actor, others=others, second=second, transfer=transfer,
        evidence=evidence, rows=rows, accepted=provider_requests(gateway), transaction=transaction,
        written=lambda: tenant_tables(admin_database_url, [tenant, stores[1]["store"]]),
        result=lambda remote, state: gateway.transfer_result(tenant, b.provider_ref, remote, state))


CONFLICT = 409, "THREAD_CONFLICT"
NOT_FOUND = 200, None


def _late_request_is_rejected(desk, key, **scope):
    before, accepted = desk.written(), list(desk.accepted)
    assert desk.transfer(key, **scope) == CONFLICT
    assert desk.written() == before and desk.accepted == accepted


def test_transfer_key_identifies_exactly_one_attempt(desk):
    before = desk.written()
    for key in (None, "", "not-a-uuid", "7C9E6679-7425-40DE-944B-E07FC1F90AE7"):
        assert desk.transfer(key) == (400, "INVALID_REQUEST")
    assert desk.written() == before and desk.accepted == []

    first = uid()
    assert desk.transfer(first) == (200, first)
    assert desk.rows() == {first: "REQUESTED"} and len(desk.accepted) == 1
    _late_request_is_rejected(desk, first)  # 轉接中
    desk.result(desk.accepted[0], TransferState.RINGING)
    desk.result(desk.accepted[0], TransferState.FAILED_NO_AGENT)
    with desk.transaction(None) as conn:
        assert voice_repository.get_session(conn, **desk.route.local())["status"] == "ACTIVE"
    _late_request_is_rejected(desk, first)  # 已 FAILED，通話回到 ACTIVE

    again = uid()
    assert desk.transfer(again) == (200, again)
    assert desk.rows() == {first: "FAILED", again: "REQUESTED"} and len(desk.accepted) == 2
    assert desk.evidence(first) == (200, "FAILED") and desk.evidence(again) == (200, "REQUESTED")
    _late_request_is_rejected(desk, first)


def test_transfer_key_cannot_move_to_another_call(desk):
    """另一通電話仍在 ACTIVE 且已接上同一個 Gateway，只因鍵已用過而被拒。"""
    b = desk.route.binding
    key = uid()
    assert desk.transfer(key) == (200, key)
    binding = TrustedVoiceBinding(b.tenant_id, b.thread_id, uid(), uid(), uid(), b.case_id, uid())
    voice = desk.gateway.store.voice
    with desk.transaction(None) as conn:
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'VOICE')", (b.tenant_id, binding.account_id, uid()))
        session = voice.create_thread_bound_session(
            conn, binding=binding, transport="WEBRTC", provider_session_ref=binding.provider_ref,
            recording_policy={"recording": False}, recording_notice_given=False)["id"]
        order, = conn.execute("SELECT id::text FROM order_record WHERE tenant_id=%s AND case_id=%s",
                              (b.tenant_id, b.case_id)).fetchone()
        subject = uid()
        link = grant(conn, dict(desk.x, order=order), session, binding.conversation_id, subject)
        other = replace(desk.route, binding=binding, session_id=session, subject_id=subject,
                        identity_grant_id=link["identity_grant"]["id"])
        voice.start_session(conn, **other.local())
    routes = {b.provider_ref: desk.route, binding.provider_ref: other}
    desk.gateway.resolve = lambda _, provider: routes[provider]
    desk.gateway.connect(b.tenant_id, binding.provider_ref, dict(
        peer_connection_ref="contract", codec="opus", sample_rate_hz=48000, ice_state="connected"))

    _late_request_is_rejected(desk, key, session=session)
    assert desk.rows() == {key: "REQUESTED"}
    with desk.transaction(None) as conn:
        assert voice_repository.get_session(conn, **other.local())["status"] == "ACTIVE"
    # 換一把鍵就能轉接，證明上面只因為鍵而被拒。兩次轉接的狀態互不相通。
    fresh = uid()
    assert desk.transfer(fresh, session=session) == (200, fresh)
    assert len(desk.accepted) == 2
    assert desk.evidence(fresh) == NOT_FOUND and desk.evidence(fresh, session_id=session) == (200, "REQUESTED")


def test_same_key_in_parallel_creates_one_attempt(desk):
    key, barrier = uid(), Barrier(2)

    def send(_):
        barrier.wait()
        return desk.transfer(key)

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(send, range(2)), key=str) == [(200, key), CONFLICT]
    assert desk.rows() == {key: "REQUESTED"} and len(desk.accepted) == 1


def test_transfer_key_is_only_visible_in_its_own_scope(desk):
    key = uid()
    assert desk.transfer(key) == (200, key)
    before = desk.written()
    (_, beside, second), (elsewhere, far, _) = desk.others
    for change in (dict(case_id=second), dict(session_id=beside), dict(case_id=second, session_id=beside),
                   dict(thread=elsewhere), dict(thread=elsewhere, session_id=far), dict(case_id=uid()), dict(session_id=uid())):
        assert desk.evidence(key, **change) == NOT_FOUND, change
    for token in ("other", "reader"):
        assert desk.evidence(key, token=token) == (403, "SCOPE_DENIED"), token
    assert desk.evidence(key) == (200, "REQUESTED")
    assert desk.written() == before


def test_contradictory_evidence_stays_unknown(desk):
    key = uid()
    assert desk.transfer(key) == (200, key)
    with desk.transaction(None) as conn:
        contradict(conn, **desk.route.local(), transfer_id=key)
    assert desk.evidence(key) == NOT_FOUND
    _late_request_is_rejected(desk, key)


def test_provider_accepted_but_local_commit_failed(desk):
    """供應商請求在資料庫交易內發出，提交失敗時供應商已受理、本地沒有紀錄。

    重現方式：request_transfer 使用的交易在離開時失敗並回滾。結果必須維持不明，再送也不得造成
    第二次供應商轉接。目前靠 Gateway 拒絕同一通話的第二個未決轉接達成，因此這通電話在供應商端
    結束前都不能再轉接，須先查證供應商結果。
    """
    before = desk.written()

    @contextmanager
    def lost(route):
        with desk.transaction(route) as conn:
            yield conn
            raise psycopg.OperationalError("connection lost before commit")

    desk.gateway.store.transaction = lost
    key = uid()
    unknown = 503, "CHANNEL_UNAVAILABLE"
    assert desk.transfer(key) == unknown
    desk.gateway.store.transaction = desk.transaction
    assert len(desk.accepted) == 1
    assert desk.gateway.boundary.get_session(**desk.route.gateway()).state is SessionState.TRANSFERRING
    for attempt in (key, key, uid()):
        assert desk.evidence(attempt) == NOT_FOUND
        assert desk.transfer(attempt) == unknown
    assert desk.rows() == {} and desk.written() == before
    assert len(desk.accepted) == 1
