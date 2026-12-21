"""UCV-AT-007 接通判定：正式轉接收據與工作台投影之間的可信證據核對。

FV1-ACCEPT-CROSS-DEV-3 延伸 #317（tests/db/full_v1_voice/test_connected_receipt_replay.py）
與 #338（tests/db/full_v1_voice/test_redial_transfer_ownership.py）既有的正式轉接寫入路
徑，核對其持久化結果與 services/conversations/timeline_projection.project_workbench_timeline
之間的對應關係。本檔只新增獨立可驗的工作台投影核對，不代行 FV1-ACCEPT-CROSS 原卡的外部
驗收，也不改寫原卡候選；完成後交回原卡與接回位置。

全程使用正式 migration（db/migrate.py，由 tests/db/conftest.py 的 session fixture 執行）、
app_role 連線（db.repository.db.connect）與 VoiceService 寫入；轉接收據、outbox 事件與案
件歸屬一律由本檔以既有授權（app_role 的 SELECT 權限、RLS）重讀 voice_transfer、
voice_session、outbox_event 與 case_record 取得，不自行推定已接通，也不複製或改寫正式
判定邏輯。

已核對且本檔據以設計斷言的真實邊界（非測試缺陷）：
- ``services.voice.service.VoiceService.apply_transfer_result`` 在 CONNECTED 時一律把
  AI 會話（voice_session）轉為 CLOSED（不論案件當時由誰持有）；此邊界已由
  test_redial_transfer_ownership.py／test_connected_receipt_replay.py 的既有斷言核對。
  因此 ``project_workbench_timeline`` 的 per-session ``connection_status`` 永遠不會對這
  個原 AI 會話顯示字面 "CONNECTED"（該欄位要求 ``raw_status == "ACTIVE"``）。本檔驗證的
  是可獨立核對的不變量：同一筆收據重播只留下同一個 outbox 事件、工作台投影不重複、不誤
  判，以及接通事實（``ConnectionEvidence``）與案件歸屬結果（``case_record``）彼此不會混
  淆或互相覆寫——而不是宣稱這個既有 AI 會話本身會被投影為已接通。
- ``project_workbench_timeline`` 全盤信任呼叫端提供的 ``ConnectionEvidence``（模組文件：
  「服務端已查核的會話實際接通證據」），不會回頭比對 ``voice_transfer.status``。本檔以
  「嚴格依實際重讀的 status/provider_result_ref 組裝證據」作為測試內唯一組裝規則；正式
  HTTP／工作台入口（母卡 FV1-INTERACTION-TIMELINE）尚未落地對應的正式組裝器，仍是待補的
  相依缺口，不在本卡 write_scope 內新增生產程式碼。
"""
from uuid import uuid4

import pytest

from db.repository import case_repository, db, voice_repository
from services.conversations.timeline_projection import (
    ConnectionEvidence,
    TimelineAccessError,
    ViewerAccess,
    project_workbench_timeline,
)
from services.voice.service import VoiceService

HUMAN_DESK = {"actor_kind": "HUMAN_MERCHANT", "actor_id": "desk-agent"}


def _uuid() -> str:
    return str(uuid4())


def _viewer(tenant_id: str) -> ViewerAccess:
    return ViewerAccess(
        tenant_id=tenant_id,
        viewer_id=_uuid(),
        viewer_kind="EMPLOYEE",
        can_read=True,
        allowed_visibilities=frozenset({"traveler_visible", "internal", "restricted"}),
        can_view_internal_notes=True,
        can_view_pii=True,
        can_view_transcript=True,
    )


def _now(conn, tenant_id: str) -> str:
    """以 PG 自身時鐘取得安全的投影 now，避免測試主機與 DB 主機時鐘漂移。"""
    with db.tenant_transaction(conn, tenant_id):
        ts = conn.execute("SELECT clock_timestamp() + interval '5 minutes'").fetchone()[0]
    return ts.isoformat()


