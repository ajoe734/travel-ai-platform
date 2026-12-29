"""FV1-RETIRE-DUPLICATES-DEV-4：隔離 PostgreSQL 驗證語音轉接原鍵查核與真人交還交易復原。

沿用既有 ``tests/db/full_v1_voice/test_travel_gateway_pg.py`` 的 ``call`` fixture 與
``test_gateway_handback_atomicity.py`` 的 ``_bridge_to_human_active``／``_snapshot``，
避免修改題庫卡已納入的 ``test_travel_gateway_pg.py``。所有外部閘道／媒體邊界均為
合成 ``VoiceGatewayBoundary``，未建立真實供應商連線或插入 ``PRODUCTION`` 租戶列。
"""
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from types import SimpleNamespace

import psycopg
import pytest

from connectors.voice_gateway.types import ControlOwner, SessionState, TransferState, VerificationTier
from db.repository import case_repository, conversation_repository, full_v1, voice_repository
from services.application import threads
from services.conversations.ownership import locked_lease
from tests.db.full_v1_acceptance.test_gateway_handback_atomicity import (
    READ_GROUPS, _bridge_to_human_active, _snapshot,
)
from tests.db.full_v1_acceptance.test_transfer_attempt_http import lose_commit, provider_requests
from tests.db.full_v1_schema.test_thread import ref
from tests.db.full_v1_voice.test_travel_gateway_pg import call, send, uid  # noqa: F401


def _actor_id(gateway, route):
    with gateway.store.transaction(route) as tx:
        return tx.execute("SELECT current_setting('app.actor_id')").fetchone()[0]


def _db_snapshot(conn, ctx, *, actor_id):
    """不經 GatewayStore._lock 讀取資料庫快照，供授權到期與錯誤身分案例核對零新增寫入。"""
    b, route = ctx["b"], ctx["route"]
    with full_v1.store_transaction(conn, tenant_id=b.tenant_id, actor_id=actor_id):
        session, case = voice_repository.lock_session_and_case(conn, **route.local())
        lease = locked_lease(conn, b.thread_id)
        lease_rows = conn.execute(
            "SELECT count(*) FROM reply_lease WHERE tenant_id=%s AND thread_id=%s",
            (b.tenant_id, b.thread_id)).fetchone()[0]
        thread_returns = conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_type='Thread'
               AND aggregate_id=%s AND payload->>'kind'='RETURN'""",
            (b.tenant_id, b.thread_id)).fetchone()[0]
        thread_resumes = conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_type='Thread'
               AND aggregate_id=%s AND payload->>'kind'='RESUME'""",
            (b.tenant_id, b.thread_id)).fetchone()[0]
        resume_events = [
            row[0] for row in conn.execute(
                """SELECT payload->>'event_id' FROM outbox_event
                   WHERE tenant_id=%s AND aggregate_type='Thread' AND aggregate_id=%s
                     AND event_type='Thread.LeaseEvent' AND payload->>'kind'='RESUME'""",
                (b.tenant_id, b.thread_id)).fetchall()
        ]
    return dict(
        session_status=session["status"],
        session_case_owner_revision=session["case_owner_revision"],
        current_owner=case["current_owner"],
        case_owner_revision=case["owner_revision"],
        lease_state=lease["state"],
        lease_owner_epoch=lease["owner_epoch"],
        lease_rows=lease_rows,
        thread_returns=thread_returns,
        thread_resumes=thread_resumes,
        resume_events=resume_events,
    )


