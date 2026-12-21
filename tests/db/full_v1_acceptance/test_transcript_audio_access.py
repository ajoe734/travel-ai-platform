"""FV1-ACCEPT-CROSS / UCV-AT-009，開發卡 FV1-ACCEPT-CROSS-DEV-4。

正式 migration 與 app_role 由 tests/db/conftest.py 提供。VOICE session（含
recording_status／recording_policy）、voice_turn 與 TRANSCRIPT 事件皆為正式
repository 寫入，經新連線重讀後才用於核對 tenant_id 與事件內容。目前正式 schema
未有專屬的錄音同意或音檔儲存表（db/migrations 無 consent_ref／audio_ref 欄位，
對齊 docs/sd/voice-gateway-boundary.md 的 UCV-AT-009 現況：僅離線契約／loopback
驗證，尚未接通真實供應商媒體），因此 RecordingAccess 的
recording_consent_ref／audio_ref／allowed_purposes／expires_at 為明確標示的
合成授權輸入；recording_status 與 recording_policy 一律取自重讀的 voice_session
列，不自行填造正式收據。

參照：
- tests/db/full_v1_schema/test_thread.py::test_rebuild_and_revoke
  （VOICE + TRANSCRIPT 寫入、跨連線重讀、跨租戶隔離）
- tests/db/full_v1_conversations/test_inbound_receipt.py::
  test_shared_projection_orders_late_voice_and_quarantines_changed_capture
  （晚到逐字稿、DUPLICATE／CONFLICT 重播語意）
- tests/full_v1/workbench/test_timeline_projection.py::
  test_transcript_visible_recording_access_matrix（同一分權矩陣的離線版本）
- tests/db/full_v1_acceptance/test_transfer_timeline_evidence.py（本卡沿用的
  PG 持久化 + 新連線重讀 + project_workbench_timeline 驗收寫法）

本檔只新增上列既有流程涵蓋範圍內的 PG 驗證，不代行真實電話、正式音檔儲存或供應商
同意收據的外部驗收；那些項目仍留在原卡 FV1-ACCEPT-CROSS。沒有 PG 可用時由
tests/db/conftest.py 的既有機制整批 skip，不在本檔另建略過清單。
"""
from __future__ import annotations

import pytest

from db.repository import conversation_repository as repo, db, full_v1, voice_repository
from services.conversations.timeline_projection import (
    RecordingAccess,
    TimelineAccessError,
    ViewerAccess,
    project_workbench_timeline,
)
from tests.db.full_v1_schema.test_thread import inbound, ref, stores, uid

RECORDING_POLICY = {"recording": True, "notice_version": "2026-12-v1"}


def _voice_room(conn, x, thread):
    """建立已完成同意通知並正在錄音的 VOICE session，不沿用 room() 的空白政策。"""
    sid, account, conversation = uid(), uid(), uid()
    conn.execute("INSERT INTO source_account VALUES (%s,%s,%s,%s)", (x["store"], account, uid(), "VOICE"))
    voice_repository.create_session(
        conn, tenant_id=x["store"], session_id=sid, case_id=x["case"], transport="WEBRTC",
        provider_session_ref=sid, recording_policy=RECORDING_POLICY,
        recording_status="NOT_REQUESTED", case_owner_revision=0,
    )
    voice_repository.apply_session_command(conn, tenant_id=x["store"], session_id=sid, command="start")
    voice_repository.set_recording_status(conn, tenant_id=x["store"], session_id=sid, status="NOTICE_GIVEN")
    voice_repository.set_recording_status(conn, tenant_id=x["store"], session_id=sid, status="RECORDING")
    repo.register_session(
        conn, thread_id=thread, conversation_id=conversation, session_id=sid, account_id=account,
        channel="VOICE", external_ref=conversation, provider_ref=sid, case_ids=[x["case"]],
        session_case=x["case"],
    )
    return sid, account, conversation


def _persist_transcript(conn, x, thread):
    """正式寫入 VOICE session、voice_turn 與單一 TRANSCRIPT 事件，回傳可重讀鍵值。"""
    sid, account, conversation = _voice_room(conn, x, thread)
    turn_id = uid()
    voice_repository.append_turn(
        conn, tenant_id=x["store"], turn_id=turn_id, session_id=sid, demand_revision=1,
        status="FINAL", transcript_ref="offline-asr-fixture",
    )
    event = dict(
        inbound(x, sid, 1), event_type="TRANSCRIPT", visibility="restricted",
        segment=dict(
            schema_version="1.0", tenant_id=x["store"], turn=ref(x, turn_id), sequence=1,
            start_ms=0, end_ms=1200, confidence=0.91, language="zh-TW",
        ),
    )
    args = dict(thread_id=thread, account_id=account, expected_revision=0, event=event)
    assert repo.append_event(conn, **args) == "CREATED"
    assert repo.append_event(conn, **args) == "DUPLICATE"
    assert conn.execute(
        "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
        (x["store"], thread),
    ).fetchone() == (1,)
    return dict(sid=sid, account=account, conversation=conversation, turn_id=turn_id, event=event)


