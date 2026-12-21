"""正式 schema／app_role。以 ownership.apply_thread_event 實際寫入後，核對
lease_operation_evidence.read_lease_operation_evidence 的唯讀查核結果。"""
import json
from dataclasses import replace

import psycopg
import pytest

from db.repository import full_v1
from services.conversations.lease_operation_evidence import read_lease_operation_evidence
from services.conversations.ownership import apply_thread_event
from tests.db.full_v1_execution.test_thread_lease import start
from tests.db.full_v1_schema.test_thread import ref, stores, uid


def _enroll(admin_database_url, tenant, actor_id, login_role):
    """``stores`` fixture只 enroll 固定 actor；補發隨機 actor 的 store_membership，
    比照 tests/db/full_v1_application/test_thread_http.py 既有作法，不重跑
    db.seeds.full_v1.enroll（其 operating_organization／tenant 初始化只容許執行一次）。"""
    with psycopg.connect(admin_database_url) as admin:
        admin.execute("INSERT INTO store_membership (tenant_id, actor_id, login_role) VALUES (%s,%s,%s)",
                      (tenant, actor_id, login_role))


def _claim_event(request, *, event_id, expected_epoch, actor_ref, source="INBOX"):
    tenant = actor_ref["tenant_id"]
    accepted, connected = {"tenant_id": tenant, "id": uid()}, {"tenant_id": tenant, "id": uid()}
    event = replace(request, kind="CLAIM", event_id=event_id, expected_epoch=expected_epoch,
                    actor=actor_ref, source=source, accepted_evidence=accepted, connected_evidence=connected)
    proof = dict(thread=event.thread, attempt=event.attempt, actor=event.actor, expected_epoch=expected_epoch,
                accepted=accepted, connected=connected, outcome="CLAIMED" if source == "INBOX" else "BRIDGED")
    return event, proof


def _return_event(request, *, event_id, expected_epoch, actor_ref):
    return replace(request, kind="RETURN", event_id=event_id, expected_epoch=expected_epoch, actor=actor_ref)


def _counts(conn, tenant, thread):
    outbox = conn.execute(
        "SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s", (tenant, thread)).fetchone()[0]
    lease = conn.execute(
        "SELECT count(*) FROM reply_lease WHERE tenant_id=%s AND thread_id=%s", (tenant, thread)).fetchone()[0]
    return outbox, lease