def _interrupt_handback(ctx, monkeypatch, failure):
    gateway, route, b = ctx["gateway"], ctx["route"], ctx["b"]
    reads = []

    def reader(name, current, epoch):
        assert epoch == 4 and current == ctx["thread"]
        reads.append(name)
        return ref(ctx["x"], uid())

    gateway.store.resume_reader = reader
    original_tx = gateway.store.transaction
    original_release = gateway.boundary.release_human_owner

    @contextmanager
    def faulty_tx(tx_route):
        with original_tx(tx_route) as tx:
            yield tx
            if failure == "before":
                gateway.store.transaction = original_tx
                raise psycopg.OperationalError("connection lost before commit")
        if failure == "after":
            gateway.store.transaction = original_tx
            raise ConnectionError("commit response lost")

    if failure == "gateway":
        def lose_reply(**kwargs):
            original_release(**kwargs)
            raise ConnectionError("gateway response lost")

        monkeypatch.setattr(gateway.boundary, "release_human_owner", lose_reply)
    else:
        gateway.store.transaction = faulty_tx

    with pytest.raises((ConnectionError, psycopg.OperationalError)):
        gateway.release(*ctx["args"], ctx["transfer"].transfer_id)

    gateway.store.transaction = original_tx
    assert reads == list(READ_GROUPS)
    gw_record = gateway.boundary.get_session(**route.gateway())
    assert gw_record.state is SessionState.ACTIVE
    assert gw_record.control_owner is ControlOwner.AI
    assert gw_record.owner_epoch == 3
    monkeypatch.setattr(gateway.boundary, "release_human_owner",
                        lambda **_: pytest.fail("不可重送交還"))
    reads.clear()
    return reads, gateway.boundary.list_callbacks(**route.gateway())


@pytest.mark.parametrize("failure,updated_directory", [
    ("gateway", False), ("before", False), ("after", False), ("after", True),
])
def test_handback_recovery_across_gateway_before_and_after_commit_loss(
    call, conn, monkeypatch, failure, updated_directory,
):
    """閘道回覆遺失、交易提交前失聯及提交後回覆遺失均以原回呼查核，重讀五組證據且 RETURN／RESUME 各一次。"""
    ctx = _bridge_to_human_active(call)
    gateway, route, b, args = ctx["gateway"], ctx["route"], ctx["b"], ctx["args"]
    before = _snapshot(ctx)
    bridge = before["lease"]["connected_evidence"]["id"]
    orig_actor = _actor_id(gateway, route)
    reads, callbacks = _interrupt_handback(ctx, monkeypatch, failure)
    released, = [c for c in callbacks if c.event_type == "human_owner_released"]
    assert released.payload["human_actor_ref"] == orig_actor

    mid = _db_snapshot(conn, ctx, actor_id=orig_actor)
    assert mid["lease_state"] == ("AI_ACTIVE" if failure == "after" else "HUMAN_ACTIVE")
    assert mid["thread_returns"] == (1 if failure == "after" else 0)
    assert mid["thread_resumes"] == (1 if failure == "after" else 0)

    resumed_route = replace(route, owner_epoch=3, thread_epoch=5)
    if updated_directory:
        gateway.resolve = lambda *_: resumed_route

    record = gateway.release(*args, ctx["transfer"].transfer_id)
    assert record.state is SessionState.ACTIVE and record.owner_epoch == 3
    assert reads == list(READ_GROUPS)
    assert gateway.boundary.list_callbacks(**route.gateway()) == callbacks

    gateway.resolve = lambda *_: resumed_route
    after = _snapshot(ctx)
    assert after["session_status"] == "ACTIVE"
    assert after["current_owner"] == ctx["ai_owner"]
    assert after["case_owner_revision"] == before["case_owner_revision"] + 1
    assert after["session_case_owner_revision"] == after["case_owner_revision"]
    assert after["lease"]["state"] == "AI_ACTIVE" and after["lease"]["owner_epoch"] == 5
    assert after["thread_returns"] == 1 and after["thread_resumes"] == 1
    with gateway.store.transaction(resumed_route) as tx:
        resume_event_id, = tx.execute(
            """SELECT payload->>'event_id' FROM outbox_event
               WHERE tenant_id=%s AND aggregate_type='Thread' AND aggregate_id=%s
                 AND event_type='Thread.LeaseEvent' AND payload->>'kind'='RESUME'""",
            (b.tenant_id, b.thread_id)).fetchone()
    assert resume_event_id == released.payload["refreshed_state_ref"]

    # 交還後新世代可正常接收事件，重複交還被拒，晚到的舊接通回報不倒退權屬。
    assert send(gateway, resumed_route, 1, "input_speech_started")["status"] == "ok"
    with pytest.raises(PermissionError, match="not a connected human transfer"):
        gateway.release(*args, ctx["transfer"].transfer_id)
    bridge_record = gateway.transfer_result(
        *args, ctx["transfer"].transfer_id, TransferState.BRIDGED_CONNECTED, connected_ref=bridge)
    assert bridge_record.owner_epoch_after == 2
    assert gateway._current(*args)[0] == resumed_route
    assert gateway.boundary.list_callbacks(**route.gateway()) == callbacks


