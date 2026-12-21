"""FV1-INTERACTION-TIMELINE-DEV-2：正式 VoiceService 持久化轉接重讀為可信接通證據。

在既有 app_role tenant transaction 內驗證
``services.conversations.transfer_evidence.read_transfer_connection_evidence``
逐筆核對 ``voice_transfer``、``voice_session``、``VoiceTransferConnected`` 與其
Case、``correlation_id`` 後才產生可信證據，並接回
``services.conversations.timeline_projection.project_workbench_timeline`` 確認
可信 CLOSED 歷史收據與目前連線判斷分開、且不將接通等同接管成功。只有 Thread
外殼與供應商回覆是合成資料；migration、app_role 授權與 VoiceService 寫入路徑
完全走正式入口，見 tests/db/conftest.py。真實電話、同 Thread 真人活動與 AI
禁言仍由原卡 FV1-INTERACTION-TIMELINE 驗收。
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4, uuid5

import pytest

from connectors.voice_gateway.types import TransferState
from db.repository.full_v1.thread_scope import append_lease
from services.conversations.ownership import LeaseEvent, apply_thread_event
from tests.db.full_v1_voice.test_travel_gateway_pg import call, ref
from db.repository import case_repository, db, outbox_inbox_repository, voice_repository
from services.conversations.timeline_projection import ViewerAccess, project_workbench_timeline
from services.conversations.transfer_evidence import read_transfer_connection_evidence
from services.voice.service import VoiceService

HUMAN_DESK = {"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk-agent"}


def _uuid() -> str:
    return str(uuid4())


def _viewer(tenant_id: str) -> ViewerAccess:
    return ViewerAccess(
        tenant_id=tenant_id, viewer_id=_uuid(), viewer_kind="EMPLOYEE", can_read=True,
        allowed_visibilities=frozenset({"traveler_visible", "internal", "restricted"}),
        can_view_internal_notes=True, can_view_pii=True, can_view_transcript=True,
    )


def _now(conn, tenant_id: str) -> str:
    """以 PG 自身時鐘取得安全的投影 now，避免測試主機與 DB 主機時鐘漂移。"""
    with db.tenant_transaction(conn, tenant_id):
        ts = conn.execute("SELECT clock_timestamp() + interval '5 minutes'").fetchone()[0]
    return ts.isoformat()


def _voice_thread(*, tenant_id: str, case_id: str, session_id: str,
                  provider_session_ref: str, status: str) -> dict:
    # 同一次通話重讀與重播必須使用相同的合成 Thread 身分。
    def fixture_id(name: str) -> str:
        return str(uuid5(UUID(session_id), name))

    conversation_id = fixture_id("conversation")
    account_id = fixture_id("account")
    return dict(
        schema_version="1.0", tenant_id=tenant_id, thread=dict(tenant_id=tenant_id, id=fixture_id("thread")),
        revision=1, environment="MOCK", cases=[dict(tenant_id=tenant_id, id=case_id)],
        conversations=[dict(
            schema_version="1.0", tenant_id=tenant_id,
            conversation=dict(tenant_id=tenant_id, id=conversation_id),
            channel_type="VOICE", external_ref="voice-history-thread",
            account=dict(tenant_id=tenant_id, id=account_id),
        )],
        sessions=[dict(
            schema_version="1.0", tenant_id=tenant_id,
            session=dict(tenant_id=tenant_id, id=session_id),
            conversation=dict(tenant_id=tenant_id, id=conversation_id),
            provider_session_ref=provider_session_ref, status=status,
            case=dict(tenant_id=tenant_id, id=case_id),
        )],
        events=[dict(
            schema_version="1.0", tenant_id=tenant_id, event_id=fixture_id("event"),
            session=dict(tenant_id=tenant_id, id=session_id), case=dict(tenant_id=tenant_id, id=case_id),
            sequence=1, aggregate_version=1, channel_sequence=1,
            occurred_at="2026-12-21T08:00:00Z", received_at="2026-12-21T08:00:00Z",
            causation_id=None, correlation_id=fixture_id("correlation"),
            actor=dict(actor_kind="CUSTOMER", actor_id=fixture_id("actor")),
            visibility="traveler_visible", event_type="INBOUND_MESSAGE",
            producer="test-fixture", source_event_id="history-seed",
            content_hash="0" * 64, content_ref=None, retention="METADATA_ONLY",
        )],
    )


def _start_ringing_transfer(conn, tenant_id: str, case_factory, *, voice: VoiceService | None = None) -> dict:
    """以正式 VoiceService 建立 ACTIVE 會話、轉接到 RINGING，回傳可重讀的鍵值。"""
    case_id = case_factory(tenant_id)
    voice = voice or VoiceService(transfer_destinations={"desk"})
    provider_session_ref = _uuid()
    with db.tenant_transaction(conn, tenant_id):
        session = voice.create_session(
            conn, tenant_id=tenant_id, case_id=case_id, transport="WEBRTC",
            provider_session_ref=provider_session_ref, recording_policy={}, recording_notice_given=False,
        )
        scope = dict(tenant_id=tenant_id, session_id=session["id"])
        voice.start_session(conn, **scope)
        transfer_id = voice.request_transfer(conn, **scope, destination_ref="desk")
        voice.apply_transfer_result(conn, tenant_id=tenant_id, transfer_id=transfer_id, status="RINGING",
                                    provider_result_ref="ring")
    return dict(voice=voice, case_id=case_id, session_id=session["id"], transfer_id=transfer_id)


def _read(conn, tenant_id: str, transfer_id: str):
    with db.tenant_transaction(conn, tenant_id):
        return read_transfer_connection_evidence(conn, tenant_id=tenant_id, transfer_id=transfer_id)


def _project(conn, tenant_id: str, ctx: dict, *evidences):
    with db.tenant_transaction(conn, tenant_id):
        session = voice_repository.get_session(conn, tenant_id=tenant_id, session_id=ctx["session_id"])
    thread = _voice_thread(
        tenant_id=tenant_id, case_id=ctx["case_id"], session_id=session["id"],
        provider_session_ref=session["provider_session_ref"], status=session["status"],
    )
    projection = project_workbench_timeline(
        thread, viewer=_viewer(tenant_id), environment="MOCK", now=_now(conn, tenant_id),
        connection_evidences=evidences,
    )
    item, = projection["sessions"]
    assert item["session_id"] == session["id"]
    return item


@pytest.mark.parametrize("status,ref", [("RINGING", "ring"), ("FAILED", "no-answer")])
def test_pending_and_failed_transfers_never_verify(conn, tenant_a, case_factory, status, ref):
    """V1-AT：RINGING（未接）與 FAILED（未接通）都不是可信接通歷史。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    if status != "RINGING":
        with db.tenant_transaction(conn, tenant_a):
            ctx["voice"].apply_transfer_result(
                conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"], status=status, provider_result_ref=ref,
            )
    evidence = _read(conn, tenant_a, ctx["transfer_id"])
    assert evidence.verified is False
    assert evidence.evidence_ref is None
    assert evidence.provider_result_ref is None
    assert evidence.connected_at is None