def test_self_claim_and_return_evidence_verifies(conn, stores):
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _, request = start(conn, x)
        thread = request.thread["id"]
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))

        claim_id, actor_ref = uid(), ref(x, actor)
        event, proof = _claim_event(request, event_id=claim_id, expected_epoch=3, actor_ref=actor_ref)
        assert apply_thread_event(conn, event, read_evidence=lambda *_: proof)["state"] == "HUMAN_ACTIVE"

        before = _counts(conn, tenant, thread)
        evidence = read_lease_operation_evidence(conn, tenant_id=tenant, thread_id=thread, event_id=claim_id,
                                                  kind="CLAIM", attempt=request.attempt, expected_epoch=3)
        # 連續以相同參數查核得到完全相同的結果，查核本身不產生新操作或外部副作用。
        assert evidence == read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=claim_id,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3)
        assert evidence.verified and evidence.actor == actor_ref and evidence.state == "HUMAN_ACTIVE"
        assert evidence.resulting_epoch == 4
        assert _counts(conn, tenant, thread) == before

        return_id = uid()
        return_event = _return_event(request, event_id=return_id, expected_epoch=4, actor_ref=actor_ref)
        assert apply_thread_event(conn, return_event)["state"] == "AI_RESUME_PENDING"
        return_evidence = read_lease_operation_evidence(conn, tenant_id=tenant, thread_id=thread, event_id=return_id,
                                                         kind="RETURN", attempt=request.attempt, expected_epoch=4)
        assert return_evidence.verified and return_evidence.state == "AI_RESUME_PENDING"
        assert return_evidence.resulting_epoch == 5
        # 本人原始 CLAIM 證據在交還後仍保留，不因後續操作被覆蓋或失效。
        assert read_lease_operation_evidence(conn, tenant_id=tenant, thread_id=thread, event_id=claim_id,
                                             kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified


def test_other_actor_takeover_is_never_mistaken_for_self(conn, stores, admin_database_url):
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _, request = start(conn, x)
        thread = request.thread["id"]
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
        login_role = conn.execute("SELECT session_user").fetchone()[0]

    # 他人 B 合法接管；B 須先取得該據點的 store_membership 才能開交易。
    actor_b, claim_id_b = uid(), uid()
    _enroll(admin_database_url, tenant, actor_b, login_role)

    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor_b):
        actor_ref_b = ref(x, actor_b)
        event, proof = _claim_event(request, event_id=claim_id_b, expected_epoch=3, actor_ref=actor_ref_b)
        assert apply_thread_event(conn, event, read_evidence=lambda *_: proof)["state"] == "HUMAN_ACTIVE"
        evidence_b = read_lease_operation_evidence(conn, tenant_id=tenant, thread_id=thread, event_id=claim_id_b,
                                                    kind="CLAIM", attempt=request.attempt, expected_epoch=3)
        assert evidence_b.verified and evidence_b.actor == actor_ref_b

    # B 持有時（HUMAN_ACTIVE，尚未交還）：A 嘗試 CLAIM 當場即被拒絕，從未產生
    # 任何 Thread.LeaseEvent；A 連查 B 的真實鍵與自己這次失敗操作的鍵，兩者
    # 都須拒絕（查核不會因為「目前狀態是 HUMAN_ACTIVE」就誤判為本人成功），
    # 且查核前後的 outbox／reply_lease 筆數不變。
    failed_claim_id_a = uid()
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        event, proof = _claim_event(request, event_id=failed_claim_id_a, expected_epoch=3,
                                    actor_ref=ref(x, actor), source="PBX")
        with pytest.raises(ValueError):
            apply_thread_event(conn, event, read_evidence=lambda *_: proof)

        before = _counts(conn, tenant, thread)
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=claim_id_b,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is False
        for _ in range(2):
            evidence_a = read_lease_operation_evidence(
                conn, tenant_id=tenant, thread_id=thread, event_id=failed_claim_id_a,
                kind="CLAIM", attempt=request.attempt, expected_epoch=3)
            assert evidence_a.verified is False
        assert _counts(conn, tenant, thread) == before

    # B 交還：B 本人的 RETURN 真實鍵驗證成功；先前的 CLAIM 證據仍保留已驗證。
    return_id_b = uid()
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor_b):
        return_event = _return_event(request, event_id=return_id_b, expected_epoch=4, actor_ref=ref(x, actor_b))
        assert apply_thread_event(conn, return_event)["state"] == "AI_RESUME_PENDING"
        return_evidence_b = read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=return_id_b,
            kind="RETURN", attempt=request.attempt, expected_epoch=4)
        assert return_evidence_b.verified and return_evidence_b.state == "AI_RESUME_PENDING"
        # 連續 B：交還後，B 先前的 CLAIM 證據仍維持已驗證，不受之後操作影響。
        assert read_lease_operation_evidence(conn, tenant_id=tenant, thread_id=thread, event_id=claim_id_b,
                                             kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified

    # B 交還後：A 查 B 的 RETURN 真實鍵同樣須拒絕，查核前後筆數不變。
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        before = _counts(conn, tenant, thread)
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=return_id_b,
            kind="RETURN", attempt=request.attempt, expected_epoch=4).verified is False
        assert _counts(conn, tenant, thread) == before


def test_wrong_key_tenant_and_thread_are_rejected(conn, stores):
    actor, x, other = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _, request = start(conn, x)
        thread = request.thread["id"]
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
        claim_id = uid()
        event, proof = _claim_event(request, event_id=claim_id, expected_epoch=3, actor_ref=ref(x, actor))
        apply_thread_event(conn, event, read_evidence=lambda *_: proof)

        # 錯鍵：原操作鍵不存在。
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=uid(),
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is False

        # 錯 Thread：鍵存在，但指到另一個 Thread。
        _, other_request = start(conn, x)
        other_thread = other_request.thread["id"]
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=other_thread, event_id=claim_id,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is False

        # 錯租戶：tenant_id 與目前 session 已釘選的 app.tenant_id 不符，直接拒絕查核。
        with pytest.raises(ValueError, match="tenant"):
            read_lease_operation_evidence(
                conn, tenant_id=other["store"], thread_id=thread, event_id=claim_id,
                kind="CLAIM", attempt=request.attempt, expected_epoch=3)