@pytest.mark.parametrize("failure", ["before", "after"])
def test_handback_replay_rejects_wrong_actor_revoked_grant_and_cross_tenant(
    call, conn, tenant_b, admin_database_url, monkeypatch, failure,
):
    """錯誤身分、跨租戶證據／請求及已到期授權均拒絕，且資料庫零新增寫入。"""
    ctx = _bridge_to_human_active(call)
    gateway, route, b, args = ctx["gateway"], ctx["route"], ctx["b"], ctx["args"]
    orig_actor = _actor_id(gateway, route)
    actor_b = uid()
    with psycopg.connect(admin_database_url, autocommit=True) as admin:
        admin.execute(
            "INSERT INTO store_membership (tenant_id, actor_id, login_role) VALUES (%s, %s, %s)",
            (b.tenant_id, actor_b, "eng02_test_app_user"))
    _interrupt_handback(ctx, monkeypatch, failure)
    snapshot_before = _db_snapshot(conn, ctx, actor_id=orig_actor)
    original_tx = gateway.store.transaction

    # 1. 跨租戶 release 請求（於本機路由 admission 層即拒，未進資料庫；跨租戶資料庫證據攔截由步驟 2 驗證）
    with pytest.raises(PermissionError, match="admission identity changed"):
        gateway.release(tenant_b, b.provider_ref, ctx["transfer"].transfer_id)
    assert _db_snapshot(conn, ctx, actor_id=orig_actor) == snapshot_before

    # 2. 跨租戶 resume_reader 證據
    def foreign_reader(name, current, epoch):
        if name == "receipts":
            return dict(tenant_id=tenant_b, id=uid())
        return ref(ctx["x"], uid())

    gateway.store.resume_reader = foreign_reader
    with pytest.raises(ValueError, match="tenant_id"):
        gateway.release(*args, ctx["transfer"].transfer_id)
    assert _db_snapshot(conn, ctx, actor_id=orig_actor) == snapshot_before

    # 3. 同租戶但非原交還者的第二位員工
    gateway.store.resume_reader = lambda name, current, epoch: ref(ctx["x"], uid())
    gateway.store.transaction = lambda _r: full_v1.store_transaction(conn, tenant_id=b.tenant_id, actor_id=actor_b)
    expected_wrong_actor = "return owner" if failure == "before" else "unverified transfer handback"
    with pytest.raises(PermissionError, match=expected_wrong_actor):
        gateway.release(*args, ctx["transfer"].transfer_id)
    assert _db_snapshot(conn, ctx, actor_id=orig_actor) == snapshot_before

    # 4. 授權已到期
    gateway.store.transaction = original_tx
    with psycopg.connect(admin_database_url) as admin:
        admin.execute("SET session_replication_role = replica")
        assert admin.execute("UPDATE session_grant SET expires_at=clock_timestamp() WHERE id=%s",
                             (route.identity_grant_id,)).rowcount == 1
    with pytest.raises(PermissionError, match="expired or revoked"):
        gateway.release(*args, ctx["transfer"].transfer_id)
    assert _db_snapshot(conn, ctx, actor_id=orig_actor) == snapshot_before


