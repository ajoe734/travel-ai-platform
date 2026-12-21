"""FV1-ACCEPT-CROSS / UCV-AT-007，FV1-ACCEPT-CROSS-DEV-5 接續 #369、#394、#400。

正式 migration 與 app_role 由 tests/db/conftest.py 提供。只有 Thread 外殼及
供應商回覆為合成資料。#364 的租戶統計不提供逐筆 verified，不能拿來簽發證據。
接回點為 VoiceTransferConnected → 工作台歷史收據，見 test_history_receipt_gap。
真實電話、同 Thread 真人活動與 AI 禁言仍由原卡驗收。
"""
from uuid import UUID, uuid4, uuid5

import pytest

from db.repository import case_repository, db, voice_repository
from services.conversations.timeline_projection import (
    ConnectionEvidence,
    TimelineAccessError,
    ViewerAccess,
    project_workbench_timeline,
)
from services.conversations.transfer_evidence import read_transfer_connection_evidence
from services.ops.transfer_metrics import measure_transfer_metrics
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
    # 同一會話重播沿用原 Thread 與事件識別，讓整筆投影可比對。
    def fixture_id(name):
        return str(uuid5(UUID(session_id), name))

    conversation_id = fixture_id("conversation")
    account_id = fixture_id("account")
    return dict(
        schema_version="1.0",
        tenant_id=tenant_id,
        thread=dict(tenant_id=tenant_id, id=fixture_id("thread")),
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
            schema_version="1.0", tenant_id=tenant_id, event_id=fixture_id("event_id"),
            session=dict(tenant_id=tenant_id, id=session_id), case=dict(tenant_id=tenant_id, id=case_id),
            sequence=1, aggregate_version=1, channel_sequence=1,
            occurred_at="2026-12-21T08:00:00Z", received_at="2026-12-21T08:00:00Z",
            causation_id=None, correlation_id=fixture_id("correlation_id"),
            actor=dict(actor_kind="CUSTOMER", actor_id=fixture_id("actor_id")),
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


def _apply(conn, tenant, ctx, status, ref):
    with db.tenant_transaction(conn, tenant):
        assert ctx["voice"].apply_transfer_result(
            conn, tenant_id=tenant, transfer_id=ctx["transfer_id"],
            status=status, provider_result_ref=ref,
        ) == {"status": status, "provider_result_ref": ref}


def _snapshot(conn, tenant, ctx, status, ref):
    """交易提交後循 transfer 外鍵重讀。由正式讀取器核對事件與歸屬。"""
    with db.tenant_transaction(conn, tenant):
        row = conn.execute(
            """SELECT tenant_id::text, id::text, session_id::text, status, provider_result_ref
               FROM voice_transfer WHERE tenant_id=%s AND id=%s""",
            (tenant, ctx["transfer_id"]),
        ).fetchone()
        assert row == (tenant, ctx["transfer_id"], ctx["session_id"], status, ref)
        tenant_id, transfer_id, session_id, _, _ = row
        session = voice_repository.get_session(conn, tenant_id=tenant_id, session_id=session_id)
        assert (session["tenant_id"], session["id"], session["case_id"], session["provider_session_ref"]) == (
            tenant, ctx["session_id"], ctx["case_id"], ctx["provider_session_ref"],
        )
        case = case_repository.get_case(conn, tenant_id=tenant_id, case_id=session["case_id"])
        events = conn.execute(
            """SELECT id, correlation_id::text, payload, occurred_at FROM outbox_event
               WHERE tenant_id=%s AND aggregate_type='VoiceTransfer' AND aggregate_id=%s
                 AND event_type='VoiceTransferConnected' ORDER BY sequence""",
            (tenant_id, transfer_id),
        ).fetchall()
        metrics = measure_transfer_metrics(conn, tenant_id=tenant_id)
        evidence = read_transfer_connection_evidence(conn, tenant_id=tenant_id, transfer_id=transfer_id)
    return session, case, events, metrics, evidence


def _project(conn, session, *evidences):
    tenant = session["tenant_id"]
    thread = _voice_thread(
        tenant_id=tenant, case_id=session["case_id"], session_id=session["id"],
        provider_session_ref=session["provider_session_ref"], status=session["status"],
    )
    projection = project_workbench_timeline(
        thread, viewer=_viewer(tenant), environment="MOCK", now=_now(conn, tenant),
        connection_evidences=evidences,
    )
    item, = projection["sessions"]
    assert item["session_id"] == session["id"]
    assert item["provider_session_ref"] == session["provider_session_ref"]
    assert item["case"] == {"tenant_id": tenant, "id": session["case_id"]}
    return item


@pytest.mark.parametrize("status,ref,raw,display", [
    ("RINGING", "ring", "TRANSFERRING", "TRANSFERRING"),
    ("FAILED", "no-answer", "ACTIVE", "UNKNOWN"),
    ("CONNECTED", None, "CLOSED", "CLOSED"),
    ("CONNECTED", "  ", "CLOSED", "CLOSED"),
])
def test_no_trusted_connection(conn, tenant_a, case_factory, status, ref, raw, display):
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    if status != "RINGING":
        _apply(conn, tenant_a, ctx, status, ref)
    session, _, events, metrics, evidence = _snapshot(conn, tenant_a, ctx, status, ref)
    assert session["status"] == raw
    assert metrics.connected_transfers == 0
    if status == "CONNECTED":
        assert len(events) == metrics.insufficient_evidence_transfers == 1
    else:
        assert events == []
    assert evidence.verified is False
    # 即使補齊看似有效的欄位，未經查核的輸入也不能確認即時連線或歷史。
    untrusted = ConnectionEvidence(
        tenant_id=tenant_a, session_id=session["id"],
        evidence_ref={"tenant_id": tenant_a, "id": ctx["transfer_id"]},
        provider_result_ref="answered", connected_at="2020-01-01T00:00:00Z",
    )
    for inputs in ((), (evidence,), (untrusted,)):
        item = _project(conn, session, *inputs)
        assert item["connection_status"] == display
        assert item["connected_confirmed"] is False
        assert item["connected_evidence_ref"] is item["provider_result_ref"] is item["connected_at"] is None


def test_foreign_receipt(conn, tenant_a, tenant_b, case_factory):
    local = _start_ringing_transfer(conn, tenant_a, case_factory)
    _apply(conn, tenant_a, local, "FAILED", "no-answer")
    session = _snapshot(conn, tenant_a, local, "FAILED", "no-answer")[0]
    foreign = _start_ringing_transfer(conn, tenant_b, case_factory)
    _apply(conn, tenant_b, foreign, "CONNECTED", "answered")
    _, _, _, metrics, evidence = _snapshot(conn, tenant_b, foreign, "CONNECTED", "answered")
    assert metrics.connected_transfers == 1 and evidence.verified
    with db.tenant_transaction(conn, tenant_a):
        assert conn.execute(
            "SELECT id FROM voice_transfer WHERE tenant_id=%s AND id=%s",
            (tenant_b, foreign["transfer_id"]),
        ).fetchone() is None
        assert conn.execute(
            "SELECT id FROM outbox_event WHERE tenant_id=%s AND aggregate_id=%s",
            (tenant_b, foreign["transfer_id"]),
        ).fetchone() is None
    with pytest.raises(TimelineAccessError, match="connection_evidence tenant_id mismatch"):
        _project(conn, session, evidence)


@pytest.mark.parametrize("human_first", [False, True])
def test_connected_replay_and_ownership(conn, tenant_a, case_factory, human_first):
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    key = dict(tenant_id=tenant_a, case_id=ctx["case_id"])
    with db.tenant_transaction(conn, tenant_a):
        revision = case_repository.get_case(conn, **key)["owner_revision"]
        if human_first:
            assert case_repository.take_over_ownership(
                conn, **key, new_owner=HUMAN_DESK,
            ) == revision + 1
    snapshots = []
    for _ in range(2):
        _apply(conn, tenant_a, ctx, "CONNECTED", "answered")
        session, case, events, metrics, evidence = _snapshot(conn, tenant_a, ctx, "CONNECTED", "answered")
        assert metrics.connected_transfers == 1
        assert session["status"] == "CLOSED"
        (event_id, correlation_id, payload, occurred_at), = events
        assert correlation_id == payload["session_id"] == session["id"]
        assert payload["case_id"] == ctx["case_id"]
        assert payload["case_owner_revision"] == revision
        assert payload["owner_revision"] == revision + int(human_first)
        assert payload["ownership"] == ("SKIPPED_OWNER_CHANGED" if human_first else "TRANSFERRED")
        assert case["owner_revision"] == revision + 1
        assert case["current_owner"] == (HUMAN_DESK if human_first else {
            "actor_kind": "HUMAN_MERCHANT", "actor_id": "transfer:" + ctx["transfer_id"],
        })
        item = _project(conn, session, evidence)
        assert item["connection_status"] == "CLOSED"
        assert item["connected_confirmed"] is False
        assert evidence.verified and item["connected_evidence_ref"] == evidence.evidence_ref
        snapshots.append((event_id, occurred_at, payload, evidence, item))
    assert snapshots[0] == snapshots[1]


def test_history_receipt_gap(conn, tenant_a, case_factory):
    """正式逐筆證據補回 CLOSED 歷史收據，不能確認即時通話。"""
    ctx = _start_ringing_transfer(conn, tenant_a, case_factory)
    _apply(conn, tenant_a, ctx, "CONNECTED", "answered")
    session, _, events, metrics, evidence = _snapshot(conn, tenant_a, ctx, "CONNECTED", "answered")
    assert len(events) == metrics.connected_transfers == 1
    item = _project(conn, session, evidence)
    assert item["connection_status"] == "CLOSED"
    assert item["connected_confirmed"] is False
    assert evidence.verified is True
    assert item["connected_evidence_ref"] == evidence.evidence_ref == {"tenant_id": tenant_a, "id": ctx["transfer_id"]}
    assert item["provider_result_ref"] == evidence.provider_result_ref == "answered"
    assert item["connected_at"] == evidence.connected_at == events[0][3].isoformat()