def test_expired_epoch_is_rejected(conn, stores):
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _, request = start(conn, x)
        thread = request.thread["id"]
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
        claim_id = uid()
        event, proof = _claim_event(request, event_id=claim_id, expected_epoch=3, actor_ref=ref(x, actor))
        apply_thread_event(conn, event, read_evidence=lambda *_: proof)

        for stale_epoch in (1, 2, 4):
            assert read_lease_operation_evidence(
                conn, tenant_id=tenant, thread_id=thread, event_id=claim_id,
                kind="CLAIM", attempt=request.attempt, expected_epoch=stale_epoch).verified is False
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=claim_id,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is True


def test_duplicate_event_id_is_rejected(conn, stores):
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _, request = start(conn, x)
        thread = request.thread["id"]
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
        claim_id = uid()
        event, proof = _claim_event(request, event_id=claim_id, expected_epoch=3, actor_ref=ref(x, actor))
        assert apply_thread_event(conn, event, read_evidence=lambda *_: proof)["state"] == "HUMAN_ACTIVE"

        # 正式寫入路徑以同一 Thread 的交易鎖防止重播；這裡直接插入一筆
        # payload->>'event_id' 相同的衝突列，模擬資料矛盾，核對查核端的防禦。
        next_seq = conn.execute(
            "SELECT max(sequence)+1 FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s",
            (tenant, thread)).fetchone()[0]
        conn.execute(
            """INSERT INTO outbox_event (tenant_id,id,aggregate_type,aggregate_id,sequence,event_type,
                   schema_version,payload,occurred_at)
               SELECT tenant_id,gen_random_uuid(),aggregate_type,aggregate_id,%s,event_type,schema_version,
                      payload,occurred_at
               FROM outbox_event
               WHERE tenant_id=%s AND aggregate_id=%s AND event_type='Thread.LeaseEvent'
                 AND payload ->> 'event_id' = %s""",
            (next_seq, tenant, thread, claim_id))

        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=claim_id,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is False


def _insert_outbox_event(conn, *, tenant, thread, payload):
    """以合法 INSERT（不 UPDATE 既有不可變列）安插一筆獨立操作鍵的 outbox 事件，
    供下列測試安排矛盾或偽造資料；不經過 ownership.apply_thread_event，
    不代表任何已授權的真實操作。"""
    conn.execute(
        """INSERT INTO outbox_event (tenant_id, id, aggregate_type, aggregate_id, sequence,
               event_type, schema_version, payload, occurred_at)
           SELECT %s, gen_random_uuid(), 'Thread', %s, COALESCE(max(sequence), 0) + 1,
                  'Thread.LeaseEvent', '1.1', %s::jsonb, clock_timestamp()
           FROM outbox_event WHERE tenant_id = %s AND aggregate_id = %s""",
        (tenant, thread, json.dumps(payload), tenant, thread))


def _single_claim_history(conn, x, *, tenant, actor):
    """比照 L406-417：每次呼叫都用 ``start`` 開一個全新、獨立的 Thread，
    僅安排一個 CLAIM 鍵的歷史（HUMAN_QUEUED(3) → HUMAN_ACTIVE(4)，直接
    INSERT reply_lease，不經過 apply_thread_event 的 CLAIM 分支），不與
    任何其他鍵共用 thread 或 resulting_epoch，核對 payload 與這筆歷史是否
    一致時才不會被「衝突 resulting_epoch」規則提前擋下、遮蔽真正要測的
    欄位比對邏輯。回傳 thread、claim_request 與這筆歷史實際使用的
    accepted／connected 證據。"""
    _, claim_request = start(conn, x)
    thread = claim_request.thread["id"]
    apply_thread_event(conn, claim_request)
    apply_thread_event(conn, replace(claim_request, kind="QUEUE", expected_epoch=2, event_id=uid()))
    accepted = {"tenant_id": tenant, "id": uid()}
    connected = {"tenant_id": tenant, "id": uid()}
    conn.execute(
        """INSERT INTO reply_lease (tenant_id, thread_id, owner_epoch, owner_id, state,
               expires_at, handoff_attempt, accepted_evidence, connected_evidence)
           VALUES (%s, %s, 4, %s, 'HUMAN_ACTIVE', clock_timestamp() + interval '1 hour',
                   %s, %s, %s)""",
        (tenant, thread, actor, claim_request.attempt["id"], accepted["id"], connected["id"]))
    return thread, claim_request, accepted, connected


