"""FV1-INTERACTION-TIMELINE：正式 WSGI、ThreadRuntime、app_role 與 PG。

驗證 services/application/threads.py 新增的兩個唯讀核對動作——lease-evidence
（接線既有 services.conversations.lease_operation_evidence.read_lease_operation_evidence）
與 transfer-evidence（接線既有 services.conversations.transfer_evidence.
read_transfer_attempt_evidence）——是否正確接上正式 HTTP 入口、租戶交易與既有鎖，而不是
重新驗證這兩個唯讀函式本身的核對邏輯（那部分已由 tests/db/full_v1_application/
test_lease_operation_evidence.py 與 tests/db/full_v1_acceptance/test_transfer_attempt_http.py
窮盡覆蓋，本檔不重複）。不修改這兩份既有檔案與 tests/db/full_v1_application/test_thread_http.py。

本檔同時覆蓋 services/execution/engine.py 的 take_over_work()／return_work_to_ai() 新增
expected_thread／expected_attempt／expected_epoch 參數（Codex 十九輪獨審 P0 finding 3）：
用戶端原本查核／送出那次 claim／release 用的 Thread、handoff attempt 與結果 owner_epoch，
必須在 Work 寫入鎖內與目前租約核對一致，不能只核對「目前 owner 剛好是誰」就放行續辦。

Codex 二十輪獨審 finding 2：先前只在 ``lock_case_leases()`` 回傳非空列時核對
expected_thread／expected_attempt／expected_epoch；這個 Case 完全沒有鎖到任何 Thread
租約（回傳空列）時整段核對被跳過，即使呼叫端明確傳入了預期值，也被悄悄當成「沒有
預期值」的既有無租約相容路徑放行。本檔新增測試覆蓋：無租約 Case 傳入預期值必須拒絕
且不改動 Work／Case；未傳預期值（全部省略）維持既有相容行為；以及已存在的「有租約且
三者皆相符才放行」正例。

與既有測試一樣，本機沙箱沒有 psycopg／PostgreSQL，無法在此執行；見
tests/db/conftest.py 與 db/README.md「本機無法執行的部分」，由具 ENG02_ADMIN_DATABASE_URL
的 hosted CI 執行。
"""
import pytest

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

from db.repository import case_repository, db, full_v1, work_repository
from services.application.http import Application, StaticSessionResolver
from services.application.threads import ThreadRuntime
from services.conversations.ownership import apply_thread_event
from services.execution import engine
from services.workbench.errors import LeaseConflictError
from tests.db.full_v1_application.test_thread_http import login
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import ref, stores, uid
from tests.full_v1.application.test_http_entrypoint import call


def _request_thread(conn, x, actor):
    """比照既有 test_lease_operation_evidence.py 的作法：建 AI_ACTIVE 租約並送出
    REQUEST／QUEUE，回到 HUMAN_QUEUED 等待 claim。回傳 (thread_id, request_event)。

    start() 建立的租約從 owner_epoch=1、AI_ACTIVE 開始；REQUEST（expected_epoch=1）
    依 services/conversations/ownership.py:77 的 `owner_epoch=event.expected_epoch+1`
    推進到 2、HUMAN_REQUESTED，QUEUE（expected_epoch=2）再推進到 3、HUMAN_QUEUED——
    呼叫端接著送出的 claim 必須使用 expected_epoch=3，不是 2。"""
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        _, request = start(conn, x)
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
    return request.thread["id"], request