def test_handback_replay_rejects_missing_evidence_conflicting_callback_and_stale_case(call, conn, monkeypatch):
    """缺證、缺漏／重複／錯版本回呼與案件版本前進皆拒絕，且不更新路由或新增寫入。"""
    ctx = _bridge_to_human_active(call)
    gateway, route, b, args = ctx["gateway"], ctx["route"], ctx["b"], ctx["args"]
    orig_actor = _actor_id(gateway, route)
    _interrupt_handback(ctx, monkeypatch, "after")
    snapshot_before = _db_snapshot(conn, ctx, actor_id=orig_actor)
    admitted_route = gateway._routes[args]

    # 缺組證據
    def missing_receipts(name, current, epoch):
        if name == "receipts":
            raise PermissionError("missing receipts")
        return ref(ctx["x"], uid())

    gateway.store.resume_reader = missing_receipts
    with pytest.raises(PermissionError, match="missing receipts"):
        gateway.release(*args, ctx["transfer"].transfer_id)
    assert _db_snapshot(conn, ctx, actor_id=orig_actor) == snapshot_before
    assert gateway._routes[args] == admitted_route

    # 回呼缺失／重複／錯 owner_epoch
    gateway.store.resume_reader = lambda name, current, epoch: ref(ctx["x"], uid())
    original_callbacks = gateway.boundary.list_callbacks
    for mode in ("absent", "duplicate", "wrong_epoch"):
        def bad_callbacks(**scope):
            cb, = [c for c in original_callbacks(**scope) if c.event_type == "human_owner_released"]
            if mode == "absent":
                return ()
            if mode == "duplicate":
                return cb, cb
            return (replace(cb, payload=dict(cb.payload, owner_epoch=4)),)

        with monkeypatch.context() as patch:
            patch.setattr(gateway.boundary, "list_callbacks", bad_callbacks)
            with pytest.raises(PermissionError, match="unverified handback receipt"):
                gateway.release(*args, ctx["transfer"].transfer_id)
        assert _db_snapshot(conn, ctx, actor_id=orig_actor) == snapshot_before
        assert gateway._routes[args] == admitted_route

    # 案件版本已前進（衝突）
    with full_v1.store_transaction(conn, tenant_id=b.tenant_id, actor_id=orig_actor):
        case_repository.take_over_ownership(
            conn, tenant_id=b.tenant_id, case_id=b.case_id,
            expected_owner_revision=snapshot_before["case_owner_revision"],
            new_owner=dict(actor_kind="AI_AGENT", actor_id=uid()))
    stale_snapshot = _db_snapshot(conn, ctx, actor_id=orig_actor)
    with pytest.raises(PermissionError, match="unverified transfer handback"):
        gateway.release(*args, ctx["transfer"].transfer_id)
    assert _db_snapshot(conn, ctx, actor_id=orig_actor) == stale_snapshot
    assert gateway._routes[args] == admitted_route


def test_handback_before_commit_rejects_wrong_transfer_and_stale_general_ingest(call, conn, monkeypatch):
    """提交前失敗後，一般 ingest 仍維持原 epoch 檢查，且錯誤 transfer_id 遭拒。"""
    ctx = _bridge_to_human_active(call)
    gateway, route, args = ctx["gateway"], ctx["route"], ctx["args"]
    orig_actor = _actor_id(gateway, route)
    _interrupt_handback(ctx, monkeypatch, "before")
    snapshot_before = _db_snapshot(conn, ctx, actor_id=orig_actor)
    with pytest.raises(PermissionError, match="unknown transfer"):
        gateway.release(*args, "other")
    with pytest.raises(PermissionError, match="stale gateway binding"):
        send(gateway, replace(route, owner_epoch=2), 1, "input_speech_started")
    assert _db_snapshot(conn, ctx, actor_id=orig_actor) == snapshot_before