def _single_claim_payload_verified(conn, x, *, tenant, actor, actor_ref, overrides):
    thread, claim_request, accepted, connected = _single_claim_history(conn, x, tenant=tenant, actor=actor)
    event_id = uid()
    payload = dict(event_id=event_id, kind="CLAIM", source="INBOX", attempt=claim_request.attempt,
                  actor=actor_ref, owner_epoch=4, state="HUMAN_ACTIVE", accepted=accepted,
                  connected=connected, reads=None)
    payload.update(overrides)
    _insert_outbox_event(conn, tenant=tenant, thread=thread, payload=payload)
    return read_lease_operation_evidence(
        conn, tenant_id=tenant, thread_id=thread, event_id=event_id,
        kind="CLAIM", attempt=claim_request.attempt, expected_epoch=3).verified


def test_payload_mismatch_against_single_claim_history_is_rejected(conn, stores):
    """單一 CLAIM 鍵、單一獨立 Thread，不與任何其他鍵共用 resulting_epoch，
    因此不會被衝突 resulting_epoch 規則提前擋下。分別只竄改 payload 的
    state／accepted／connected 其中一欄，各自都須被拒絕；owner_epoch 改為
    JSON 浮點字面 4.0（數值上等於 resulting_epoch=4，但不是嚴格的整數字面）
    同樣須被拒絕——單鍵核對必須嚴格核實整數，不能因為 Python 的
    ``4.0 == 4`` 為 True 就放行非整數字面。四欄皆與實際 reply_lease 歷史
    一致、owner_epoch 為整數 4 的完整 payload 才回報已驗證。"""
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        actor_ref = ref(x, actor)
        for overrides in ({"state": "AI_ACTIVE"}, {"accepted": None}, {"connected": None},
                          {"owner_epoch": 4.0}):
            assert _single_claim_payload_verified(
                conn, x, tenant=tenant, actor=actor, actor_ref=actor_ref, overrides=overrides) is False
        assert _single_claim_payload_verified(
            conn, x, tenant=tenant, actor=actor, actor_ref=actor_ref, overrides={}) is True


def test_claim_attempt_reused_as_evidence_is_rejected(conn, stores):
    """transition_lease 禁止 CLAIM 的 accepted_evidence／connected_evidence
    與原 handoff attempt 同值（冒用原 attempt 當作接管證據）；單一獨立
    Thread、歷史與 payload 其餘欄位皆一致，僅 accepted.id 等於 attempt.id，
    仍須拒絕。"""
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _, claim_request = start(conn, x)
        thread = claim_request.thread["id"]
        apply_thread_event(conn, claim_request)
        apply_thread_event(conn, replace(claim_request, kind="QUEUE", expected_epoch=2, event_id=uid()))
        actor_ref = ref(x, actor)
        accepted = {"tenant_id": tenant, "id": claim_request.attempt["id"]}
        connected = {"tenant_id": tenant, "id": uid()}
        conn.execute(
            """INSERT INTO reply_lease (tenant_id, thread_id, owner_epoch, owner_id, state,
                   expires_at, handoff_attempt, accepted_evidence, connected_evidence)
               VALUES (%s, %s, 4, %s, 'HUMAN_ACTIVE', clock_timestamp() + interval '1 hour',
                       %s, %s, %s)""",
            (tenant, thread, actor, claim_request.attempt["id"], accepted["id"], connected["id"]))
        forged_id = uid()
        _insert_outbox_event(conn, tenant=tenant, thread=thread, payload=dict(
            event_id=forged_id, kind="CLAIM", source="INBOX", attempt=claim_request.attempt,
            actor=actor_ref, owner_epoch=4, state="HUMAN_ACTIVE", accepted=accepted,
            connected=connected, reads=None))
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=forged_id,
            kind="CLAIM", attempt=claim_request.attempt, expected_epoch=3).verified is False


def _claimed_thread(conn, x, *, tenant, actor, actor_ref):
    """開一個全新獨立 Thread，以正式 apply_thread_event 完成真正的
    CLAIM（HUMAN_QUEUED(3) → HUMAN_ACTIVE(4)），回傳 thread、request 與
    這次真正持有的 accepted／connected 證據，供下方安排 RETURN(epoch 5)
    的歷史。app_role 對 reply_lease／outbox_event 只有 SELECT、INSERT
    權限，沒有 UPDATE／DELETE，因此每個案例都用獨立 Thread，不重用或
    回收同一筆列。"""
    _, request = start(conn, x)
    thread = request.thread["id"]
    apply_thread_event(conn, request)
    apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
    event, proof = _claim_event(request, event_id=uid(), expected_epoch=3, actor_ref=actor_ref)
    claimed = apply_thread_event(conn, event, read_evidence=lambda *_: proof)
    assert claimed["state"] == "HUMAN_ACTIVE"
    return thread, request, claimed["accepted_evidence"], claimed["connected_evidence"]