@pytest.mark.parametrize("provider_result_ref", [None, "   "])
def test_connected_with_blank_receipt_never_verifies(conn, tenant_a, case_factory, provider_result_ref):
    """V1-AT：CONNECTED 但供應商結果空白，不能把 session CLOSED 當成可信接通。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        ctx["voice"].apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"], status="CONNECTED",
            provider_result_ref=provider_result_ref,
        )
    evidence = _read(conn, tenant_a, ctx["transfer_id"])
    assert evidence.verified is False
    assert evidence.evidence_ref is None


def test_trusted_closed_history_round_trips_and_replay_is_single_result(conn, tenant_a, case_factory):
    """驗收：正式入口可信證據接回工作台投影，CLOSED 不顯示為目前仍連線；重播只產生一筆結果。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        assert ctx["voice"].apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"], status="CONNECTED",
            provider_result_ref="answered",
        ) == {"status": "CONNECTED", "provider_result_ref": "answered"}

    evidence = _read(conn, tenant_a, ctx["transfer_id"])
    assert evidence.verified is True
    assert evidence.evidence_ref == {"tenant_id": tenant_a, "id": ctx["transfer_id"]}
    assert evidence.provider_result_ref == "answered"
    assert evidence.connected_at is not None

    item = _project(conn, tenant_a, ctx, evidence)
    assert item["connection_status"] == "CLOSED"
    assert item["connected_confirmed"] is False
    assert item["connected_evidence_ref"] == evidence.evidence_ref
    assert item["provider_result_ref"] == "answered"
    assert item["connected_at"] == evidence.connected_at

    # 冪等重播同一筆終態收據：正式 service 不補發第二筆事件，重讀仍只產生一筆
    # 一致的可信結果，不會因重送而變成多筆或改變證據內容。
    with db.tenant_transaction(conn, tenant_a):
        assert ctx["voice"].apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"], status="CONNECTED",
            provider_result_ref="answered",
        ) == {"status": "CONNECTED", "provider_result_ref": "answered"}
    replayed = _read(conn, tenant_a, ctx["transfer_id"])
    assert replayed == evidence
    assert _project(conn, tenant_a, ctx, replayed) == item


