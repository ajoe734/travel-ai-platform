"""FV1-ACCEPT-CROSS / UCV-AT-008，FV1-ACCEPT-CROSS-DEV-6 接續 #405。

原卡 FV1-ACCEPT-CROSS 保留完整真人更新、來源與 Work 重讀及外部旅程驗收。本卡只核對
正式 Gateway.release -> GatewayStore.handback -> apply_thread_event 的 RETURN/RESUME
轉接鏈：五組重讀（updates、sources、authorization、work、receipts）任一失敗時，
Thread、Case、語音 session、租約歷史與相關 outbox 是否以同一交易原子回滾；修復讀取
後重新交還是否只產生一次有效 AI 接手，且重複交還不再增加效果。

沿用 tests/db/full_v1_voice/test_travel_gateway_pg.py 的 call fixture 與
test_verified_human_return_requires_fresh_reads 的 REQUEST/CLAIM/BRIDGED 轉接情境；
真實電話與完整真人更新/來源/Work 重讀內容仍回母卡另驗。
"""
from dataclasses import replace
from uuid import uuid4

import pytest

from connectors.voice_gateway.types import TransferState
from db.repository import voice_repository
from db.repository.full_v1.thread_scope import append_lease
from services.conversations.ownership import LeaseEvent, apply_thread_event, locked_lease
from tests.db.full_v1_schema.test_thread import ref
from tests.db.full_v1_voice.test_travel_gateway_pg import call, uid  # noqa: F401  (fixture reuse)

READ_GROUPS = ("updates", "sources", "authorization", "work", "receipts")


def _bridge_to_human_active(call):
    """Replays test_verified_human_return_requires_fresh_reads's setup: seed an
    AI_ACTIVE lease, REQUEST/CLAIM it, bridge the transfer, and stop right before
    release() so each test can inject its own resume_reader failure mode.
    """
    gateway, route = call
    b = route.binding
    args = (b.tenant_id, b.provider_ref)
    x = {"store": b.tenant_id}
    thread = ref(x, b.thread_id)
    bridge = uid()
    with gateway.store.control(route) as (conn, _):
        _, case = voice_repository.lock_session_and_case(conn, **route.local())
        ai_owner = case["current_owner"]
        actor = conn.execute("SELECT current_setting('app.actor_id')").fetchone()[0]
        lease = dict(schema_version="1.1", tenant_id=b.tenant_id, thread=thread, owner=ref(x, ai_owner["actor_id"]),
                     owner_epoch=1, state="AI_ACTIVE", handoff_attempt=None, accepted_evidence=None,
                     connected_evidence=None, expires_at="2099-01-01T00:00:00Z")
        append_lease(conn, lease, expected_epoch=0)
    transfer = gateway.request_transfer(*args, "desk")
    gateway.transfer_result(*args, transfer.transfer_id, TransferState.RINGING)
    with gateway.store.control(route) as (conn, _):
        local = gateway.store.transfer_id(conn, route, transfer.transfer_id)
        request = LeaseEvent(thread=thread, event_id=uid(), kind="REQUEST", expected_epoch=1, attempt=ref(x, local))
        apply_thread_event(conn, request)
        claim = replace(request, event_id=uid(), kind="CLAIM", expected_epoch=2, source="PBX",
                        actor=ref(x, actor), accepted_evidence=ref(x, uid()), connected_evidence=ref(x, bridge))
        proof = dict(thread=thread, attempt=claim.attempt, actor=claim.actor, expected_epoch=2,
                     accepted=claim.accepted_evidence, connected=claim.connected_evidence, outcome="BRIDGED")
        apply_thread_event(conn, claim, read_evidence=lambda *_: proof)
    gateway.transfer_result(*args, transfer.transfer_id, TransferState.BRIDGED_CONNECTED, connected_ref=bridge)
    gateway.resolve = lambda *_: replace(route, owner_epoch=2)
    return dict(gateway=gateway, route=route, b=b, args=args, x=x, thread=thread, transfer=transfer,
               local=local, ai_owner=ai_owner,
               human_owner=dict(actor_kind="HUMAN_MERCHANT", actor_id="transfer:" + local))