def _return_payload_verified(conn, x, *, tenant, actor, actor_ref, accepted_evidence, connected_evidence):
    thread, request, _, _ = _claimed_thread(conn, x, tenant=tenant, actor=actor, actor_ref=actor_ref)
    conn.execute(
        """INSERT INTO reply_lease (tenant_id, thread_id, owner_epoch, owner_id, state,
               expires_at, handoff_attempt, accepted_evidence, connected_evidence)
           VALUES (%s, %s, 5, %s, 'AI_RESUME_PENDING', clock_timestamp() + interval '1 hour', %s, %s, %s)""",
        (tenant, thread, actor, request.attempt["id"],
         accepted_evidence and accepted_evidence["id"], connected_evidence and connected_evidence["id"]))
    return_id = uid()
    _insert_outbox_event(conn, tenant=tenant, thread=thread, payload=dict(
        event_id=return_id, kind="RETURN", source=None, attempt=request.attempt,
        actor=actor_ref, owner_epoch=5, state="AI_RESUME_PENDING",
        accepted=accepted_evidence, connected=connected_evidence, reads=None))
    return read_lease_operation_evidence(
        conn, tenant_id=tenant, thread_id=thread, event_id=return_id,
        kind="RETURN", attempt=request.attempt, expected_epoch=4).verified


def test_return_losing_or_replacing_claim_evidence_is_rejected(conn, stores):
    """ownership.transition_lease 的 RETURN 只改 state 並推進 epoch，HUMAN_ACTIVE
    的 accepted／connected 證據必須原樣保留到 AI_RESUME_PENDING。這裡各自以
    獨立 Thread 完成真正的 CLAIM 到 epoch 4，再對 epoch 5 直接 INSERT
    （不 UPDATE 既有不可變列）分別安排「證據被清成 NULL」與「證據被替換成
    別的值」兩種矛盾的 RETURN 歷史，payload 與各自的歷史列完全一致，仍須
    因為與 CLAIM 當時的證據不符而拒絕；證據原樣保留的正常 RETURN 維持
    已驗證。"""
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        actor_ref = ref(x, actor)

        assert _return_payload_verified(
            conn, x, tenant=tenant, actor=actor, actor_ref=actor_ref,
            accepted_evidence=None, connected_evidence=None) is False
        assert _return_payload_verified(
            conn, x, tenant=tenant, actor=actor, actor_ref=actor_ref,
            accepted_evidence={"tenant_id": tenant, "id": uid()},
            connected_evidence={"tenant_id": tenant, "id": uid()}) is False

        thread, request, claim_accepted, claim_connected = _claimed_thread(
            conn, x, tenant=tenant, actor=actor, actor_ref=actor_ref)
        return_id = uid()
        return_event = _return_event(request, event_id=return_id, expected_epoch=4, actor_ref=actor_ref)
        returned = apply_thread_event(conn, return_event)
        assert returned["state"] == "AI_RESUME_PENDING"
        assert returned["accepted_evidence"] == claim_accepted and returned["connected_evidence"] == claim_connected
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=return_id,
            kind="RETURN", attempt=request.attempt, expected_epoch=4).verified is True


def test_non_numeric_owner_epoch_is_rejected_without_aborting_transaction(conn, stores):
    """payload.owner_epoch 被竄改為非數字字串時，查核只能以 Python 嚴格比對拒絕，
    不能對 JSON 欄位直接 ::bigint 轉型而讓目前交易中止；同一交易隨後查核本人
    原始 CLAIM 的正例仍須正常可用。"""
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _, request = start(conn, x)
        thread = request.thread["id"]
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
        claim_id = uid()
        actor_ref = ref(x, actor)
        event, proof = _claim_event(request, event_id=claim_id, expected_epoch=3, actor_ref=actor_ref)
        assert apply_thread_event(conn, event, read_evidence=lambda *_: proof)["state"] == "HUMAN_ACTIVE"

        # 用遠離任何真實轉移的 epoch，避免與 claim_id 的 resulting_epoch(4) 衝突，
        # 單純核對「owner_epoch 為非數字」本身不會讓交易中止。
        bad_epoch_id = uid()
        _insert_outbox_event(conn, tenant=tenant, thread=thread, payload=dict(
            event_id=bad_epoch_id, kind="CLAIM", source="INBOX", attempt=request.attempt,
            actor=actor_ref, owner_epoch="oops", state="HUMAN_ACTIVE",
            accepted={"tenant_id": tenant, "id": uid()}, connected={"tenant_id": tenant, "id": uid()}, reads=None))

        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=bad_epoch_id,
            kind="CLAIM", attempt=request.attempt, expected_epoch=99).verified is False

        # 同一交易可續查：本人原始 claim_id 的正例不受影響，交易未中止。
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=claim_id,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is True


