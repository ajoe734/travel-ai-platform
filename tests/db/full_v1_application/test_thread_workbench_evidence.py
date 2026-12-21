"""FV1-INTERACTION-TIMELINE：正式 WSGI、ThreadRuntime、app_role 與 PG。

驗證 services/application/threads.py 新增的兩個唯讀核對動作——lease-evidence
（接線既有 services.conversations.lease_operation_evidence.read_lease_operation_evidence）
與 transfer-evidence（接線既有 services.conversations.transfer_evidence.
read_transfer_attempt_evidence）——是否正確接上正式 HTTP 入口、租戶交易與既有鎖，而不是
重新驗證這兩個唯讀函式本身的核對邏輯（那部分已由 tests/db/full_v1_application/
test_lease_operation_evidence.py 與 tests/db/full_v1_acceptance/test_transfer_attempt_http.py
窮盡覆蓋，本檔不重複）。不修改這兩份既有檔案與 tests/db/full_v1_application/test_thread_http.py。

與既有測試一樣，本機沙箱沒有 psycopg／PostgreSQL，無法在此執行；見
tests/db/conftest.py 與 db/README.md「本機無法執行的部分」，由具 ENG02_ADMIN_DATABASE_URL
的 hosted CI 執行。
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

from db.repository import db, full_v1
from services.application.http import Application, StaticSessionResolver
from services.application.threads import ThreadRuntime
from services.conversations.ownership import apply_thread_event
from tests.db.full_v1_application.test_thread_http import login
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import ref, uid
from tests.full_v1.application.test_http_entrypoint import call


def _request_thread(conn, x, actor):
    """比照既有 test_lease_operation_evidence.py 的作法：建 AI_ACTIVE 租約並送出
    REQUEST／QUEUE，回到 HUMAN_QUEUED 等待 claim。回傳 (thread_id, request_event)。"""
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        _, request = start(conn, x)
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
    return request.thread["id"], request


def test_lease_evidence_http_verifies_own_claim_and_return(conn, stores, app_database_url):
    """claim／release 逾時後，用戶端用原本送出那次操作的 event_id／attempt／expected_epoch
    查核，必須且只能得到「本次連線 session 已授權的 actor」真正完成的那一筆；用錯 event_id
    不得被目前狀態看起來像誰反推成功；release 一樣可查核。"""
    actor, x, _ = stores
    tenant = x["store"]
    thread, request = _request_thread(conn, x, actor)

    claim_id = uid()
    accepted, connected = ref(x, uid()), ref(x, uid())
    actor_ref = ref(x, actor)
    proof = dict(thread=request.thread, attempt=request.attempt, actor=actor_ref, expected_epoch=3,
                 accepted=accepted, connected=connected, outcome="CLAIMED")
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
        claims=lambda *_: ("INBOX", accepted, connected, lambda source, key: proof if key == claim_id else None))
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/"

    status, result, _ = call(app, "POST", path + "claim", body={"expected_epoch": 2},
                             headers={"HTTP_IDEMPOTENCY_KEY": claim_id})
    assert status == 200 and result == {"state": "HUMAN_ACTIVE", "owner_epoch": 3}

    def evidence(event_id, kind, expected_epoch):
        return call(app, "POST", path + "lease-evidence", body={
            "event_id": event_id, "kind": kind, "attempt": request.attempt, "expected_epoch": expected_epoch})

    status, result, _ = evidence(claim_id, "CLAIM", 2)
    assert status == 200 and result == {"verified": True, "state": "HUMAN_ACTIVE", "resulting_epoch": 3}

    # 用別的（錯的）event_id 查核，不得被「目前狀態已經是 HUMAN_ACTIVE」誤判為本次操作生效。
    status, result, _ = evidence(uid(), "CLAIM", 2)
    assert status == 200 and result == {"verified": False, "state": None, "resulting_epoch": None}

    # 連續以相同參數查核得到完全相同的結果（唯讀，不是每次都重新判定）。
    assert evidence(claim_id, "CLAIM", 2)[1] == {"verified": True, "state": "HUMAN_ACTIVE", "resulting_epoch": 3}

    return_id = uid()
    status, result, _ = call(app, "POST", path + "release", body={"expected_epoch": 3},
                             headers={"HTTP_IDEMPOTENCY_KEY": return_id})
    assert status == 200 and result == {"state": "AI_RESUME_PENDING", "owner_epoch": 4}

    status, result, _ = evidence(return_id, "RETURN", 3)
    assert status == 200 and result == {"verified": True, "state": "AI_RESUME_PENDING", "resulting_epoch": 4}
    # 本人原始 CLAIM 證據在交還後仍保留，不因後續操作被覆蓋或失效。
    status, result, _ = evidence(claim_id, "CLAIM", 2)
    assert status == 200 and result["verified"] is True


def test_lease_evidence_http_rejects_malformed_requests(conn, stores, app_database_url):
    """HTTP 邊界先擋下不合格式的 lease-evidence 請求，不讓這些請求走到會改變交易狀態的
    資料庫呼叫；跨租戶的 attempt 參照一律視為格式不符（attempt.tenant_id 必須等於呼叫端
    自己的 context.tenant_id）。"""
    actor, x, other = stores
    thread, request = _request_thread(conn, x, actor)
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK")
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/lease-evidence"

    status, result, _ = call(app, "POST", path, body={
        "event_id": uid(), "kind": "RESUME", "attempt": request.attempt, "expected_epoch": 2})
    assert status == 400 and result["code"] == "INVALID_REQUEST"

    status, result, _ = call(app, "POST", path, body={"event_id": uid(), "kind": "CLAIM", "expected_epoch": 2})
    assert status == 400 and result["code"] == "INVALID_REQUEST"

    status, result, _ = call(app, "POST", path, body={
        "event_id": uid(), "kind": "CLAIM", "attempt": ref(other, uid()), "expected_epoch": 2})
    assert status == 400 and result["code"] == "INVALID_REQUEST"

    status, result, _ = call(app, "POST", path, body={
        "event_id": "not-a-uuid", "kind": "CLAIM", "attempt": request.attempt, "expected_epoch": 2})
    assert status == 400 and result["code"] == "INVALID_REQUEST"


def test_lease_evidence_concurrent_reads_serialize_with_a_write(conn, stores, app_database_url):
    """lease-evidence 與既有 claim／release 共用同一把 Thread 交易鎖
    （db.repository.conversation_repository.lock_thread 的 advisory lock，經
    ownership.locked_lease 於 workbench() 開頭無條件取得）。並發對同一個 Thread 查核
    不得與並發的 release 互相破壞彼此的交易或讀到交錯的中間狀態——claim 的證據是
    append-only 的 outbox 事件，不論並發的 release 有沒有先完成，claim 本身的查核結果
    都必須保持一致。"""
    actor, x, _ = stores
    tenant = x["store"]
    thread, request = _request_thread(conn, x, actor)

    claim_id = uid()
    accepted, connected = ref(x, uid()), ref(x, uid())
    actor_ref = ref(x, actor)
    proof = dict(thread=request.thread, attempt=request.attempt, actor=actor_ref, expected_epoch=3,
                 accepted=accepted, connected=connected, outcome="CLAIMED")
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
        claims=lambda *_: ("INBOX", accepted, connected, lambda source, key: proof if key == claim_id else None))
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/"
    status, result, _ = call(app, "POST", path + "claim", body={"expected_epoch": 2},
                             headers={"HTTP_IDEMPOTENCY_KEY": claim_id})
    assert status == 200 and result["owner_epoch"] == 3

    return_id = uid()
    start_gate = Barrier(5)

    def read_claim_evidence(_):
        start_gate.wait(timeout=10)
        return call(app, "POST", path + "lease-evidence", body={
            "event_id": claim_id, "kind": "CLAIM", "attempt": request.attempt, "expected_epoch": 2})[:2]

    def send_release():
        start_gate.wait(timeout=10)
        return call(app, "POST", path + "release", body={"expected_epoch": 3},
                    headers={"HTTP_IDEMPOTENCY_KEY": return_id})[:2]

    with ThreadPoolExecutor(5) as workers:
        release_future = workers.submit(send_release)
        read_futures = [workers.submit(read_claim_evidence, i) for i in range(4)]
        release_result = release_future.result(timeout=10)
        read_results = [f.result(timeout=10) for f in read_futures]

    assert release_result == (200, {"state": "AI_RESUME_PENDING", "owner_epoch": 4})
    # 不論實際執行順序為何，claim 本身的既有證據不受並發 release 影響，四次並發查核結果一致。
    expected_claim_evidence = (200, {"verified": True, "state": "HUMAN_ACTIVE", "resulting_epoch": 3})
    assert all(r == expected_claim_evidence for r in read_results)

    status, result, _ = call(app, "POST", path + "lease-evidence", body={
        "event_id": return_id, "kind": "RETURN", "attempt": request.attempt, "expected_epoch": 3})
    assert status == 200 and result == {"verified": True, "state": "AI_RESUME_PENDING", "resulting_epoch": 4}


def test_transfer_evidence_http_uses_attempt_id_not_remote_transfer_id(conn, stores, app_database_url):
    """"transfer" 動作回應裡的 transfer_id 是 provider 端遠端編號
    （connectors.voice_gateway 配發），跟 voice_transfer 本地主鍵不是同一個識別空間；
    transfer-evidence 查核用的是新增的 attempt_id（本地值）。用遠端 transfer_id 誤當
    attempt_id 查核，一律查無此筆（不得誤判成任何已知狀態）；用正確的 attempt_id 查核則
    能看到伺服器端逐次更新的轉接狀態（REQUESTED → RINGING → FAILED）。"""
    from connectors.voice_gateway.types import TransferState
    from db.repository import conversation_repository
    from services.voice.gateway import VoiceRoute
    from services.voice.gateway_store import GatewayStore
    from services.voice.service import VoiceService
    from services.voice.thread_binding import TrustedVoiceBinding
    from tests.db.full_v1_schema.test_thread import END, inbound
    from tests.db.full_v1_schema.test_thread import grant as grant_identity

    actor, x, _ = stores
    tenant, thread, subject = x["store"], uid(), uid()
    binding = TrustedVoiceBinding(tenant, thread, uid(), uid(), uid(), x["case"], uid())
    voice = VoiceService(transfer_destinations={"desk"})

    def transaction(_):
        return full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor)

    with transaction(None):
        conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,'VOICE')", (tenant, binding.account_id, uid()))
        session = voice.create_thread_bound_session(conn, binding=binding, transport="WEBRTC",
            provider_session_ref=binding.provider_ref, recording_policy={"recording": False},
            recording_notice_given=False)
        sid = session["id"]
        link = grant_identity(conn, x, sid, binding.conversation_id, subject)
        from connectors.voice_gateway.types import TransportKind, VerificationTier

        route = VoiceRoute(binding, sid, subject, link["identity_grant"]["id"], 1, 1,
                           TransportKind.WEBRTC, VerificationTier.CONTRACT_UNIT)
        voice.start_session(conn, **route.local())
        assert conversation_repository.append_event(conn, thread_id=thread, account_id=binding.account_id,
            expected_revision=0, event=inbound(x, sid, 1)) == "CREATED"

    from tests.db.full_v1_voice.test_travel_gateway_pg import connected
    gateway = connected(GatewayStore(voice=voice, transaction=transaction, agent_options=None, segment=None), route)
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
                            voice=lambda *_: (gateway, "desk"))
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/"

    status, result, _ = call(app, "POST", path + "transfer", body={"session_id": sid})
    assert status == 200 and result["state"] == "REQUESTED"
    remote, local = result["transfer_id"], result["attempt_id"]
    assert remote != local, "provider 端遠端編號與本地值必須是不同的識別空間，不能互換使用"

    def transfer_evidence(attempt_id):
        return call(app, "POST", path + "transfer-evidence",
                    body={"case_id": x["case"], "session_id": sid, "attempt_id": attempt_id})

    # 用遠端 transfer_id 誤當 attempt_id 查核：查無此筆，不得誤判成任何已知狀態。
    status, result, _ = transfer_evidence(remote)
    assert status == 200 and result == {"status": None, "connected": False, "connected_at": None}

    status, result, _ = transfer_evidence(local)
    assert status == 200 and result == {"status": "REQUESTED", "connected": False, "connected_at": None}

    gateway.transfer_result(tenant, binding.provider_ref, remote, TransferState.RINGING)
    status, result, _ = transfer_evidence(local)
    assert status == 200 and result == {"status": "RINGING", "connected": False, "connected_at": None}

    gateway.transfer_result(tenant, binding.provider_ref, remote, TransferState.CANCELLED)
    status, result, _ = transfer_evidence(local)
    assert status == 200 and result == {"status": "FAILED", "connected": False, "connected_at": None}
