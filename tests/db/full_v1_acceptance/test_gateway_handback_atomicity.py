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

from connectors.voice_gateway.types import ControlOwner, SessionState, TransferState
from db.repository import voice_repository
from db.repository.full_v1.thread_scope import append_lease
from services.conversations.ownership import LeaseEvent, apply_thread_event, check_ai_reply, locked_lease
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
    """以新交易重讀，確認是否殘留部分提交；一併讀 Gateway 邊界與全部相關 outbox。"""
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
        thread_returns = conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_type='Thread'
               AND aggregate_id=%s AND payload->>'kind'='RETURN'""", (b.tenant_id, b.thread_id)).fetchone()[0]
        thread_resumes = conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_type='Thread'
               AND aggregate_id=%s AND payload->>'kind'='RESUME'""", (b.tenant_id, b.thread_id)).fetchone()[0]
        voice_events = conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_type='VoiceGateway'
               AND aggregate_id=%s""", (b.tenant_id, route.session_id)).fetchone()[0]
        # gateway_store.py:link_transfer 寫入的轉接掛鉤，以及 service.py 接通時寫入的
        # 本地 transfer 確認，兩者都不在 handback() 的讀取/寫入範圍內，但同樣須確認
        # 失敗注入不會意外增刪。
        transfer_link_events = conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_type='VoiceGatewayTransfer'
               AND aggregate_id=%s""", (b.tenant_id, route.session_id)).fetchone()[0]
        transfer_connect_events = conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_type='VoiceTransfer'
               AND aggregate_id=%s""", (b.tenant_id, ctx["local"])).fetchone()[0]
    gateway_record = gateway.boundary.get_session(**route.gateway())
    return dict(session_status=session["status"], session_case_owner_revision=session["case_owner_revision"],
               current_owner=case["current_owner"], case_owner_revision=case["owner_revision"],
               demand_revision=case["demand_revision"], lease=lease, lease_rows=lease_rows,
               thread_events=thread_events, thread_returns=thread_returns, thread_resumes=thread_resumes,
               voice_events=voice_events, transfer_link_events=transfer_link_events,
               transfer_connect_events=transfer_connect_events, gateway_state=gateway_record.state,
               gateway_control_owner=gateway_record.control_owner, gateway_owner_epoch=gateway_record.owner_epoch)


def _assert_human_controlled_ai_blocked(ctx, snap):
    """核對 Gateway 邊界（而非只查 PG）仍為真人控制，且原 AI epoch 1 無法回覆。

    release() 內 boundary.release_human_owner() 緊接在 store.handback() 之後、
    同一個 PG 交易仍開啟時呼叫；若 handback() 因讀取失敗拋例外，
    release_human_owner() 根本不會被呼叫到。此處直接讀 boundary 快照，
    避免未來重排呼叫順序後，Gateway 已誤放行 AI 而只查 PG 的回歸測不出來。
    """
    assert snap["gateway_state"] is SessionState.HUMAN_CONTROLLED
    assert snap["gateway_control_owner"] is ControlOwner.HUMAN
    assert snap["gateway_owner_epoch"] == 2
    assert snap["lease"]["state"] == "HUMAN_ACTIVE" and snap["lease"]["owner_epoch"] == 3
    assert snap["current_owner"] == ctx["human_owner"]
    with pytest.raises(ValueError):
        check_ai_reply(snap["lease"], tenant_id=ctx["b"].tenant_id, now="2026-12-21T00:00:00Z",
                       thread=ctx["thread"], owner=ref(ctx["x"], ctx["ai_owner"]["actor_id"]), expected_epoch=1)


@pytest.mark.parametrize("fail_group", READ_GROUPS)
def test_group_read_failure_rolls_back_without_partial_commit(call, fail_group):
    ctx = _bridge_to_human_active(call)
    before = _snapshot(ctx)
    assert before["session_status"] == "CLOSED"
    _assert_human_controlled_ai_blocked(ctx, before)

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
    # 維持真人控制（PG 租約與 Gateway 邊界皆是），舊 AI 不得恢復。
    _assert_human_controlled_ai_blocked(ctx, after)
    assert after["lease"]["owner"] != ref(ctx["x"], ctx["ai_owner"]["actor_id"])
    assert after["current_owner"]["actor_kind"] == "HUMAN_MERCHANT"


def test_last_group_cross_tenant_evidence_rejected_without_partial_commit(call):
    """最後一組（receipts）回傳跨租戶證據，須被拒收且不留下部分提交。"""
    ctx = _bridge_to_human_active(call)
    before = _snapshot(ctx)
    _assert_human_controlled_ai_blocked(ctx, before)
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
    # Gateway 誤放行 AI 時即使 PG 仍會回滾，單靠 PG 快照查不出來；
    # 這裡直接核對 boundary 仍為 HUMAN_CONTROLLED，才算驗到 release() 真的沒有
    # 在跨租戶證據被拒前就呼叫 boundary.release_human_owner()。
    _assert_human_controlled_ai_blocked(ctx, after)


def test_repaired_reads_single_resume_and_repeated_handback_no_effect(call):
    ctx = _bridge_to_human_active(call)
    gateway, args, transfer, thread, x = ctx["gateway"], ctx["args"], ctx["transfer"], ctx["thread"], ctx["x"]
    before = _snapshot(ctx)
    _assert_human_controlled_ai_blocked(ctx, before)

    # 同一 transfer 先逐組注入讀取失敗；每次都必須乾淨回滾，不得互相累積影響，
    # Gateway 邊界與舊 AI 亦維持原狀。
    for fail_group in READ_GROUPS:
        def reader(name, current, epoch, _fail=fail_group):
            if name == _fail:
                raise RuntimeError("synthetic read outage")
            assert epoch == 4 and current == thread
            return ref(x, uid())

        gateway.store.resume_reader = reader
        with pytest.raises(RuntimeError):
            gateway.release(*args, transfer.transfer_id)
        snap = _snapshot(ctx)
        assert snap == before
        _assert_human_controlled_ai_blocked(ctx, snap)

    reads = []

    def good_reader(name, current, epoch):
        assert epoch == 4 and current == thread
        reads.append(name)
        return ref(x, uid())

    gateway.store.resume_reader = good_reader
    record = gateway.release(*args, transfer.transfer_id)
    assert record.owner_epoch == 3 and record.control_owner is ControlOwner.AI
    assert reads == list(READ_GROUPS)

    after_success = _snapshot(ctx)
    assert after_success["session_status"] == "ACTIVE"
    assert after_success["current_owner"] == ctx["ai_owner"]
    assert after_success["session_case_owner_revision"] == after_success["case_owner_revision"]
    assert after_success["case_owner_revision"] == before["case_owner_revision"] + 1
    assert after_success["lease"]["owner_epoch"] == 5 and after_success["lease"]["state"] == "AI_ACTIVE"
    assert after_success["lease"]["owner"] == ref(x, ctx["ai_owner"]["actor_id"])
    # 僅一次有效 AI 接手：即使先前五次讀取失敗都在同一交易內嘗試過
    # RETURN/RESUME，成功後 outbox 仍只留下一組 RETURN 與一組 RESUME，
    # 不會因重試而重複寫入。
    assert after_success["thread_returns"] == 1 and after_success["thread_resumes"] == 1
    assert after_success["gateway_state"] is SessionState.ACTIVE
    assert after_success["gateway_control_owner"] is ControlOwner.AI
    assert after_success["gateway_owner_epoch"] == 3
    # 轉接掛鉤與本地 transfer 確認屬 handback() 範圍外的既有 outbox，
    # 不應被交還流程意外增刪。
    assert after_success["transfer_link_events"] == before["transfer_link_events"]
    assert after_success["transfer_connect_events"] == before["transfer_connect_events"]
    assert after_success["voice_events"] == before["voice_events"]

    # 重複交還同一 transfer 不得再增加效果：boundary 已非真人控制，直接被拒
    # （release() 在開啟 PG 交易前就先檢查 current.state，因此這次呼叫完全不觸碰
    # PG）。比對完整快照（含 Gateway）而非只查 Thread epoch，才測得到 Case、
    # session 或事件是否被重複交還影響。
    gateway.resolve = lambda *_: replace(ctx["route"], owner_epoch=record.owner_epoch, thread_epoch=5)
    with pytest.raises(PermissionError, match="not a connected human transfer"):
        gateway.release(*args, transfer.transfer_id)
    assert _snapshot(ctx) == after_success