@pytest.mark.parametrize("failure,updated_directory", [
    ("gateway", False), ("before", False), ("after", False), ("after", True),
])
def test_bridge_commit_failure_recovers_by_original_receipt_in_pg(call, conn, monkeypatch, failure, updated_directory):
    """接通階段回覆遺失或提交前後失聯，均以原操作收據補記一次，且不重呼外部接通。"""
    gateway, route = call
    b, args = route.binding, (route.binding.tenant_id, route.binding.provider_ref)
    orig_actor = _actor_id(gateway, route)
    transfer = gateway.request_transfer(*args, "desk")
    gateway.transfer_result(*args, transfer.transfer_id, TransferState.RINGING)
    with gateway.store.control(route) as (tx, _):
        local = gateway.store.transfer_id(tx, route, transfer.transfer_id)
    bridge = uid()
    state = dict(written=False)
    original_apply_local = gateway.store.voice.apply_transfer_result
    original_apply_remote = gateway.boundary.apply_transfer_result
    original_tx = gateway.store.transaction

    def track_local(*a, **kw):
        result = original_apply_local(*a, **kw)
        if kw.get("status") == "CONNECTED":
            state["written"] = True
        return result

    @contextmanager
    def faulty_tx(tx_route):
        with original_tx(tx_route) as tx:
            yield tx
            if failure == "before" and state["written"]:
                gateway.store.transaction = original_tx
                raise psycopg.OperationalError("connection lost before commit")
        if failure == "after" and state["written"]:
            gateway.store.transaction = original_tx
            raise ConnectionError("commit response lost")

    monkeypatch.setattr(gateway.store.voice, "apply_transfer_result", track_local)
    if failure == "gateway":
        def lose_reply(**kwargs):
            original_apply_remote(**kwargs)
            raise ConnectionError("gateway response lost")

        monkeypatch.setattr(gateway.boundary, "apply_transfer_result", lose_reply)
    else:
        gateway.store.transaction = faulty_tx

    with pytest.raises((ConnectionError, psycopg.OperationalError)):
        gateway.transfer_result(*args, transfer.transfer_id, TransferState.BRIDGED_CONNECTED, connected_ref=bridge)

    gateway.store.transaction = original_tx
    monkeypatch.setattr(gateway.store.voice, "apply_transfer_result", original_apply_local)
    monkeypatch.setattr(gateway.boundary, "apply_transfer_result",
                        lambda **_: pytest.fail("不可重送接通結果"))
    callbacks = gateway.boundary.list_callbacks(**route.gateway())
    if updated_directory:
        gateway.resolve = lambda *_: replace(route, owner_epoch=2)

    with pytest.raises(PermissionError):
        gateway.transfer_result(*args, transfer.transfer_id, TransferState.BRIDGED_CONNECTED, connected_ref="other")
    with pytest.raises(PermissionError):
        gateway.transfer_result(*args, transfer.transfer_id, TransferState.FAILED_NO_AGENT)
    with pytest.raises(PermissionError):
        send(gateway, route, 1, "input_speech_started")

    record = gateway.transfer_result(*args, transfer.transfer_id, TransferState.BRIDGED_CONNECTED, connected_ref=bridge)
    assert record.owner_epoch_after == 2
    assert gateway.boundary.list_callbacks(**route.gateway()) == callbacks

    with full_v1.store_transaction(conn, tenant_id=b.tenant_id, actor_id=orig_actor):
        session, case = voice_repository.lock_session_and_case(conn, **route.local())
        transfer_row = conn.execute(
            "SELECT status, provider_result_ref FROM voice_transfer WHERE tenant_id=%s AND id=%s",
            (b.tenant_id, local)).fetchone()
        connect_events = conn.execute(
            """SELECT count(*) FROM outbox_event WHERE tenant_id=%s
               AND aggregate_type='VoiceTransfer' AND aggregate_id=%s
               AND event_type='VoiceTransferConnected'""",
            (b.tenant_id, local)).fetchone()[0]
    assert transfer_row == ("CONNECTED", bridge)
    assert session["status"] == "CLOSED"
    assert case["current_owner"] == dict(actor_kind="HUMAN_MERCHANT", actor_id="transfer:" + local)
    assert connect_events == 1