def test_human_takeover_before_transfer_still_verifies_without_claiming_takeover(conn, tenant_a, case_factory):
    """接通證據與 Case 接管結果各自獨立：owner 已換人時 verified 仍為 True，不代表這次轉接接管成功。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        case_repository.take_over_ownership(
            conn, tenant_id=tenant_a, case_id=ctx["case_id"], new_owner=HUMAN_DESK,
        )
        ctx["voice"].apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"], status="CONNECTED",
            provider_result_ref="answered",
        )
        case = case_repository.get_case(conn, tenant_id=tenant_a, case_id=ctx["case_id"])
    assert case["current_owner"] == HUMAN_DESK

    evidence = _read(conn, tenant_a, ctx["transfer_id"])
    assert evidence.verified is True
    item = _project(conn, tenant_a, ctx, evidence)
    assert item["connection_status"] == "CLOSED"
    assert item["connected_confirmed"] is False
    assert item["connected_evidence_ref"] == evidence.evidence_ref


def test_cross_tenant_transfer_id_never_verifies(conn, tenant_a, tenant_b, case_factory):
    """跨租戶資料一律不可信：以 tenant_b 讀 tenant_a 的 transfer_id 只得到未驗證空值。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        ctx["voice"].apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"], status="CONNECTED",
            provider_result_ref="answered",
        )
    foreign = _read(conn, tenant_b, ctx["transfer_id"])
    assert foreign.verified is False
    assert foreign.evidence_ref is None
    assert foreign.provider_result_ref is None


def test_future_occurred_at_never_verifies(conn, tenant_a, case_factory):
    """時間超前（事件發生時間晚於資料庫目前時鐘）不可信。"""
    future_clock = lambda: datetime.now(timezone.utc) + timedelta(days=1)
    voice = VoiceService(transfer_destinations={"desk"}, clock=future_clock)
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory, voice=voice)
    with db.tenant_transaction(conn, tenant_a):
        voice.apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"], status="CONNECTED",
            provider_result_ref="answered",
        )
    evidence = _read(conn, tenant_a, ctx["transfer_id"])
    assert evidence.verified is False
    assert evidence.evidence_ref is None


def test_unknown_transfer_id_never_verifies(conn, tenant_a):
    """不存在的 transfer_id 與跨租戶資料回傳相同的未驗證空值，不洩漏存在與否。"""
    evidence = _read(conn, tenant_a, _uuid())
    assert evidence.verified is False
    assert evidence.evidence_ref is None