def _reread(app_database_url, x, thread, actor):
    """經新連線重讀逐字稿事件與語音回合，核對租戶身分，不信任同一連線的寫入快取。"""
    with db.connect(app_database_url) as fresh:
        with full_v1.store_transaction(fresh, tenant_id=x["store"], actor_id=actor):
            rows = fresh.execute(
                "SELECT envelope FROM conversation_event WHERE tenant_id=%s AND thread_id=%s ORDER BY sequence",
                (x["store"], thread),
            ).fetchall()
            assert len(rows) == 1
            session = voice_repository.get_session(
                fresh, tenant_id=x["store"], session_id=rows[0][0]["session"]["id"],
            )
    return rows[0][0], session


def _time_anchors(conn, tenant_id):
    """以 PG 自身時鐘取得 now／future／past，避免測試主機與 DB 主機時鐘漂移。"""
    with db.tenant_transaction(conn, tenant_id):
        now, future, past = conn.execute(
            """SELECT clock_timestamp() + interval '5 minutes',
                      clock_timestamp() + interval '10 minutes',
                      clock_timestamp() - interval '1 minute'"""
        ).fetchone()
    return now.isoformat(), future.isoformat(), past.isoformat()


def _project_thread(tenant_id, case_id, sid, provider_ref, status, event):
    """ConversationThread 外殼：session／conversation 的 id 為投影 schema 要求的結構填充，
    與本卡驗證的逐字稿、音檔分權事實（tenant、session、event、recording）無關，不冒充額外證據；
    session 的 provider_ref／status 與 events 皆取自重讀的正式 PG 資料。
    """
    conversation_id, account_id = uid(), uid()
    return dict(
        schema_version="1.1", tenant_id=tenant_id,
        thread=dict(tenant_id=tenant_id, id=uid()),
        revision=1, environment="MOCK",
        cases=[dict(tenant_id=tenant_id, id=case_id)],
        conversations=[dict(
            schema_version="1.0", tenant_id=tenant_id,
            conversation=dict(tenant_id=tenant_id, id=conversation_id),
            channel_type="VOICE", external_ref="voice-audio-access-thread",
            account=dict(tenant_id=tenant_id, id=account_id),
        )],
        sessions=[dict(
            schema_version="1.0", tenant_id=tenant_id,
            session=dict(tenant_id=tenant_id, id=sid),
            conversation=dict(tenant_id=tenant_id, id=conversation_id),
            provider_session_ref=provider_ref, status=status,
            case=dict(tenant_id=tenant_id, id=case_id),
        )],
        events=[event],
    )


def _viewer(tenant_id, *, can_view_transcript=True, can_play_audio=False, audio_access_purpose=None,
           allowed_visibilities=frozenset({"traveler_visible", "internal", "restricted"}),
           revoked_at=None, expires_at=None):
    return ViewerAccess(
        tenant_id=tenant_id, viewer_id=uid(), viewer_kind="EMPLOYEE", can_read=True,
        allowed_visibilities=allowed_visibilities, can_view_internal_notes=True, can_view_pii=True,
        can_view_transcript=can_view_transcript, can_play_audio=can_play_audio,
        audio_access_purpose=audio_access_purpose, revoked_at=revoked_at, expires_at=expires_at,
    )


def _recording(tenant_id, session_reread, sid, event_id, *, expires_at, **overrides):
    """recording_status／recording_policy 取自重讀的 voice_session 列；同意、音檔參照與
    允許用途沒有正式儲存表可重讀，為明確標示的合成授權輸入。
    """
    params = dict(
        tenant_id=tenant_id, session_id=sid, event_id=event_id,
        recording_status=session_reread["recording_status"],
        recording_policy=session_reread["recording_policy"],
        recording_consent_ref=dict(tenant_id=tenant_id, id=uid()),
        consent_revoked=False,
        audio_ref=dict(tenant_id=tenant_id, id=uid()),
        allowed_purposes=frozenset({"QUALITY_AUDIT"}),
        retention="RETAINED",
        expires_at=expires_at,
    )
    params.update(overrides)
    return RecordingAccess(**params)