def test_formal_thread_runtime_reconcile_after_hangup_restart_and_tier_check(call, conn, monkeypatch):
    """正式 ThreadRuntime.transfer_evidence 在掛斷重啟後僅以原鍵補記一次，且攔截層級不符。"""
    gateway, route = call
    b, args = route.binding, (route.binding.tenant_id, route.binding.provider_ref)
    orig_actor = _actor_id(gateway, route)
    accepted = provider_requests(gateway)
    key = uid()
    lose_commit(gateway, accepted, "RESULT")
    with pytest.raises(ConnectionError, match="transfer outcome unknown"):
        gateway.request_transfer(*args, "desk", attempt_id=key)
    assert len(accepted) == 1
    assert send(gateway, route, 1, "ended")["status"] == "ok"
    real_closed = gateway.boundary.get_session(**route.gateway())
    assert real_closed.state is SessionState.CLOSED
    # 模擬程序重啟與禁止重送轉接
    gateway._routes.clear()
    monkeypatch.setattr(gateway.boundary, "request_transfer",
                        lambda **_: pytest.fail("不可重送轉接"))
    context = SimpleNamespace(tenant_id=b.tenant_id, actor=dict(actor_kind="EMPLOYEE", actor_id=orig_actor))
    runtime = threads.ThreadRuntime(
        connect=lambda: nullcontext(conn), authorize=lambda *_: True, environment="MOCK",
        voice=lambda *_: (gateway, "desk"), provider_allowed=lambda *_: True)

    def link_count():
        with full_v1.store_transaction(conn, tenant_id=b.tenant_id, actor_id=orig_actor):
            return conn.execute(
                """SELECT count(*) FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s
                   AND aggregate_type='VoiceGatewayTransfer' AND event_type='VoiceGateway.TransferRequested'""",
                (b.tenant_id, route.session_id)).fetchone()[0]

    # 1. 不修改 tenant 資料表，僅包裹真實 lock_thread 回傳 PRODUCTION，確認非 REAL_MEDIA_CARRIER 被拒。
    real_lock_thread = conversation_repository.lock_thread
    with monkeypatch.context() as patch:
        def prod_lock_thread(tx, thread_id):
            tenant_id, _env = real_lock_thread(tx, thread_id)
            return tenant_id, "PRODUCTION"

        patch.setattr(conversation_repository, "lock_thread", prod_lock_thread)
        blocked = runtime.transfer_evidence(
            context, b.thread_id, case_id=b.case_id, session_id=route.session_id, attempt_id=key)
    assert blocked == dict(status=None, connected=False, connected_at=None)
    assert link_count() == 0

    # 2. 閘道會話媒體層級不符時，在讀取收據前即被攔截。
    with monkeypatch.context() as patch:
        patch.setattr(gateway.boundary, "get_session",
                      lambda **_: replace(real_closed, verification_tier=VerificationTier.LOOPBACK_SIMULATION))
        patch.setattr(gateway.boundary, "get_transfer_by_operation",
                      lambda **_: pytest.fail("層級不符前不得查收據"))
        mismatched = runtime.transfer_evidence(
            context, b.thread_id, case_id=b.case_id, session_id=route.session_id, attempt_id=key)
    assert mismatched == dict(status=None, connected=False, connected_at=None)
    assert link_count() == 0

    # 3. 層級與會話相符時僅補記一次，重複查核零新增事件。
    resolved = runtime.transfer_evidence(
        context, b.thread_id, case_id=b.case_id, session_id=route.session_id, attempt_id=key)
    assert resolved == dict(status="REQUESTED", connected=False, connected_at=None)
    assert link_count() == 1
    assert runtime.transfer_evidence(
        context, b.thread_id, case_id=b.case_id, session_id=route.session_id, attempt_id=key) == resolved
    assert link_count() == 1
