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
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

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
    conversation_id = _uuid()
    account_id = _uuid()
    return dict(
        schema_version="1.0", tenant_id=tenant_id, thread=dict(tenant_id=tenant_id, id=_uuid()),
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
            schema_version="1.0", tenant_id=tenant_id, event_id=_uuid(),
            session=dict(tenant_id=tenant_id, id=session_id), case=dict(tenant_id=tenant_id, id=case_id),
            sequence=1, aggregate_version=1, channel_sequence=1,
            occurred_at="2026-12-21T08:00:00Z", received_at="2026-12-21T08:00:00Z",
            causation_id=None, correlation_id=_uuid(),
            actor=dict(actor_kind="CUSTOMER", actor_id=_uuid()),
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


def test_forged_case_owner_revision_mismatch_never_verifies(conn, tenant_a, case_factory):
    """重現反例：event 的 case_owner_revision 與 voice_session 實際持久化的快照不同，
    卻仍落在舊版單純大小判斷（case_owner_revision <= owner_revision <= 目前 Case
    owner_revision）允許的範圍內。正式入口須逐筆比對持久化版本，不能只憑大小關係
    採信；比對不上一律回傳未驗證，不代表接管成功。
    """
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        # 轉接響鈴期間案件被人工搶先接手兩次，讓目前 owner_revision 推進到 2，
        # 但 voice_session.case_owner_revision 快照仍固定在建立 session 當下的 0。
        case_repository.take_over_ownership(conn, tenant_id=tenant_a, case_id=ctx["case_id"], new_owner=HUMAN_DESK)
        case_repository.take_over_ownership(
            conn, tenant_id=tenant_a, case_id=ctx["case_id"],
            new_owner={"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk-agent-2"},
        )
        ctx["voice"].apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"], status="CONNECTED",
            provider_result_ref="answered",
        )

    # 偽造前：正式寫入的事件（case_owner_revision=0, owner_revision=2）與持久化
    # 快照一致，可信。
    assert _read(conn, tenant_a, ctx["transfer_id"]).verified is True

    with db.tenant_transaction(conn, tenant_a):
        # 竄改／損壞事件：宣稱 case_owner_revision=1。對舊版判斷而言
        # 1 <= 2 <= 2 仍然成立，但 voice_session 實際持久化的快照是 0，對不上。
        conn.execute(
            """UPDATE outbox_event SET payload = payload || '{"case_owner_revision": 1}'::jsonb
               WHERE tenant_id = %s AND aggregate_type = 'VoiceTransfer' AND aggregate_id = %s
                 AND event_type = 'VoiceTransferConnected'""",
            (tenant_a, ctx["transfer_id"]),
        )

    forged = _read(conn, tenant_a, ctx["transfer_id"])
    assert forged.verified is False
    assert forged.evidence_ref is None
    assert forged.provider_result_ref is None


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


def test_connected_without_recorded_event_never_verifies(conn, tenant_a, case_factory):
    """voice_transfer 已是終態 CONNECTED 且 session 已 CLOSED，但
    VoiceTransferConnected 事件缺漏（遺失／從未送達 outbox）時，不可冒充歷史。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        ctx["voice"].apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"], status="CONNECTED",
            provider_result_ref="answered",
        )
        conn.execute(
            """DELETE FROM outbox_event WHERE tenant_id = %s AND aggregate_type = 'VoiceTransfer'
               AND aggregate_id = %s AND event_type = 'VoiceTransferConnected'""",
            (tenant_a, ctx["transfer_id"]),
        )
    missing = _read(conn, tenant_a, ctx["transfer_id"])
    assert missing.verified is False
    assert missing.evidence_ref is None
