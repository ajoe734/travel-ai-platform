"""正式 schema／app_role。以 ownership.apply_thread_event 實際寫入後，核對
lease_operation_evidence.read_lease_operation_evidence 的唯讀查核結果。"""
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


def test_contradictory_outbox_payload_is_rejected(conn, stores):
    """同鍵同人同 attempt，reply_lease 的前後兩列確實是 HUMAN_QUEUED(3) → HUMAN_ACTIVE(4)
    且兩證據皆有值；但 outbox payload 本身被竄改為 state=AI_ACTIVE、accepted／connected=null，
    與持久化的 reply_lease 歷史矛盾。查核須比對 payload 與實際歷史列而拒絕，
    不能只因 reply_lease 的實際轉移本身合法就回報 verified=True。"""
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

        before = _counts(conn, tenant, thread)
        conn.execute(
            """UPDATE outbox_event
               SET payload = payload || '{"state":"AI_ACTIVE","accepted":null,"connected":null}'::jsonb
               WHERE tenant_id=%s AND aggregate_id=%s AND event_type='Thread.LeaseEvent'
                 AND payload ->> 'event_id' = %s""",
            (tenant, thread, claim_id))

        assert read_lease_operation_evidence(
            conn, tenant_id=tenant, thread_id=thread, event_id=claim_id,
            kind="CLAIM", attempt=request.attempt, expected_epoch=3).verified is False
        assert _counts(conn, tenant, thread) == before