def test_transcript_event_persists_rereads_and_replay_is_idempotent(conn, stores, app_database_url):
    """驗收①：正式寫入語音回合與逐字稿事件，經新連線重讀並核對事件及租戶身分；
    重播（重送同一 append_event 與重新投影）不得增加原事件筆數。
    """
    actor, x, other = stores
    thread = uid()
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        persisted = _persist_transcript(conn, x, thread)

    reread_event, session_reread = _reread(app_database_url, x, thread, actor)
    assert reread_event == persisted["event"]
    assert reread_event["tenant_id"] == x["store"]
    assert reread_event["session"] == {"tenant_id": x["store"], "id": persisted["sid"]}
    assert session_reread["tenant_id"] == x["store"]
    assert session_reread["id"] == persisted["sid"]
    assert session_reread["recording_status"] == "RECORDING"
    assert session_reread["recording_policy"] == RECORDING_POLICY

    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        args = dict(thread_id=thread, account_id=persisted["account"], expected_revision=0,
                    event=persisted["event"])
        assert repo.append_event(conn, **args) == "DUPLICATE"
        assert conn.execute(
            "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (x["store"], thread),
        ).fetchone() == (1,)

    with full_v1.store_transaction(conn, tenant_id=other["store"], actor_id=actor):
        assert not conn.execute(
            "SELECT 1 FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (x["store"], thread),
        ).fetchall()
        assert not conn.execute(
            "SELECT 1 FROM voice_session WHERE tenant_id=%s AND id=%s",
            (x["store"], persisted["sid"]),
        ).fetchall()


def test_workbench_audio_access_matrix(conn, stores, app_database_url):
    """驗收②：正式工作台投影分別驗證逐字稿可見但音檔不可播、具有效用途及授權可播、
    用途不符、撤回及過期的結果；文字可見性（transcript）與音檔播放權是獨立軸線。
    """
    actor, x, _ = stores
    thread = uid()
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        persisted = _persist_transcript(conn, x, thread)
    reread_event, session_reread = _reread(app_database_url, x, thread, actor)
    assert reread_event == persisted["event"]

    tenant_id = x["store"]
    sid = persisted["sid"]
    event_id = reread_event["event_id"]
    now, future, past = _time_anchors(conn, tenant_id)
    thread_in = _project_thread(
        tenant_id, x["case"], sid, session_reread["provider_session_ref"], session_reread["status"],
        reread_event,
    )

    cases = [
        (
            "transcript_visible_audio_not_playable_no_permission",
            _recording(tenant_id, session_reread, sid, event_id, expires_at=future),
            _viewer(tenant_id, can_play_audio=False, audio_access_purpose="QUALITY_AUDIT"),
            "DENIED",
        ),
        (
            "valid_purpose_authorized_playback",
            _recording(tenant_id, session_reread, sid, event_id, expires_at=future),
            _viewer(tenant_id, can_play_audio=True, audio_access_purpose="QUALITY_AUDIT"),
            "PLAYABLE",
        ),
        (
            "purpose_mismatch_denied",
            _recording(tenant_id, session_reread, sid, event_id, expires_at=future),
            _viewer(tenant_id, can_play_audio=True, audio_access_purpose="MARKETING"),
            "DENIED",
        ),
        (
            "consent_revoked_requires_consent",
            _recording(tenant_id, session_reread, sid, event_id, expires_at=future, consent_revoked=True),
            _viewer(tenant_id, can_play_audio=True, audio_access_purpose="QUALITY_AUDIT"),
            "CONSENT_REQUIRED",
        ),
        (
            "expired_recording",
            _recording(tenant_id, session_reread, sid, event_id, expires_at=past),
            _viewer(tenant_id, can_play_audio=True, audio_access_purpose="QUALITY_AUDIT"),
            "EXPIRED",
        ),
    ]

    for label, recording, viewer, expected_status in cases:
        proj = project_workbench_timeline(
            thread_in, viewer=viewer, environment="MOCK", now=now, recording_access=[recording],
        )
        tr = next(e for e in proj["events"] if e["event_id"] == event_id)
        assert tr["event_type"] == "TRANSCRIPT", label
        assert tr["visibility"] == "restricted", label
        assert tr["content_available"] is True, label
        assert tr["content_ref"] == reread_event["content_ref"], label
        assert tr["audio"]["access_status"] == expected_status, label
        assert tr["audio"]["playable"] == (expected_status == "PLAYABLE"), label
        if expected_status == "PLAYABLE":
            assert tr["audio"]["audio_ref"] == recording.audio_ref, label
        else:
            assert tr["audio"]["audio_ref"] is None, label