def _voice_thread(*, tenant_id: str, case_id: str, session_id: str,
                  provider_session_ref: str, status: str) -> dict:
    """最小合法 1.0 主線：單一 VOICE session，狀態欄位取自正式重讀的 voice_session.status。

    conversation/account 參照僅為投影 schema 要求的結構填充，與本卡驗證的轉接事實
    （tenant、session、transfer、provider_result_ref）無關，不冒充任何額外證據。
    """
    conversation_id = _uuid()
    account_id = _uuid()
    return dict(
        schema_version="1.0",
        tenant_id=tenant_id,
        thread=dict(tenant_id=tenant_id, id=_uuid()),
        revision=1,
        environment="MOCK",
        cases=[dict(tenant_id=tenant_id, id=case_id)],
        conversations=[dict(
            schema_version="1.0", tenant_id=tenant_id,
            conversation=dict(tenant_id=tenant_id, id=conversation_id),
            channel_type="VOICE", external_ref="voice-evidence-thread",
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
            producer="test-fixture", source_event_id="evidence-seed",
            content_hash="0" * 64, content_ref=None, retention="METADATA_ONLY",
        )],
    )


def _start_ringing_transfer(conn, tenant_id: str, case_factory) -> dict:
    """以正式 VoiceService 建立 ACTIVE 會話、轉接到 RINGING，回傳可重讀的鍵值。"""
    case_id = case_factory(tenant_id)
    voice = VoiceService(transfer_destinations={"desk"})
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
    return dict(voice=voice, case_id=case_id, session_id=session["id"], transfer_id=transfer_id,
               provider_session_ref=provider_session_ref)


def _read_transfer(conn, *, tenant_id: str, transfer_id: str):
    """呼叫端須已持有開啟的 tenant_transaction。"""
    row = conn.execute(
        "SELECT status, provider_result_ref, updated_at FROM voice_transfer WHERE tenant_id=%s AND id=%s",
        (tenant_id, transfer_id),
    ).fetchone()
    assert row is not None, "voice_transfer row must exist after a formal VoiceService write"
    return row


def _count_connected_events(conn, *, tenant_id: str, transfer_id: str) -> int:
    return conn.execute(
        """SELECT count(*) FROM outbox_event
           WHERE tenant_id=%s AND aggregate_type='VoiceTransfer' AND aggregate_id=%s
             AND event_type='VoiceTransferConnected'""",
        (tenant_id, transfer_id),
    ).fetchone()[0]


def _evidence_from_transfer(*, tenant_id: str, session_id: str, transfer_id: str, status: str,
                            provider_result_ref: str | None, updated_at) -> ConnectionEvidence:
    """唯一的測試內組裝規則：只有重讀到的 status 真的是 CONNECTED 且回執非空白才標記 verified。"""
    verified = status == "CONNECTED" and isinstance(provider_result_ref, str) and bool(provider_result_ref.strip())
    return ConnectionEvidence(
        tenant_id=tenant_id, session_id=session_id,
        evidence_ref=dict(tenant_id=tenant_id, id=transfer_id),
        provider_result_ref=provider_result_ref,
        connected_at=updated_at.isoformat() if updated_at is not None else None,
        verified=verified,
    )