def _snapshot(ctx):
    """以新交易重讀，確認是否殘留部分提交。"""
    gateway, route, b = ctx["gateway"], ctx["route"], ctx["b"]
    with gateway.store.control(route) as (conn, _):
        session, case = voice_repository.lock_session_and_case(conn, **route.local())
        lease = locked_lease(conn, b.thread_id)
        lease_rows = conn.execute(
            "SELECT count(*) FROM reply_lease WHERE tenant_id=%s AND thread_id=%s",
            (b.tenant_id, b.thread_id)).fetchone()[0]
        thread_events = conn.execute(
            "SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_type='Thread' AND aggregate_id=%s",
            (b.tenant_id, b.thread_id)).fetchone()[0]
        voice_events = conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_type='VoiceGateway'
               AND aggregate_id=%s""", (b.tenant_id, route.session_id)).fetchone()[0]
    return dict(session_status=session["status"], session_case_owner_revision=session["case_owner_revision"],
               current_owner=case["current_owner"], case_owner_revision=case["owner_revision"],
               demand_revision=case["demand_revision"], lease=lease, lease_rows=lease_rows,
               thread_events=thread_events, voice_events=voice_events)


@pytest.mark.parametrize("fail_group", READ_GROUPS)
def test_group_read_failure_rolls_back_without_partial_commit(call, fail_group):
    ctx = _bridge_to_human_active(call)
    before = _snapshot(ctx)
    assert before["session_status"] == "CLOSED"
    assert before["lease"]["state"] == "HUMAN_ACTIVE" and before["lease"]["owner_epoch"] == 3
    assert before["current_owner"] == ctx["human_owner"]

    def reader(name, current, epoch):
        if name == fail_group:
            raise RuntimeError(f"synthetic {name} read outage")
        assert epoch == 4 and current == ctx["thread"]
        return ref(ctx["x"], uid())

    ctx["gateway"].store.resume_reader = reader
    with pytest.raises(RuntimeError, match=fail_group):
        ctx["gateway"].release(*ctx["args"], ctx["transfer"].transfer_id)

    after = _snapshot(ctx)
    assert after == before
    # 維持真人控制，舊 AI 不得恢復。
    assert after["lease"]["state"] == "HUMAN_ACTIVE" and after["lease"]["owner"] != {
        "tenant_id": ctx["b"].tenant_id, "id": ctx["ai_owner"]["actor_id"]}
    assert after["current_owner"]["actor_kind"] == "HUMAN_MERCHANT" and after["current_owner"] == ctx["human_owner"]


def test_last_group_cross_tenant_evidence_rejected_without_partial_commit(call):
    """最後一組（receipts）回傳跨租戶證據，須被拒收且不留下部分提交。"""
    ctx = _bridge_to_human_active(call)
    before = _snapshot(ctx)
    foreign_tenant = str(uuid4())

    def reader(name, current, epoch):
        assert epoch == 4 and current == ctx["thread"]
        if name == "receipts":
            return dict(tenant_id=foreign_tenant, id=uid())
        return ref(ctx["x"], uid())

    ctx["gateway"].store.resume_reader = reader
    with pytest.raises(ValueError, match="tenant_id"):
        ctx["gateway"].release(*ctx["args"], ctx["transfer"].transfer_id)

    after = _snapshot(ctx)
    assert after == before
    assert after["lease"]["state"] == "HUMAN_ACTIVE"
    assert after["current_owner"] == ctx["human_owner"]


def test_repaired_reads_single_resume_and_repeated_handback_no_effect(call):
    ctx = _bridge_to_human_active(call)
    gateway, args, transfer, thread, x = ctx["gateway"], ctx["args"], ctx["transfer"], ctx["thread"], ctx["x"]
    before = _snapshot(ctx)

    # 同一 transfer 先逐組注入讀取失敗；每次都必須乾淨回滾，不得互相累積影響。
    for fail_group in READ_GROUPS:
        def reader(name, current, epoch, _fail=fail_group):
            if name == _fail:
                raise RuntimeError("synthetic read outage")
            assert epoch == 4 and current == thread
            return ref(x, uid())

        gateway.store.resume_reader = reader
        with pytest.raises(RuntimeError):
            gateway.release(*args, transfer.transfer_id)
        assert _snapshot(ctx) == before

    reads = []

    def good_reader(name, current, epoch):
        assert epoch == 4 and current == thread
        reads.append(name)
        return ref(x, uid())

    gateway.store.resume_reader = good_reader
    record = gateway.release(*args, transfer.transfer_id)
    assert record.owner_epoch == 3
    assert reads == list(READ_GROUPS)

    with gateway.store.control(ctx["route"]) as (conn, _):
        session, case = voice_repository.lock_session_and_case(conn, **ctx["route"].local())
        assert session["status"] == "ACTIVE"
        assert case["current_owner"] == ctx["ai_owner"]
        assert session["case_owner_revision"] == case["owner_revision"] == before["case_owner_revision"] + 1
        resumed_lease = locked_lease(conn, ctx["b"].thread_id)
        assert resumed_lease["owner_epoch"] == 5 and resumed_lease["state"] == "AI_ACTIVE"

    # 重複交還同一 transfer 不得再增加效果：boundary 已非真人控制，直接被拒。
    gateway.resolve = lambda *_: replace(ctx["route"], owner_epoch=record.owner_epoch, thread_epoch=5)
    with pytest.raises(PermissionError, match="not a connected human transfer"):
        gateway.release(*args, transfer.transfer_id)
    with gateway.store.control(ctx["route"]) as (conn, _):
        assert locked_lease(conn, ctx["b"].thread_id)["owner_epoch"] == 5