def test_tenant_transaction_and_tenant_id_are_required(conn, tenant_a, tenant_b, case_factory):
    """沒有既有 tenant transaction、或傳入的 tenant_id 與已釘選的租戶不符都須拒絕。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with pytest.raises(ValueError, match="caller tenant transaction required"):
        read_transfer_connection_evidence(conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"])
    with db.tenant_transaction(conn, tenant_a):
        with pytest.raises(ValueError, match="tenant mismatch"):
            read_transfer_connection_evidence(conn, tenant_id=tenant_b, transfer_id=ctx["transfer_id"])


@pytest.mark.parametrize("fault", [
    "missing", "schema", "snapshot", "reversed", "correlation", "session_id", "case_id",
    "ownership", "boolean", "future_revision",
])
def test_inconsistent_first_event_never_verifies(conn, tenant_a, case_factory, fault):
    """先建立非零快照及更新的 Case，再於首次附加時製造單一不一致。"""
    case_id = case_factory(tenant_a)
    with db.tenant_transaction(conn, tenant_a):
        initial = case_repository.take_over_ownership(
            conn, tenant_id=tenant_a, case_id=case_id,
            new_owner={"actor_kind": "AI_AGENT", "actor_id": _uuid()},
        )
    ctx = _start_ringing_transfer(conn, tenant_a, lambda _: case_id)
    with db.tenant_transaction(conn, tenant_a):
        current = case_repository.take_over_ownership(
            conn, tenant_id=tenant_a, case_id=case_id, new_owner=HUMAN_DESK,
        )
        result = voice_repository.set_transfer_status(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"],
            status="CONNECTED", provider_result_ref="answered",
        )
        assert result["changed"] and not result["can_transfer_case"]
        assert 0 < initial == result["case_owner_revision"] < current == result["owner_revision"]
        payload = dict(case_id=case_id, session_id=ctx["session_id"], ownership="SKIPPED_OWNER_CHANGED",
                       case_owner_revision=initial, owner_revision=current)
        if fault == "snapshot":
            payload["case_owner_revision"] = initial - 1
        elif fault == "reversed":
            payload["owner_revision"] = initial - 1
        elif fault in ("session_id", "case_id"):
            payload[fault] = _uuid()
        elif fault == "ownership":
            payload["ownership"] = "TRANSFERRED"
        elif fault == "boolean":
            payload["case_owner_revision"] = True
        elif fault == "future_revision":
            payload["owner_revision"] = current + 1
        if fault != "missing":
            outbox_inbox_repository.append_outbox_event(
                conn, tenant_id=tenant_a, event_id=_uuid(), aggregate_type="VoiceTransfer",
                aggregate_id=ctx["transfer_id"], sequence=1, event_type="VoiceTransferConnected",
                schema_version="2" if fault == "schema" else "1",
                correlation_id=_uuid() if fault == "correlation" else ctx["session_id"],
                occurred_at=datetime.now(timezone.utc).isoformat(), payload=payload,
            )
    evidence = _read(conn, tenant_a, ctx["transfer_id"])
    assert not evidence.verified
    assert evidence.evidence_ref is evidence.provider_result_ref is evidence.connected_at is None


def test_duplicate_connected_event_never_verifies(conn, tenant_a, case_factory):
    """同一筆轉接出現超過一筆 VoiceTransferConnected 事件（缺漏／重複的另一面）
    無法核對為單一可信結果，一律不採信任一筆。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        ctx["voice"].apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"], status="CONNECTED",
            provider_result_ref="answered",
        )
        (payload,) = conn.execute(
            """SELECT payload FROM outbox_event WHERE tenant_id = %s AND aggregate_type = 'VoiceTransfer'
               AND aggregate_id = %s AND event_type = 'VoiceTransferConnected'""",
            (tenant_a, ctx["transfer_id"]),
        ).fetchone()
        outbox_inbox_repository.append_outbox_event(
            conn, tenant_id=tenant_a, event_id=_uuid(), aggregate_type="VoiceTransfer",
            aggregate_id=ctx["transfer_id"], sequence=2, event_type="VoiceTransferConnected",
            schema_version="1", correlation_id=ctx["session_id"],
            occurred_at=datetime.now(timezone.utc).isoformat(), payload=payload,
        )
    duplicated = _read(conn, tenant_a, ctx["transfer_id"])
    assert duplicated.verified is False
    assert duplicated.evidence_ref is None