def test_workbench_audio_access_cross_tenant_and_denied_permission_leak_nothing(
    conn, stores, app_database_url,
):
    """驗收③：跨租戶與失效授權不得揭露受限文字或音檔參照；重播（重新投影）不增加原事件筆數。"""
    actor, x, other = stores
    thread = uid()
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        persisted = _persist_transcript(conn, x, thread)
    reread_event, session_reread = _reread(app_database_url, x, thread, actor)

    tenant_id = x["store"]
    sid = persisted["sid"]
    event_id = reread_event["event_id"]
    now, future, _past = _time_anchors(conn, tenant_id)
    thread_in = _project_thread(
        tenant_id, x["case"], sid, session_reread["provider_session_ref"], session_reread["status"],
        reread_event,
    )
    valid_recording = _recording(tenant_id, session_reread, sid, event_id, expires_at=future)

    # 跨租戶 RecordingAccess 在任何投影輸出產生前即被拒絕，不洩漏逐字稿或音檔參照。
    with pytest.raises(TimelineAccessError, match="recording_access tenant_id mismatch"):
        project_workbench_timeline(
            thread_in,
            viewer=_viewer(tenant_id, can_play_audio=True, audio_access_purpose="QUALITY_AUDIT"),
            environment="MOCK", now=now,
            recording_access=[_recording(other["store"], session_reread, sid, event_id, expires_at=future)],
        )

    # 跨租戶 viewer 連這個 thread 本身都讀不到。
    with pytest.raises(TimelineAccessError, match="thread tenant_id mismatch"):
        project_workbench_timeline(
            thread_in, viewer=_viewer(other["store"]), environment="MOCK", now=now,
        )

    # 沒有逐字稿檢視權限時，即使 RecordingAccess 判定可播放，整筆 TRANSCRIPT 事件
    # （文字與音檔參照）仍完整省略，不因音檔授權而洩漏文字。
    no_transcript_proj = project_workbench_timeline(
        thread_in,
        viewer=_viewer(tenant_id, can_view_transcript=False, can_play_audio=True,
                      audio_access_purpose="QUALITY_AUDIT"),
        environment="MOCK", now=now, recording_access=[valid_recording],
    )
    assert no_transcript_proj["has_omitted_items"] is True
    assert all(e["event_id"] != event_id for e in no_transcript_proj["events"])

    # 沒有 restricted 可見性時同樣整筆省略（獨立於音檔授權的第二道邊界）。
    no_restricted_proj = project_workbench_timeline(
        thread_in,
        viewer=_viewer(
            tenant_id, can_play_audio=True, audio_access_purpose="QUALITY_AUDIT",
            allowed_visibilities=frozenset({"traveler_visible", "internal"}),
        ),
        environment="MOCK", now=now, recording_access=[valid_recording],
    )
    assert no_restricted_proj["has_omitted_items"] is True
    assert all(e["event_id"] != event_id for e in no_restricted_proj["events"])

    # 檢視者授權本身已撤回（revoked_at）：即使錄音有效、用途相符且音檔原可播放，
    # 投影仍須在任何事件輸出前整體拒絕，不得以「文字可見但音檔不可播」的降級結果洩漏。
    with pytest.raises(TimelineAccessError, match="viewer access revoked or read denied"):
        project_workbench_timeline(
            thread_in,
            viewer=_viewer(tenant_id, can_play_audio=True, audio_access_purpose="QUALITY_AUDIT",
                          revoked_at=now),
            environment="MOCK", now=now, recording_access=[valid_recording],
        )

    # 檢視者授權已過期（expires_at<=now）：同樣整體拒絕，不得回傳受限文字或音檔參照。
    with pytest.raises(TimelineAccessError, match="viewer access expired"):
        project_workbench_timeline(
            thread_in,
            viewer=_viewer(tenant_id, can_play_audio=True, audio_access_purpose="QUALITY_AUDIT",
                          expires_at=now),
            environment="MOCK", now=now, recording_access=[valid_recording],
        )

    # 同一批已持久化資料重播投影本身是純函式，不增加事件筆數；PG 事件筆數亦維持 1。
    authorized_viewer = _viewer(tenant_id, can_play_audio=True, audio_access_purpose="QUALITY_AUDIT")
    for _ in range(3):
        replayed = project_workbench_timeline(
            thread_in, viewer=authorized_viewer, environment="MOCK", now=now,
            recording_access=[valid_recording],
        )
        assert len(replayed["events"]) == 1
        assert replayed["events"][0]["audio"]["access_status"] == "PLAYABLE"
    with full_v1.store_transaction(conn, tenant_id=x["store"], actor_id=actor):
        assert conn.execute(
            "SELECT count(*) FROM conversation_event WHERE tenant_id=%s AND thread_id=%s",
            (tenant_id, thread),
        ).fetchone() == (1,)