def test_lease_evidence_http_verifies_own_claim_and_return(conn, stores, app_database_url):
    """claim／release 逾時後，用戶端用原本送出那次操作的 event_id／attempt_id／expected_epoch
    查核，必須且只能得到「本次連線 session 已授權的 actor」真正完成的那一筆；用錯 event_id
    不得被目前狀態看起來像誰反推成功；release 一樣可查核。"""
    actor, x, _ = stores
    tenant = x["store"]
    thread, request = _request_thread(conn, x, actor)

    claim_id = uid()
    accepted, connected = ref(x, uid()), ref(x, uid())
    actor_ref = ref(x, actor)
    # expected_epoch=3：_request_thread() 的 REQUEST／QUEUE 已把租約推進到 owner_epoch=3
    # （見 _request_thread() 的說明），claim 送出時用的 expected_epoch 必須是這個值，
    # verified_claim() 核對的 record["expected_epoch"] 也必須與這裡一致。
    proof = dict(thread=request.thread, attempt=request.attempt, actor=actor_ref, expected_epoch=3,
                 accepted=accepted, connected=connected, outcome="CLAIMED")
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
        claims=lambda *_: ("INBOX", accepted, connected, lambda source, key: proof if key == claim_id else None))
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/"

    status, result, _ = call(app, "POST", path + "claim", body={"expected_epoch": 3},
                             headers={"HTTP_IDEMPOTENCY_KEY": claim_id})
    assert status == 200 and result == {"state": "HUMAN_ACTIVE", "owner_epoch": 4}

    def evidence(event_id, kind, expected_epoch):
        return call(app, "POST", path + "lease-evidence", body={
            "event_id": event_id, "kind": kind, "attempt_id": request.attempt["id"], "expected_epoch": expected_epoch})

    status, result, _ = evidence(claim_id, "CLAIM", 3)
    assert status == 200 and result == {"verified": True, "state": "HUMAN_ACTIVE", "resulting_epoch": 4}

    # 用別的（錯的）event_id 查核，不得被「目前狀態已經是 HUMAN_ACTIVE」誤判為本次操作生效。
    status, result, _ = evidence(uid(), "CLAIM", 3)
    assert status == 200 and result == {"verified": False, "state": None, "resulting_epoch": None}

    # 連續以相同參數查核得到完全相同的結果（唯讀，不是每次都重新判定）。
    assert evidence(claim_id, "CLAIM", 3)[1] == {"verified": True, "state": "HUMAN_ACTIVE", "resulting_epoch": 4}

    return_id = uid()
    status, result, _ = call(app, "POST", path + "release", body={"expected_epoch": 4},
                             headers={"HTTP_IDEMPOTENCY_KEY": return_id})
    assert status == 200 and result == {"state": "AI_RESUME_PENDING", "owner_epoch": 5}

    status, result, _ = evidence(return_id, "RETURN", 4)
    assert status == 200 and result == {"verified": True, "state": "AI_RESUME_PENDING", "resulting_epoch": 5}
    # 本人原始 CLAIM 證據在交還後仍保留，不因後續操作被覆蓋或失效。
    status, result, _ = evidence(claim_id, "CLAIM", 3)
    assert status == 200 and result["verified"] is True


def test_lease_evidence_http_rejects_malformed_requests(conn, stores, app_database_url):
    """HTTP 邊界先擋下不合格式的 lease-evidence 請求，不讓這些請求走到會改變交易狀態的
    資料庫呼叫。``attempt_id`` 只傳本地識別值（不是 ``{tenant_id, id}`` 參照）——body 任何
    位置出現 "tenant_id" 鍵都會被 Application._untrusted() 當成偽造受信任上下文而整請求拒收
    （見 services/application/http.py 的 _body()），伺服器端一律用 context.tenant_id 重組內部
    參照，呼叫端無從、也不需要宣告一個不同的 tenant_id。"""
    actor, x, _ = stores
    thread, request = _request_thread(conn, x, actor)
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK")
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/lease-evidence"

    status, result, _ = call(app, "POST", path, body={
        "event_id": uid(), "kind": "RESUME", "attempt_id": request.attempt["id"], "expected_epoch": 2})
    assert status == 400 and result["code"] == "INVALID_REQUEST"

    status, result, _ = call(app, "POST", path, body={"event_id": uid(), "kind": "CLAIM", "expected_epoch": 2})
    assert status == 400 and result["code"] == "INVALID_REQUEST"

    status, result, _ = call(app, "POST", path, body={
        "event_id": uid(), "kind": "CLAIM", "attempt_id": "not-a-uuid", "expected_epoch": 2})
    assert status == 400 and result["code"] == "INVALID_REQUEST"

    status, result, _ = call(app, "POST", path, body={
        "event_id": "not-a-uuid", "kind": "CLAIM", "attempt_id": request.attempt["id"], "expected_epoch": 2})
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
    # expected_epoch=3：見 _request_thread() 的說明，REQUEST／QUEUE 已把租約推進到 3。
    proof = dict(thread=request.thread, attempt=request.attempt, actor=actor_ref, expected_epoch=3,
                 accepted=accepted, connected=connected, outcome="CLAIMED")
    runtime = ThreadRuntime(lambda: db.connect(app_database_url), lambda *_: True, "MOCK",
        claims=lambda *_: ("INBOX", accepted, connected, lambda source, key: proof if key == claim_id else None))
    app = Application(sessions=StaticSessionResolver({"merchant": login(x, actor)}), workbench=None, threads=runtime)
    path = f"/v1/threads/{thread}/"
    status, result, _ = call(app, "POST", path + "claim", body={"expected_epoch": 3},
                             headers={"HTTP_IDEMPOTENCY_KEY": claim_id})
    assert status == 200 and result["owner_epoch"] == 4

    return_id = uid()
    start_gate = Barrier(5)

    def read_claim_evidence(_):
        start_gate.wait(timeout=10)
        return call(app, "POST", path + "lease-evidence", body={
            "event_id": claim_id, "kind": "CLAIM", "attempt_id": request.attempt["id"], "expected_epoch": 3})[:2]

    def send_release():
        start_gate.wait(timeout=10)
        return call(app, "POST", path + "release", body={"expected_epoch": 4},
                    headers={"HTTP_IDEMPOTENCY_KEY": return_id})[:2]

    with ThreadPoolExecutor(5) as workers:
        release_future = workers.submit(send_release)
        read_futures = [workers.submit(read_claim_evidence, i) for i in range(4)]
        release_result = release_future.result(timeout=10)
        read_results = [f.result(timeout=10) for f in read_futures]

    assert release_result == (200, {"state": "AI_RESUME_PENDING", "owner_epoch": 5})
    # 不論實際執行順序為何，claim 本身的既有證據不受並發 release 影響，四次並發查核結果一致。
    expected_claim_evidence = (200, {"verified": True, "state": "HUMAN_ACTIVE", "resulting_epoch": 4})
    assert all(r == expected_claim_evidence for r in read_results)

    status, result, _ = call(app, "POST", path + "lease-evidence", body={
        "event_id": return_id, "kind": "RETURN", "attempt_id": request.attempt["id"], "expected_epoch": 4})
    assert status == 200 and result == {"verified": True, "state": "AI_RESUME_PENDING", "resulting_epoch": 5}