def test_gateway_handback_preserves_only_history(call):
    """真實 GatewayStore.handback 更新同一 session，快取與重讀都不得變成即時連線。"""
    gateway, route = call
    b = route.binding
    args = (b.tenant_id, b.provider_ref)
    x = {"store": b.tenant_id}
    thread = ref(x, b.thread_id)
    bridge = _uuid()
    with gateway.store.control(route) as (conn, _):
        _, case = voice_repository.lock_session_and_case(conn, **route.local())
        owner = case["current_owner"]
        actor = conn.execute("SELECT current_setting('app.actor_id')").fetchone()[0]
        lease = dict(schema_version="1.1", tenant_id=b.tenant_id, thread=thread, owner=ref(x, owner["actor_id"]),
                     owner_epoch=1, state="AI_ACTIVE", handoff_attempt=None, accepted_evidence=None,
                     connected_evidence=None, expires_at="2099-01-01T00:00:00Z")
        append_lease(conn, lease, expected_epoch=0)
    transfer = gateway.request_transfer(*args, "desk")
    gateway.transfer_result(*args, transfer.transfer_id, TransferState.RINGING)
    with gateway.store.control(route) as (conn, _):
        local = gateway.store.transfer_id(conn, route, transfer.transfer_id)
        request = LeaseEvent(thread=thread, event_id=_uuid(), kind="REQUEST", expected_epoch=1, attempt=ref(x, local))
        apply_thread_event(conn, request)
        claim = replace(request, event_id=_uuid(), kind="CLAIM", expected_epoch=2, source="PBX",
                        actor=ref(x, actor), accepted_evidence=ref(x, _uuid()), connected_evidence=ref(x, bridge))
        proof = dict(thread=thread, attempt=claim.attempt, actor=claim.actor, expected_epoch=2,
                     accepted=claim.accepted_evidence, connected=claim.connected_evidence, outcome="BRIDGED")
        apply_thread_event(conn, claim, read_evidence=lambda *_: proof)
    gateway.transfer_result(*args, transfer.transfer_id, TransferState.BRIDGED_CONNECTED, connected_ref=bridge)
    ctx = dict(session_id=route.session_id, case_id=b.case_id)
    with gateway.store.transaction(route) as conn:
        before = read_transfer_connection_evidence(conn, tenant_id=b.tenant_id, transfer_id=local)
        assert before.verified and before.provider_result_ref == bridge
        assert _project(conn, b.tenant_id, ctx, before)["connection_status"] == "CLOSED"

    gateway.resolve = lambda *_: replace(route, owner_epoch=2)
    gateway.store.resume_reader = lambda *_: ref(x, _uuid())
    gateway.release(*args, transfer.transfer_id)
    with gateway.store.transaction(route) as conn:
        replay = gateway.store.voice.apply_transfer_result(
            conn, tenant_id=b.tenant_id, transfer_id=local, status="CONNECTED", provider_result_ref=bridge,
        )
        assert replay["provider_result_ref"] == bridge
        after = read_transfer_connection_evidence(conn, tenant_id=b.tenant_id, transfer_id=local)
        assert after == before
        item = _project(conn, b.tenant_id, ctx, before, after)
        assert item["raw_status"] == "ACTIVE" and item["connection_status"] == "UNKNOWN"
        assert not item["connected_confirmed"]
        assert item["connected_evidence_ref"] == before.evidence_ref
        assert item["connected_at"] == before.connected_at and item["provider_result_ref"] == bridge