def test_ringing_transfer_not_shown_as_connected(conn, tenant_a, case_factory):
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        raw_status = voice_repository.get_session(conn, tenant_id=tenant_a, session_id=ctx["session_id"])["status"]
        status, ref, updated_at = _read_transfer(conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"])
    assert raw_status == "TRANSFERRING"
    assert status == "RINGING"

    thread = _voice_thread(tenant_id=tenant_a, case_id=ctx["case_id"], session_id=ctx["session_id"],
                           provider_session_ref=ctx["provider_session_ref"], status=raw_status)
    evidence = _evidence_from_transfer(tenant_id=tenant_a, session_id=ctx["session_id"],
                                       transfer_id=ctx["transfer_id"], status=status,
                                       provider_result_ref=ref, updated_at=updated_at)
    projection = project_workbench_timeline(
        thread, viewer=_viewer(tenant_a), environment="MOCK", now=_now(conn, tenant_a),
        connection_evidences=[evidence],
    )
    session_projection = projection["sessions"][0]
    assert session_projection["connection_status"] == "TRANSFERRING"
    assert session_projection["connected_confirmed"] is False


@pytest.mark.parametrize("variant", ["no_evidence", "unverified", "missing_evidence_ref", "blank_provider_ref"])
def test_failed_transfer_evidence_variants_never_show_connected(conn, tenant_a, case_factory, variant):
    """轉接失敗後會話恢復 ACTIVE；即使證據組裝不嚴謹，也不得因此誤判已接通。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        ctx["voice"].apply_transfer_result(conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"],
                                           status="FAILED", provider_result_ref="no-answer")
        raw_status = voice_repository.get_session(conn, tenant_id=tenant_a, session_id=ctx["session_id"])["status"]
        status, ref, updated_at = _read_transfer(conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"])
    assert raw_status == "ACTIVE"
    assert status == "FAILED"

    now = _now(conn, tenant_a)
    if variant == "no_evidence":
        evidences = []
    elif variant == "unverified":
        evidences = [ConnectionEvidence(
            tenant_id=tenant_a, session_id=ctx["session_id"],
            evidence_ref=dict(tenant_id=tenant_a, id=ctx["transfer_id"]),
            provider_result_ref=ref, connected_at=now, verified=False,
        )]
    elif variant == "missing_evidence_ref":
        evidences = [ConnectionEvidence(
            tenant_id=tenant_a, session_id=ctx["session_id"], evidence_ref=None,
            provider_result_ref=ref, connected_at=now, verified=True,
        )]
    else:
        evidences = [ConnectionEvidence(
            tenant_id=tenant_a, session_id=ctx["session_id"],
            evidence_ref=dict(tenant_id=tenant_a, id=ctx["transfer_id"]),
            provider_result_ref="", connected_at=now, verified=True,
        )]

    thread = _voice_thread(tenant_id=tenant_a, case_id=ctx["case_id"], session_id=ctx["session_id"],
                           provider_session_ref=ctx["provider_session_ref"], status=raw_status)
    projection = project_workbench_timeline(
        thread, viewer=_viewer(tenant_a), environment="MOCK", now=now, connection_evidences=evidences,
    )
    session_projection = projection["sessions"][0]
    assert session_projection["connection_status"] == "UNKNOWN"
    assert session_projection["connected_confirmed"] is False


def test_other_tenant_connection_evidence_is_rejected(conn, tenant_a, tenant_b, case_factory):
    """其他租戶的轉接資料不得混入本租戶投影，即使 session_id／transfer_id 字面相同。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        ctx["voice"].apply_transfer_result(conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"],
                                           status="CONNECTED", provider_result_ref="answered")
        raw_status = voice_repository.get_session(conn, tenant_id=tenant_a, session_id=ctx["session_id"])["status"]
        status, ref, updated_at = _read_transfer(conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"])
    assert raw_status == "CLOSED"

    foreign_evidence = _evidence_from_transfer(tenant_id=tenant_b, session_id=ctx["session_id"],
                                               transfer_id=ctx["transfer_id"], status=status,
                                               provider_result_ref=ref, updated_at=updated_at)
    thread = _voice_thread(tenant_id=tenant_a, case_id=ctx["case_id"], session_id=ctx["session_id"],
                           provider_session_ref=ctx["provider_session_ref"], status=raw_status)
    with pytest.raises(TimelineAccessError, match="tenant_id mismatch"):
        project_workbench_timeline(
            thread, viewer=_viewer(tenant_a), environment="MOCK", now=_now(conn, tenant_a),
            connection_evidences=[foreign_evidence],
        )


def test_connected_replay_keeps_single_receipt_and_consistent_projection(conn, tenant_a, case_factory):
    """同一筆 CONNECTED 收據重播兩次，只留下一筆 outbox 事件，且重讀出的證據與投影完全一致。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    evidences, raw_statuses = [], []
    for _ in range(2):
        with db.tenant_transaction(conn, tenant_a):
            outcome = ctx["voice"].apply_transfer_result(
                conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"],
                status="CONNECTED", provider_result_ref="answered",
            )
            event_count = _count_connected_events(conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"])
            status, ref, updated_at = _read_transfer(conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"])
            raw_status = voice_repository.get_session(conn, tenant_id=tenant_a, session_id=ctx["session_id"])["status"]
        assert outcome == {"status": "CONNECTED", "provider_result_ref": "answered"}
        assert event_count == 1
        evidences.append(_evidence_from_transfer(tenant_id=tenant_a, session_id=ctx["session_id"],
                                                 transfer_id=ctx["transfer_id"], status=status,
                                                 provider_result_ref=ref, updated_at=updated_at))
        raw_statuses.append(raw_status)

    # 重播未更動 voice_transfer（set_transfer_status 對已終結狀態是 no-op），收據逐欄完全相同。
    assert evidences[0] == evidences[1]
    assert raw_statuses == ["CLOSED", "CLOSED"]

    viewer = _viewer(tenant_a)
    now = _now(conn, tenant_a)
    thread = _voice_thread(tenant_id=tenant_a, case_id=ctx["case_id"], session_id=ctx["session_id"],
                           provider_session_ref=ctx["provider_session_ref"], status=raw_statuses[0])
    projections = [
        project_workbench_timeline(thread, viewer=viewer, environment="MOCK", now=now,
                                   connection_evidences=[evidence])
        for evidence in evidences
    ]
    assert len(projections[0]["sessions"]) == len(projections[1]["sessions"]) == 1
    assert projections[0]["sessions"] == projections[1]["sessions"]
    assert projections[0]["sessions"][0]["session_id"] == ctx["session_id"]


def test_owner_change_before_connect_preserves_ownership_and_connection_fact(conn, tenant_a, case_factory):
    """真人在接通前已接手案件時，接手結果保留既有歸屬，接通事實仍可獨立、可信地核對。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    with db.tenant_transaction(conn, tenant_a):
        handoff_revision = case_repository.take_over_ownership(
            conn, tenant_id=tenant_a, case_id=ctx["case_id"], new_owner=HUMAN_DESK,
        )
        outcome = ctx["voice"].apply_transfer_result(
            conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"],
            status="CONNECTED", provider_result_ref="answered",
        )
        case_after = case_repository.get_case(conn, tenant_id=tenant_a, case_id=ctx["case_id"])
        status, ref, updated_at = _read_transfer(conn, tenant_id=tenant_a, transfer_id=ctx["transfer_id"])
        ownership_payloads = [row[0]["ownership"] for row in conn.execute(
            """SELECT payload FROM outbox_event WHERE tenant_id=%s AND aggregate_type='VoiceTransfer'
               AND aggregate_id=%s AND event_type='VoiceTransferConnected'""",
            (tenant_a, ctx["transfer_id"]),
        ).fetchall()]
        raw_status = voice_repository.get_session(conn, tenant_id=tenant_a, session_id=ctx["session_id"])["status"]

    assert outcome == {"status": "CONNECTED", "provider_result_ref": "answered"}
    # 接手結果：真人接手早於接通，案件歸屬與版次保持接手當時的狀態，不被連線事件改寫。
    assert case_after["current_owner"] == HUMAN_DESK
    assert case_after["owner_revision"] == handoff_revision
    assert ownership_payloads == ["SKIPPED_OWNER_CHANGED"]
    assert raw_status == "CLOSED"

    # 接通事實：即使案件早已轉手，正式回執仍可獨立、可信地重讀為已驗證接通。
    evidence = _evidence_from_transfer(tenant_id=tenant_a, session_id=ctx["session_id"],
                                       transfer_id=ctx["transfer_id"], status=status,
                                       provider_result_ref=ref, updated_at=updated_at)
    assert evidence.verified is True
    assert evidence.provider_result_ref == "answered"

    thread = _voice_thread(tenant_id=tenant_a, case_id=ctx["case_id"], session_id=ctx["session_id"],
                           provider_session_ref=ctx["provider_session_ref"], status=raw_status)
    projection = project_workbench_timeline(
        thread, viewer=_viewer(tenant_a), environment="MOCK", now=_now(conn, tenant_a),
        connection_evidences=[evidence],
    )
    session_projection = projection["sessions"][0]
    assert session_projection["session_id"] == ctx["session_id"]
    # 原 AI 會話如預期關閉；工作台投影不得把既有真人歸屬誤讀成本次轉接造成的新接手。
    assert session_projection["connection_status"] == "CLOSED"