def test_conflicting_resulting_epoch_from_other_operation_key_is_rejected(conn, stores):
    """K1 是本人真正完成的 CLAIM（HUMAN_QUEUED(3) → HUMAN_ACTIVE(4)）。K2 是另一個
    獨立操作鍵，以合法 INSERT 複製 K1 的完整 payload（僅換 id、sequence、
    payload.event_id），聲稱同一個 Thread 的同一個 resulting_epoch。reply_lease
    在同一 epoch 只會有一列，不可能有兩個操作鍵各自造成它；查核不能只因為
    各自只查到一列就都回報 verified=True —— K2 從未有自己的轉移，而 K1 與 K2
    同時聲稱同一轉移本身就是矛盾證據，兩者皆須回報未驗證。"""
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _, request = start(conn, x)
        thread = request.thread["id"]
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
        claim_id_k1 = uid()
        actor_ref = ref(x, actor)
        event, proof = _claim_event(request, event_id=claim_id_k1, expected_epoch=3, actor_ref=actor_ref)
        assert apply_thread_event(conn, event, read_evidence=lambda *_: proof)["state"] == "HUMAN_ACTIVE"

        before = _counts(conn, tenant, thread)
        claim_id_k2 = uid()
        conn.execute(
            """INSERT INTO outbox_event (tenant_id, id, aggregate_type, aggregate_id, sequence,
                   event_type, schema_version, payload, occurred_at)
               SELECT tenant_id, gen_random_uuid(), aggregate_type, aggregate_id,
                      (SELECT max(sequence) + 1 FROM outbox_event
                        WHERE tenant_id = %s AND aggregate_id = %s),
                      event_type, schema_version, payload || jsonb_build_object('event_id', %s::text),
                      occurred_at
               FROM outbox_event
               WHERE tenant_id = %s AND aggregate_id = %s AND event_type = 'Thread.LeaseEvent'
                 AND payload ->> 'event_id' = %s""",
            (tenant, thread, claim_id_k2, tenant, thread, claim_id_k1))

        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=claim_id_k1,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is False
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=claim_id_k2,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is False
        assert _counts(conn, tenant, thread) == (before[0] + 1, before[1])


def test_conflicting_resulting_epoch_survives_numeric_literal_mismatch(conn, stores):
    """jsonb 保留輸入時的數字字面（PostgreSQL 16 文件 §8.14.1），同一數值可能
    以 4（整數）或 4.0（帶小數點）等不同字面出現。K1／K2 是同一個獨立 Thread
    裡聲稱同一個 resulting_epoch 的兩個操作鍵，其餘欄位皆與唯一一筆歷史一致，
    差別只在 owner_epoch 的 JSON 字面——分別涵蓋「整數 vs 浮點」與「兩個都是
    浮點」兩種組合。衝突偵測若只用文字比對 ``payload ->> 'owner_epoch'``，兩筆
    不同字面都找不到對方、誤判為沒有衝突；偵測須按數值等價核對，兩鍵仍須
    因為聲稱同一轉移而皆回報未驗證。"""
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        actor_ref = ref(x, actor)
        for k1_epoch, k2_epoch in ((4, 4.0), (4.0, 4.0)):
            thread, claim_request, accepted, connected = _single_claim_history(
                conn, x, tenant=tenant, actor=actor)
            base = dict(kind="CLAIM", source="INBOX", attempt=claim_request.attempt,
                       actor=actor_ref, state="HUMAN_ACTIVE", accepted=accepted,
                       connected=connected, reads=None)
            claim_id_k1, claim_id_k2 = uid(), uid()
            _insert_outbox_event(conn, tenant=tenant, thread=thread,
                                 payload=dict(base, event_id=claim_id_k1, owner_epoch=k1_epoch))
            _insert_outbox_event(conn, tenant=tenant, thread=thread,
                                 payload=dict(base, event_id=claim_id_k2, owner_epoch=k2_epoch))

            assert read_lease_operation_evidence(
                conn, tenant_id=tenant, thread_id=thread, event_id=claim_id_k1,
                kind="CLAIM", attempt=claim_request.attempt, expected_epoch=3).verified is False
            assert read_lease_operation_evidence(
                conn, tenant_id=tenant, thread_id=thread, event_id=claim_id_k2,
                kind="CLAIM", attempt=claim_request.attempt, expected_epoch=3).verified is False