def test_transfer_evidence_http_uses_attempt_id_not_remote_transfer_id(conn, stores, app_database_url):
    """"transfer" 動作回應裡的 transfer_id 是 provider 端遠端編號
    （connectors.voice_gateway 配發），跟 voice_transfer 本地主鍵不是同一個識別空間；
    transfer-evidence 查核用的是 attempt_id，也就是送出轉接時的 Idempotency-Key。用遠端 transfer_id 誤當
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

    key = uid()
    status, result, _ = call(app, "POST", path + "transfer", body={"session_id": sid},
                             headers={"HTTP_IDEMPOTENCY_KEY": key})
    assert status == 200 and result["state"] == "REQUESTED"
    remote, local = result["transfer_id"], result["attempt_id"]
    assert local == key
    assert remote != local, "provider 端遠端編號與本地值必須是不同的識別空間，不能互換使用"

    def transfer_evidence(attempt_id):
        return call(app, "POST", path + "transfer-evidence",
                    body={"case_id": x["case"], "session_id": sid, "attempt_id": attempt_id})

    # 用遠端 transfer_id 誤當 attempt_id 查核：connectors/voice_gateway/boundary.py:2354
    # 的遠端編號是 "tr_" 前綴格式，不是 threads.dispatch() 要求的標準 UUID——HTTP 邊界
    # 直接以格式不符擋下，不會走到「查無此筆」的資料庫查核。
    status, result, _ = transfer_evidence(remote)
    assert status == 400 and result["code"] == "INVALID_REQUEST"

    # 合法但未知的 UUID（格式通過，單純查無此筆）：不得誤判成任何已知狀態。
    status, result, _ = transfer_evidence(uid())
    assert status == 200 and result == {"status": None, "connected": False, "connected_at": None}

    status, result, _ = transfer_evidence(local)
    assert status == 200 and result == {"status": "REQUESTED", "connected": False, "connected_at": None}

    gateway.transfer_result(tenant, binding.provider_ref, remote, TransferState.RINGING)
    status, result, _ = transfer_evidence(local)
    assert status == 200 and result == {"status": "RINGING", "connected": False, "connected_at": None}

    gateway.transfer_result(tenant, binding.provider_ref, remote, TransferState.CANCELLED)
    status, result, _ = transfer_evidence(local)
    assert status == 200 and result == {"status": "FAILED", "connected": False, "connected_at": None}


def test_take_over_and_return_to_ai_require_matching_original_lease(conn, stores, app_database_url):
    """engine.take_over_work()／return_work_to_ai() 的 expected_thread／expected_attempt／
    expected_epoch：只核對「目前 owner 剛好是同一個 actor」不足以證明這是呼叫端原本那次
    查核／送出所對應的轉移——同一個 actor 之後可能已經用別的 attempt 重新接手了同一個
    Case。三者任一回報值與目前鎖到的租約不符，都必須拒絕（即使目前 owner 確實是同一個
    actor），不得只靠「目前狀態看起來像誰」反推成功；全部一致才放行，且放行後的續辦
    （同一個 actor 的合法操作）必須正常完成。"""
    actor, x, _ = stores
    tenant = x["store"]
    thread, request = _request_thread(conn, x, actor)

    claim_id = uid()
    accepted, connected = ref(x, uid()), ref(x, uid())
    actor_ref = ref(x, actor)
    new_owner = dict(actor_kind="EMPLOYEE", actor_id=actor)
    now = "2026-12-22T00:00:00+00:00"

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        # _request_thread() 已把租約推進到 owner_epoch=3、HUMAN_QUEUED（見其說明）；
        # CLAIM（expected_epoch=3）推進到 4、HUMAN_ACTIVE。
        claim_event = replace(request, kind="CLAIM", event_id=claim_id, expected_epoch=3, actor=actor_ref,
                               source="INBOX", accepted_evidence=accepted, connected_evidence=connected)
        proof = dict(thread=request.thread, attempt=request.attempt, actor=actor_ref, expected_epoch=3,
                     accepted=accepted, connected=connected, outcome="CLAIMED")
        assert apply_thread_event(conn, claim_event, read_evidence=lambda *_: proof)["state"] == "HUMAN_ACTIVE"

        # 錯的 expected_epoch（目前租約是 4，不是 3）：即使目前 owner 剛好是同一個 actor，
        # 也必須拒絕。
        with pytest.raises(LeaseConflictError):
            engine.take_over_work(conn, tenant_id=tenant, case_id=x["case"], work_id=x["work"],
                new_owner=new_owner, reason="inbox", now=now,
                expected_thread=request.thread, expected_attempt=request.attempt, expected_epoch=3)
        # 錯的 expected_attempt（換一個不相干的 attempt）同樣必須拒絕。
        with pytest.raises(LeaseConflictError):
            engine.take_over_work(conn, tenant_id=tenant, case_id=x["case"], work_id=x["work"],
                new_owner=new_owner, reason="inbox", now=now,
                expected_thread=request.thread, expected_attempt=ref(x, uid()), expected_epoch=4)
        # 錯的 expected_thread（換一個不相干的 Thread）同樣必須拒絕。
        with pytest.raises(LeaseConflictError):
            engine.take_over_work(conn, tenant_id=tenant, case_id=x["case"], work_id=x["work"],
                new_owner=new_owner, reason="inbox", now=now,
                expected_thread=ref(x, uid()), expected_attempt=request.attempt, expected_epoch=4)
        # 省略 expected_lease（全部 None）維持既有呼叫端既有行為，不強制要求查核。
        # 三者皆正確才放行——這是合法的同一個 actor 續辦，必須正常完成。
        taken = engine.take_over_work(conn, tenant_id=tenant, case_id=x["case"], work_id=x["work"],
            new_owner=new_owner, reason="inbox", now=now,
            expected_thread=request.thread, expected_attempt=request.attempt, expected_epoch=4)
        assert taken["owner_revision"] == 1

        # RETURN（expected_epoch=4）推進到 5、AI_RESUME_PENDING；handoff_attempt 全程不變
        # （REQUEST 設定後，CLAIM／RETURN 都不會改寫它，見 services/conversations/
        # ownership.py 的 transition_lease()）。
        return_event = replace(claim_event, kind="RETURN", event_id=uid(), expected_epoch=4, actor=actor_ref)
        assert apply_thread_event(conn, return_event)["state"] == "AI_RESUME_PENDING"

    ai_owner = dict(actor_kind="AI_AGENT", actor_id=uid())
    # 錯的 expected_epoch（目前租約是 5，不是 3）：同一道理，交還重讀也必須拒絕。
    with pytest.raises(LeaseConflictError):
        engine.return_work_to_ai(lambda: db.connect(app_database_url), tenant_id=tenant, case_id=x["case"],
            work_id=x["work"], ai_owner=ai_owner, source_reader=lambda: {}, ai_proposal={}, now=now,
            actor_id=actor, expected_thread=request.thread, expected_attempt=request.attempt, expected_epoch=3)

    # 全部正確才放行——同一個 actor 的合法交還必須正常完成。source_reader 必須回報非空
    # 內容（engine.py 的 `if not human_current: raise ValueError("source read required")`），
    # 比照既有 tests/db/full_v1_execution/test_thread_lease.py 的既有慣例。
    result = engine.return_work_to_ai(lambda: db.connect(app_database_url), tenant_id=tenant, case_id=x["case"],
        work_id=x["work"], ai_owner=ai_owner, source_reader=lambda: {"price": 100}, ai_proposal={"price": 100},
        now=now, actor_id=actor, expected_thread=request.thread, expected_attempt=request.attempt, expected_epoch=5)
    assert result["owner_revision"] == 2


def test_take_over_and_return_to_ai_without_any_thread_lease(conn, stores, app_database_url):
    """Codex 二十輪獨審 finding 2：``lock_case_leases()`` 對完全沒有連結任何 Thread 的
    Case 固定回傳空列——這是既有、合法的純 Work 流程（見 tests/db/full_v1_execution/
    test_takeover_return_and_concurrency.py 既有的無租約 take-over），不是錯誤。但呼叫端
    若仍然明確回報了 expected_thread／expected_attempt／expected_epoch（代表呼叫端自己
    原本查核／送出那次 claim／release 時認定這個 Case 確實有租約），伺服器卻查無任何
    租約列可核對——這個預期與目前狀態本身就矛盾，必須拒絕，不能因為沒有租約列可比對
    就悄悄降級成「沒有預期值」的既有無租約相容路徑而放行；拒絕時不得變動 Work 或
    Case。未傳 expected_lease（全部省略，皆 ``None``）則完全不受影響，維持既有相容
    行為正常完成。"""
    actor, x, _ = stores
    tenant = x["store"]
    new_owner = dict(actor_kind="EMPLOYEE", actor_id=actor)
    now = "2026-12-22T00:00:00+00:00"
    bogus_thread, bogus_attempt = ref(x, uid()), ref(x, uid())

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        before_case = case_repository.get_case(conn, tenant_id=tenant, case_id=x["case"])
        before_work = work_repository.get_work(conn, tenant_id=tenant, work_id=x["work"])

        with pytest.raises(LeaseConflictError):
            engine.take_over_work(conn, tenant_id=tenant, case_id=x["case"], work_id=x["work"],
                new_owner=new_owner, reason="inbox", now=now,
                expected_thread=bogus_thread, expected_attempt=bogus_attempt, expected_epoch=1)
        # 只傳 expected_epoch（其餘省略）同樣必須拒絕——不是只有三者同時給出才核對。
        with pytest.raises(LeaseConflictError):
            engine.take_over_work(conn, tenant_id=tenant, case_id=x["case"], work_id=x["work"],
                new_owner=new_owner, reason="inbox", now=now, expected_epoch=1)

        # 拒絕時不得變動 Work 或 Case——沒有走到任何寫入分支。
        assert case_repository.get_case(conn, tenant_id=tenant, case_id=x["case"]) == before_case
        assert work_repository.get_work(conn, tenant_id=tenant, work_id=x["work"]) == before_work

        # 未傳 expected_lease：既有無租約相容路徑維持不變，正常完成接手與交還。
        taken = engine.take_over_work(conn, tenant_id=tenant, case_id=x["case"], work_id=x["work"],
            new_owner=new_owner, reason="inbox", now=now)
        assert taken["owner_revision"] == 1

    with pytest.raises(LeaseConflictError):
        engine.return_work_to_ai(lambda: db.connect(app_database_url), tenant_id=tenant, case_id=x["case"],
            work_id=x["work"], ai_owner=dict(actor_kind="AI_AGENT", actor_id=uid()),
            source_reader=lambda: {"price": 100}, ai_proposal={"price": 100}, now=now, actor_id=actor,
            expected_thread=bogus_thread, expected_attempt=bogus_attempt, expected_epoch=1)

    result = engine.return_work_to_ai(lambda: db.connect(app_database_url), tenant_id=tenant, case_id=x["case"],
        work_id=x["work"], ai_owner=dict(actor_kind="AI_AGENT", actor_id=uid()),
        source_reader=lambda: {"price": 100}, ai_proposal={"price": 100}, now=now, actor_id=actor)
    assert result["owner_revision"] == 2