def test_busy_or_disconnect_does_not_create_false_epoch_conflict(conn, stores):
    """BUSY／NO_ANSWER／DISCONNECT 在等待或持有期間本就不推進 epoch
    （ownership.transition_lease 直接回傳 current），因此可能合法地回報與
    另一次真正轉移相同的 owner_epoch（例如 CLAIM 成功後、持有者尚未交還前就
    斷線，兩者的 outbox payload.owner_epoch 皆為持有中的那個 epoch）。這類事件
    必須從衝突偵測中排除，否則本人原始 CLAIM 的正例會被不相干的 DISCONNECT
    誤判為衝突而回報未驗證。"""
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _, request = start(conn, x)
        thread = request.thread["id"]
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))
        claim_id = uid()
        actor_ref = ref(x, actor)
        event, proof = _claim_event(request, event_id=claim_id, expected_epoch=3, actor_ref=actor_ref)
        assert apply_thread_event(conn, event, read_evidence=lambda *_: proof)["state"] == "HUMAN_ACTIVE"
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=claim_id,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is True

        disconnect = replace(request, kind="DISCONNECT", event_id=uid(), expected_epoch=4, actor=actor_ref)
        assert apply_thread_event(conn, disconnect)["state"] == "HUMAN_ACTIVE"

        # DISCONNECT 與 claim_id 的 resulting_epoch(4) 相同，但本就不是衝突轉移，
        # 本人原始 CLAIM 的正例仍須維持已驗證。
        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=claim_id,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is True


def test_claim_evidence_requires_verified_claim_source(conn, stores):
    """services.application.threads.ThreadRuntime.workbench 與
    ownership.verified_claim 的正式寫入路徑只接受 CLAIM source 為
    INBOX／PBX；單筆、不與任何其他操作鍵衝突的偽造 CLAIM 事件若
    payload.source=None，查核端必須比照拒絕，不能只核對 state／epoch／actor／
    證據就放行一個不可能經由正式路徑產生的來源。"""
    actor, x, _ = stores
    tenant = x["store"]
    with full_v1.store_transaction(conn, tenant_id=tenant, actor_id=actor):
        _, request = start(conn, x)
        thread = request.thread["id"]
        apply_thread_event(conn, request)
        apply_thread_event(conn, replace(request, kind="QUEUE", expected_epoch=2, event_id=uid()))

        actor_ref = ref(x, actor)
        accepted = {"tenant_id": tenant, "id": uid()}
        connected = {"tenant_id": tenant, "id": uid()}
        # 正式 apply_thread_event 的 verified_claim 一律拒絕 source 非 INBOX／PBX
        # 的 CLAIM，因此無法由正式路徑產生這種 reply_lease 列；這裡以合法 INSERT
        # 直接安排該筆歷史列，模擬繞過應用層驗證、直接寫入的偽造轉移。
        conn.execute(
            """INSERT INTO reply_lease (tenant_id, thread_id, owner_epoch, owner_id, state,
                   expires_at, handoff_attempt, accepted_evidence, connected_evidence)
               VALUES (%s, %s, 4, %s, 'HUMAN_ACTIVE', clock_timestamp() + interval '1 hour',
                       %s, %s, %s)""",
            (tenant, thread, actor, request.attempt["id"], accepted["id"], connected["id"]))

        forged_id = uid()
        _insert_outbox_event(conn, tenant=tenant, thread=thread, payload=dict(
            event_id=forged_id, kind="CLAIM", source=None, attempt=request.attempt,
            actor=actor_ref, owner_epoch=4, state="HUMAN_ACTIVE",
            accepted=accepted, connected=connected, reads=None))

        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=forged_id,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is False
